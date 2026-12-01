"""Playwright automation agent for the Maharashtra IGR Free Search portal."""

import asyncio
import base64
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4
from playwright.async_api import async_playwright, BrowserContext, Dialog, Page

from app.automation.parser import match_dropdown_option, parse_index_ii_text
from app.automation.selectors import COMMON_SELECTORS, MODE_SELECTORS
from app.config import settings
from app.database import SessionLocal
from app.models import AutomationLog, DocumentFile, PropertyRecord, SearchJob
from app.services.storage import storage_service

try:
    from app.captcha.ocr_solver import solve_captcha
    OCR_AVAILABLE = True
except Exception:  # model/onnxruntime missing -> manual only
    OCR_AVAILABLE = False

OCR_MAX_SUBMISSIONS = 2  # OCR-filled submits per job before forcing manual
OCR_READ_TRIES = 3       # free re-reads (wrong length) per submit


class JobCancelledError(Exception):
    """Raised when the user cancels a running automation job."""


class IGRPortalBot:
    def __init__(self, job_id: UUID):
        self.job_id = job_id
        self.last_dialog_message: str | None = None
        self._ocr_submissions = 0
        # (png bytes, typed text, method) of the CAPTCHA most recently typed into the form
        self._last_captcha: tuple[bytes, str, str] | None = None

    def _log(self, message: str, level: str = "INFO", step: str | None = None):
        db = SessionLocal()
        try:
            db.add(AutomationLog(job_id=self.job_id, level=level, step=step, message=message))
            db.commit()
        finally:
            db.close()

    def _set_status(
        self,
        status: str,
        captcha_b64: str | None = None,
        error: str | None = None,
        portal_notice: str | None = None,
    ):
        db = SessionLocal()
        try:
            job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
            if not job:
                return
            job.status = status
            if captcha_b64 is not None or status != "AWAITING_CAPTCHA":
                job.captcha_image_base64 = captcha_b64
            if status == "PROCESSING":
                job.captcha_solution = None
                job.captcha_refresh_requested = False
            if error is not None:
                job.error_message = error
            if portal_notice is not None:
                job.portal_notice = portal_notice
            db.commit()
        finally:
            db.close()

    def _get_job_snapshot(self) -> tuple[str, dict, bool]:
        db = SessionLocal()
        try:
            job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
            if not job:
                raise ValueError(f"SearchJob {self.job_id} not found")
            return job.search_type, dict(job.criteria or {}), bool(job.cancel_requested)
        finally:
            db.close()

    def _check_cancelled(self):
        db = SessionLocal()
        try:
            job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
            if job and job.cancel_requested:
                raise JobCancelledError("Job cancelled by user.")
        finally:
            db.close()

    def _attach_dialog_handler(self, page: Page):
        async def on_dialog(dialog: Dialog):
            self.last_dialog_message = dialog.message
            self._log(f"Portal dialog: {dialog.message}", level="WARNING", step="PORTAL")
            try:
                await dialog.accept()
            except Exception:
                pass

        page.on("dialog", on_dialog)

    async def _goto_with_retry(self, page: Page, url: str, attempts: int = 3):
        last_exc = None
        for attempt in range(1, attempts + 1):
            self._check_cancelled()
            try:
                self._log(f"Navigating to {url} (attempt {attempt}/{attempts})...", step="NAVIGATE")
                await page.goto(url, wait_until="commit", timeout=90000)
                await page.wait_for_load_state("domcontentloaded", timeout=60000)
                await page.wait_for_selector("#mnuSearchType, #btnMumbaisearch, #ddlDistrict", timeout=45000)
                return
            except Exception as exc:
                last_exc = exc
                self._log(
                    f"Navigation attempt {attempt}/{attempts} failed: {type(exc).__name__}: {exc}",
                    level="WARNING",
                    step="NAVIGATE",
                )
                if attempt < attempts:
                    await asyncio.sleep(3.0)
        raise last_exc

    async def _arm_prm_listener(self, page: Page):
        """Attach ASP.NET PageRequestManager and UpdatePanel mutation listeners before submitting."""
        try:
            await page.evaluate(
                """() => {
                    window.__igrEndRequest = false;
                    window.__igrPanelMutated = false;
                    window.__igrPostbackError = null;
                    if (window.Sys && Sys.WebForms && Sys.WebForms.PageRequestManager) {
                        const prm = Sys.WebForms.PageRequestManager.getInstance();
                        if (!window.__igrPrmHooked) {
                            window.__igrPrmHooked = true;
                            prm.add_endRequest((sender, args) => {
                                window.__igrEndRequest = true;
                                if (args && args.get_error && args.get_error()) {
                                    window.__igrPostbackError = args.get_error().message;
                                }
                            });
                        }
                    }
                    const panel = document.querySelector('#UpdatePanel1') || document.body;
                    if (window.__igrObserver) {
                        try { window.__igrObserver.disconnect(); } catch (e) {}
                    }
                    window.__igrObserver = new MutationObserver(() => {
                        window.__igrPanelMutated = true;
                    });
                    window.__igrObserver.observe(panel, { childList: true, subtree: true });
                }"""
            )
        except Exception:
            pass

    async def _wait_for_prm_end(self, page: Page, timeout: float = 45.0):
        """Wait until ASP.NET UpdatePanel async postback or DOM update completes."""
        await asyncio.sleep(0.5)
        elapsed = 0.0
        while elapsed < timeout:
            self._check_cancelled()
            try:
                state = await page.evaluate(
                    """(progressSel) => {
                        let inAsync = false;
                        if (window.Sys && Sys.WebForms && Sys.WebForms.PageRequestManager) {
                            inAsync = Sys.WebForms.PageRequestManager.getInstance().get_isInAsyncPostBack();
                        }
                        let loaderVisible = false;
                        for (const el of document.querySelectorAll(progressSel)) {
                            const st = window.getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            if (st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0) {
                                loaderVisible = true;
                                break;
                            }
                        }
                        return {
                            endFired: Boolean(window.__igrEndRequest),
                            mutated: Boolean(window.__igrPanelMutated),
                            inAsync,
                            loaderVisible,
                        };
                    }""",
                    COMMON_SELECTORS["update_progress"],
                )
                if (state["endFired"] or (elapsed >= 1.5 and state["mutated"])) and not state["inAsync"] and not state["loaderVisible"]:
                    await asyncio.sleep(0.6)
                    return
                if elapsed >= 2.0 and not state["inAsync"] and not state["loaderVisible"] and await self._has_results_table(page):
                    return
            except Exception:
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=15000)
                    return
                except Exception:
                    pass
            await asyncio.sleep(0.4)
            elapsed += 0.4

    async def _has_results_table(self, page: Page) -> bool:
        try:
            return await page.evaluate(
                """() => {
                    const tables = document.querySelectorAll("table[id*='RegistrationGrid' i], table[id*='Grid' i], table");
                    for (const t of tables) {
                        const st = window.getComputedStyle(t);
                        const r = t.getBoundingClientRect();
                        if (st.display === 'none' || st.visibility === 'hidden' || r.width === 0 || r.height === 0) continue;
                        const id = (t.id || '').toLowerCase();
                        const hasIndexBtn = Boolean(t.querySelector("input[value*='Index' i], a, input[value*='सूची']"));
                        const rows = t.querySelectorAll('tr').length;
                        if ((id.includes('grid') && rows >= 2) || (t.querySelector("input[value*='Index' i], input[value*='सूची'], a[href*='Index' i], a[onclick*='Index' i]") && rows >= 2)) {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
        except Exception:
            return False

    async def _wait_for_loading_to_finish(self, page: Page, max_wait: float = 20.0):
        elapsed = 0.0
        step = 0.35
        while elapsed < max_wait:
            self._check_cancelled()
            still_loading = False
            try:
                still_loading = await page.evaluate(
                    """(selector) => {
                        const loaders = document.querySelectorAll(selector);
                        for (const el of loaders) {
                            const style = window.getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            if (style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0) {
                                return true;
                            }
                        }
                        return false;
                    }""",
                    COMMON_SELECTORS["update_progress"],
                )
            except Exception:
                still_loading = False
            if not still_loading:
                break
            await asyncio.sleep(step)
            elapsed += step

    async def _wait_for_postback(
        self,
        page: Page,
        wait_selector: str | None = None,
        min_options: int | None = None,
        delay: float = 0.6,
        timeout: float = 20.0,
    ):
        await asyncio.sleep(0.35)
        await self._wait_for_loading_to_finish(page, max_wait=timeout)
        if wait_selector:
            elapsed = 0.0
            while elapsed < timeout:
                try:
                    loc = page.locator(wait_selector).first
                    if await loc.count() > 0 and await loc.is_visible():
                        if min_options is None:
                            break
                        opt_count = await loc.evaluate("el => el.options ? el.options.length : 0")
                        if opt_count >= min_options:
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.35)
                elapsed += 0.35
        await asyncio.sleep(delay)

    async def _dismiss_popup_if_present(self, page: Page):
        popup = page.locator(COMMON_SELECTORS["popup"]).first
        if await popup.count() == 0:
            return
        try:
            if not await popup.is_visible():
                return
        except Exception:
            return

        close_candidates = popup.locator(COMMON_SELECTORS["popup_close"])
        for i in range(await close_candidates.count()):
            btn = close_candidates.nth(i)
            try:
                if await btn.is_visible():
                    await btn.click(timeout=2000)
                    self._log("Dismissed initial portal popup.", step="NAVIGATE")
                    await self._wait_for_postback(page, delay=0.4)
                    return
            except Exception:
                continue

        try:
            await page.evaluate(
                "() => { const p = document.querySelector('#popup'); if (p) { p.style.display = 'none'; p.remove(); } }"
            )
            self._log("Hid blocking #popup overlay.", step="NAVIGATE")
        except Exception:
            pass

    async def _click_and_wait(self, page: Page, selector: str, label: str, wait_selector: str | None = None):
        await self._wait_for_loading_to_finish(page)
        await self._dismiss_popup_if_present(page)
        loc = page.locator(selector).first
        if await loc.count() == 0:
            self._log(f"Control '{label}' ({selector}) not found.", level="WARNING", step="NAVIGATE")
            return False
        await loc.click(timeout=30000, no_wait_after=True)
        self._log(f"Clicked {label}.", step="NAVIGATE")
        await self._wait_for_postback(page, wait_selector=wait_selector, delay=0.6, timeout=45.0)
        return True

    async def _select_option(
        self,
        page: Page,
        selector: str,
        value: str | int | None,
        label: str,
        dependent_selector: str | None = None,
    ) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        await self._wait_for_loading_to_finish(page)
        loc = page.locator(selector).first
        if await loc.count() == 0 or not await loc.is_visible():
            self._log(f"Dropdown '{label}' ({selector}) not visible; skipping.", level="WARNING", step="FORM")
            return None

        target_str = str(value).strip()
        options = await loc.evaluate(
            "(el) => Array.from(el.options).map(o => ({ value: o.value ?? '', text: (o.text || '').trim() }))"
        )
        matched = match_dropdown_option(options or [], target_str)
        if not matched:
            self._log(
                f"Could not match '{target_str}' in '{label}'; skipping.",
                level="WARNING",
                step="FORM",
            )
            return None

        await loc.select_option(value=matched["value"])
        selected_text = matched["text"]

        self._log(f"Selected {label}: {selected_text}", step="FORM")
        await self._wait_for_postback(
            page,
            wait_selector=dependent_selector,
            min_options=2 if dependent_selector else None,
            delay=0.5,
            timeout=30.0,
        )
        return selected_text

    async def _fill_input(self, page: Page, selector: str, value: str | None, label: str, trigger_postback: bool = False):
        if value is None or str(value).strip() == "":
            return
        await self._wait_for_loading_to_finish(page)
        loc = page.locator(selector).first
        if await loc.count() == 0 or not await loc.is_visible():
            self._log(f"Input '{label}' ({selector}) not visible; skipping.", level="WARNING", step="FORM")
            return
        text_val = str(value).strip()
        await loc.fill(text_val)
        self._log(f"Entered {label}: {text_val}", step="FORM")
        if trigger_postback:
            await loc.dispatch_event("change")

    async def _wait_for_captcha_image_ready(self, page: Page, img_loc, timeout: float = 30.0) -> bool:
        """Wait for CAPTCHA <img> to load (naturalWidth > 0), reloading src if blank/stalled."""
        elapsed = 0.0
        retried_reload = False
        while elapsed < timeout:
            self._check_cancelled()
            try:
                state = await img_loc.evaluate(
                    """(el) => {
                        const st = window.getComputedStyle(el);
                        const hidden = st.display === 'none' || st.visibility === 'hidden';
                        if (el.tagName.toLowerCase() === 'img') {
                            return { hidden, ready: Boolean(el.complete && el.naturalWidth > 0) };
                        }
                        const r = el.getBoundingClientRect();
                        return { hidden, ready: r.width > 0 && r.height > 0 };
                    }"""
                )
                if not state["hidden"] and state["ready"]:
                    return True
                if not state["hidden"] and not state["ready"] and elapsed >= 12.0 and not retried_reload:
                    retried_reload = True
                    self._log("CAPTCHA image stalled loading; refreshing image source.", level="WARNING", step="CAPTCHA")
                    await img_loc.evaluate(
                        """(el) => {
                            const base = el.src.split('&r=')[0];
                            el.src = base + (base.includes('?') ? '&' : '?') + 'r=' + Date.now();
                        }"""
                    )
            except Exception:
                pass
            await asyncio.sleep(0.4)
            elapsed += 0.4
        return False

    async def _capture_captcha_bytes(self, page: Page, img_loc) -> bytes:
        await self._wait_for_loading_to_finish(page, max_wait=20.0)
        await self._wait_for_captcha_image_ready(page, img_loc, timeout=30.0)

        try:
            await img_loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        await asyncio.sleep(0.3)

        # 1. Primary: direct element screenshot (animations disabled prevents stability timeouts)
        try:
            shot = await img_loc.screenshot(timeout=10000, animations="disabled")
            if shot and len(shot) >= 200:
                return shot
        except Exception as exc:
            self._log(f"Element CAPTCHA screenshot fallback ({type(exc).__name__}).", level="WARNING", step="CAPTCHA")

        # 2. Secondary: extract exact loaded <img> pixels via HTML5 canvas
        try:
            data_url = await img_loc.evaluate(
                """(img) => {
                    if (!img || !img.naturalWidth || !img.naturalHeight) return null;
                    const c = document.createElement('canvas');
                    c.width = img.naturalWidth;
                    c.height = img.naturalHeight;
                    const ctx = c.getContext('2d');
                    ctx.drawImage(img, 0, 0);
                    return c.toDataURL('image/png');
                }"""
            )
            if data_url and "," in data_url:
                return base64.b64decode(data_url.split(",", 1)[1])
        except Exception:
            pass

        # 3. Tertiary: clipped page screenshot around the CAPTCHA bounding box
        try:
            box = await img_loc.bounding_box(timeout=3000)
            if box and box["width"] > 0 and box["height"] > 0:
                pad = 6
                clip = {
                    "x": max(0.0, box["x"] - pad),
                    "y": max(0.0, box["y"] - pad),
                    "width": box["width"] + pad * 2,
                    "height": box["height"] + pad * 2,
                }
                return await page.screenshot(clip=clip, timeout=5000)
        except Exception:
            pass

        raise RuntimeError("Failed to capture cropped CAPTCHA image from portal.")

    # ------------------------------------------------------------------
    # OCR helpers
    # ------------------------------------------------------------------
    async def _reload_captcha_image(self, img_loc) -> None:
        """Cache-busting reload of the CAPTCHA <img> source."""
        try:
            await img_loc.evaluate(
                """(el) => {
                    const base = el.src.split('&r=')[0];
                    el.src = base + (base.includes('?') ? '&' : '?') + 'r=' + Date.now();
                }"""
            )
        except Exception:
            pass

    def _record_captcha_method(self, method: str) -> None:
        """Store how the latest CAPTCHA was solved ('ocr' | 'manual') and bump the attempt counter."""
        db = SessionLocal()
        try:
            job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
            if job:
                job.captcha_method = method
                job.captcha_attempts = (job.captcha_attempts or 0) + 1
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()

    def _save_verified_captcha(self) -> None:
        """Save the CAPTCHA image + typed text. Call only after the portal accepted it,
        so the filename label is guaranteed correct (builds a test/training set)."""
        if not self._last_captcha:
            return
        png, text, _method = self._last_captcha
        self._last_captcha = None
        try:
            out_dir = Path("captcha_data")
            out_dir.mkdir(exist_ok=True)
            label = re.sub(r"[^A-Z0-9]", "", text.upper())
            if label:
                (out_dir / f"{label}_{uuid4().hex[:6]}.png").write_bytes(png)
        except Exception:
            pass

    async def _try_auto_ocr(self, page: Page, img_loc, input_loc) -> bool:
        """Read the CAPTCHA with OCR and type it into the input. Returns True if text was typed."""
        for n in range(OCR_READ_TRIES):
            self._check_cancelled()
            try:
                png = await self._capture_captcha_bytes(page, img_loc)
                text = await asyncio.to_thread(solve_captcha, png)
            except Exception as exc:
                self._log(
                    f"OCR error ({type(exc).__name__}); falling back to manual.",
                    level="WARNING",
                    step="CAPTCHA",
                )
                return False

            if text:
                await input_loc.click(timeout=5000)
                await input_loc.fill("")
                await input_loc.type(text, delay=35)
                self._last_captcha = (png, text, "ocr")
                self._log(f"OCR read CAPTCHA as '{text}'; submitting.", step="CAPTCHA")
                return True

            self._log(
                f"OCR returned no valid 6-char result (read {n + 1}/{OCR_READ_TRIES}); reloading image.",
                step="CAPTCHA",
            )
            await self._reload_captcha_image(img_loc)
            await asyncio.sleep(0.8)
        return False

    async def _request_manual_captcha(self, page: Page, mode_cfg: dict) -> bool:
        """Solve CAPTCHA via OCR first; otherwise pause session and wait for manual entry
        in dashboard (or visible browser)."""
        self._last_captcha = None
        img_loc = page.locator(mode_cfg["captcha_img"]).first
        input_loc = page.locator(mode_cfg["captcha_input"]).first

        try:
            await img_loc.wait_for(state="attached", timeout=15000)
        except Exception:
            pass

        ready = await self._wait_for_captcha_image_ready(page, img_loc, timeout=30.0)

        if await img_loc.count() == 0 or await input_loc.count() == 0 or not ready:
            self._log("No visible CAPTCHA detected on active form; proceeding.", step="CAPTCHA")
            return False

        # Clear any stale previous CAPTCHA attempt text
        try:
            await input_loc.fill("")
        except Exception:
            pass

        # OCR first; manual dashboard flow is the fallback
        if (
            getattr(settings, "ocr_enabled", True)
            and OCR_AVAILABLE
            and self._ocr_submissions < OCR_MAX_SUBMISSIONS
        ):
            if await self._try_auto_ocr(page, img_loc, input_loc):
                self._ocr_submissions += 1
                self._record_captcha_method("ocr")
                return True

        self._log("CAPTCHA detected. Waiting for manual verification from dashboard.", step="CAPTCHA")
        img_bytes = await self._capture_captcha_bytes(page, img_loc)
        b64_img = base64.b64encode(img_bytes).decode("utf-8")
        self._set_status("AWAITING_CAPTCHA", captcha_b64=b64_img)

        solution = None
        browser_submitted = False
        for _ in range(600):  # up to 15 minutes
            await asyncio.sleep(1.5)
            # If the user already clicked Search directly in the visible Chromium browser, detect results/postback
            if not settings.headless and await self._has_results_table(page):
                self._log("Detected search results already rendered from visible browser.", step="CAPTCHA")
                browser_submitted = True
                break
            db = SessionLocal()
            try:
                job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
                if not job:
                    raise ValueError("SearchJob deleted while waiting for CAPTCHA.")
                if job.cancel_requested:
                    raise JobCancelledError("Job cancelled while awaiting CAPTCHA.")
                if job.captcha_refresh_requested:
                    job.captcha_refresh_requested = False
                    db.commit()
                    self._log("Refreshing CAPTCHA image on user request.", step="CAPTCHA")
                    await self._reload_captcha_image(img_loc)
                    await asyncio.sleep(0.8)
                    refreshed = await self._capture_captcha_bytes(page, img_loc)
                    img_bytes = refreshed  # keep current so the saved label image matches what the user solved
                    job.captcha_image_base64 = base64.b64encode(refreshed).decode("utf-8")
                    db.commit()
                    continue
                if job.captcha_solution:
                    solution = job.captcha_solution.strip()
                    break
            finally:
                db.close()

        if browser_submitted:
            self._set_status("PROCESSING", captcha_b64=None)
            return False

        if not solution:
            raise TimeoutError("Timed out waiting for manual CAPTCHA verification.")

        await input_loc.click(timeout=5000)
        await input_loc.fill("")
        await input_loc.type(solution, delay=35)
        self._last_captcha = (img_bytes, solution, "manual")
        self._record_captcha_method("manual")
        self._set_status("PROCESSING", captcha_b64=None)
        self._log("CAPTCHA entered; submitting search.", step="CAPTCHA")
        return True

    async def _check_portal_error(self, page: Page) -> tuple[bool, str | None]:
        """Inspect dialog or error labels after search submit. Results table always takes precedence."""
        if await self._has_results_table(page):
            self.last_dialog_message = None
            return False, None

        if self.last_dialog_message:
            msg = self.last_dialog_message
            self.last_dialog_message = None
            is_captcha = "captcha" in msg.lower() or "code" in msg.lower() or "invalid" in msg.lower()
            return is_captcha, msg

        err_loc = page.locator(COMMON_SELECTORS["error_labels"])
        for i in range(await err_loc.count()):
            el = err_loc.nth(i)
            try:
                if await el.is_visible():
                    txt = (await el.inner_text()).strip()
                    if txt:
                        is_captcha = "captcha" in txt.lower() or "verification" in txt.lower()
                        return is_captcha, txt
            except Exception:
                continue

        try:
            inline_err = await page.evaluate(
                """() => {
                    const els = document.querySelectorAll('span, div, td, p');
                    for (const el of els) {
                        const txt = (el.innerText || '').trim();
                        if (!txt || txt.length > 140) continue;
                        const low = txt.toLowerCase();
                        if (low.includes('entered captcha is incorrect') || low.includes('invalid captcha') || low.includes('no record found')) {
                            const st = window.getComputedStyle(el);
                            if (st.display !== 'none' && st.visibility !== 'hidden') return txt;
                        }
                    }
                    return null;
                }"""
            )
            if inline_err:
                return ("captcha" in inline_err.lower()), inline_err
        except Exception:
            pass

        return False, None

    def _resolve_mode_key(self, search_type: str, criteria: dict) -> str:
        if search_type == "DOCUMENT":
            return "DOCUMENT"
        region = str(criteria.get("region") or "MUMBAI").upper()
        if region == "REST":
            return "PROPERTY_REST_OF_MH"
        if region == "URBAN":
            return "PROPERTY_URBAN"
        return "PROPERTY_MUMBAI"

    async def _prepare_mode_and_fill(self, page: Page, search_type: str, criteria: dict) -> tuple[str, dict, str]:
        mode_key = self._resolve_mode_key(search_type, criteria)
        mode_cfg = MODE_SELECTORS[mode_key]

        if search_type == "DOCUMENT":
            await self._click_and_wait(
                page,
                COMMON_SELECTORS["tab_document"],
                "Document Number Tab",
                wait_selector=mode_cfg["district_select"],
            )
            doc_type = str(criteria.get("doc_type") or "Regular").strip().lower()
            radio_sel = mode_cfg["doc_type_radios"].get(doc_type)
            if radio_sel:
                radio_loc = page.locator(radio_sel).first
                if await radio_loc.count() > 0:
                    if not await radio_loc.is_checked():
                        await radio_loc.check(force=True)
                    self._log(f"Selected Document Type: {criteria.get('doc_type') or 'Regular'}", step="FORM")

            selected_dist = await self._select_option(
                page,
                mode_cfg["district_select"],
                criteria.get("district"),
                "District",
                dependent_selector=mode_cfg["sro_select"],
            )
            selected_sro = await self._select_option(
                page,
                mode_cfg["sro_select"],
                criteria.get("sro"),
                "Sub-Registrar Office (SRO)",
            )
            await self._select_option(page, mode_cfg["year_select"], criteria.get("year"), "Year")
            await self._fill_input(
                page,
                mode_cfg["document_input"],
                criteria.get("document_number"),
                "Document Number",
            )
            return mode_key, mode_cfg, (selected_sro or selected_dist or criteria.get("district") or "IGR Maharashtra")

        # PROPERTY search mode
        await self._click_and_wait(page, COMMON_SELECTORS["tab_property"], "Property Details Tab")
        if mode_key == "PROPERTY_REST_OF_MH":
            await self._click_and_wait(
                page,
                COMMON_SELECTORS["region_rest_of_mh"],
                "Rest of Maharashtra",
                wait_selector=mode_cfg["district_select"],
            )
        elif mode_key == "PROPERTY_URBAN":
            await self._click_and_wait(
                page,
                COMMON_SELECTORS["region_urban"],
                "Urban Areas in Rest of Maharashtra",
                wait_selector=mode_cfg["district_select"],
            )
        else:
            await self._click_and_wait(
                page,
                COMMON_SELECTORS["region_mumbai"],
                "Mumbai",
                wait_selector=mode_cfg["district_select"],
            )

        await self._select_option(page, mode_cfg["year_select"], criteria.get("year"), "Year")

        if mode_key == "PROPERTY_MUMBAI":
            selected_dist = await self._select_option(
                page,
                mode_cfg["district_select"],
                criteria.get("district") or "Mumbai",
                "District",
                dependent_selector=mode_cfg["village_select"],
            )
            area_query = criteria.get("area_name") or criteria.get("village") or criteria.get("area")
            if area_query:
                await self._fill_input(page, mode_cfg["area_name_input"], str(area_query)[:20], "Village Search Text", trigger_postback=True)
                await self._wait_for_postback(page, wait_selector=mode_cfg["village_select"], min_options=2, delay=0.5, timeout=30.0)
            selected_village = await self._select_option(
                page,
                mode_cfg["village_select"],
                criteria.get("village") or criteria.get("area") or criteria.get("area_name"),
                "Area / Village",
            )
            prop_val = criteria.get("property_number") or criteria.get("attribute_value")
            await self._fill_input(page, mode_cfg["property_input"], prop_val, "Property / Survey / CTS No.")
            return mode_key, mode_cfg, (selected_village or selected_dist or "Mumbai")

        # Rest of Maharashtra / Urban
        selected_dist = await self._select_option(
            page,
            mode_cfg["district_select"],
            criteria.get("district"),
            "District",
            dependent_selector=mode_cfg["tahsil_select"],
        )
        selected_tahsil = await self._select_option(
            page,
            mode_cfg["tahsil_select"],
            criteria.get("tahsil"),
            "Tahsil",
            dependent_selector=mode_cfg["village_select"],
        )
        selected_village = await self._select_option(
            page,
            mode_cfg["village_select"],
            criteria.get("village") or criteria.get("area"),
            "Village",
        )
        prop_val = criteria.get("property_number") or criteria.get("attribute_value")
        await self._fill_input(page, mode_cfg["property_input"], prop_val, "Property / Survey / CTS No.")
        label = selected_village or selected_tahsil or selected_dist or criteria.get("district") or "IGR Maharashtra"
        return mode_key, mode_cfg, label

    async def _save_record(
        self,
        index_page: Page | None,
        row_cells: list[str],
        criteria: dict,
        fallback_sro: str,
        fallback_year: int,
        downloaded_file: tuple[Path, str] | None = None,
    ) -> bool:
        html_content = ""
        text_content = " | ".join(row_cells)
        if index_page is not None:
            try:
                html_content = await index_page.content()
                text_content = await index_page.inner_text("body")
            except Exception:
                pass

        parsed = parse_index_ii_text(
            text=text_content,
            row_cells=row_cells,
            fallback_sro=criteria.get("sro") or fallback_sro,
            fallback_year=fallback_year,
        )

        # Optional client-side party name filter if user provided party_name
        party_filter = (criteria.get("party_name") or "").strip().lower()
        if party_filter:
            searchable = f"{text_content} {' '.join(row_cells)}".lower()
            if party_filter not in searchable:
                self._log(
                    f"Skipping document {parsed['document_number']} (does not match party filter '{criteria.get('party_name')}').",
                    step="EXTRACT",
                )
                return False

        safe_doc = re.sub(r"[^A-Za-z0-9_\-]", "_", parsed["document_number"])
        saved_path: Path | None = None
        mime_type = "application/pdf"

        if downloaded_file is not None:
            saved_path, mime_type = downloaded_file
        elif index_page is not None:
            pdf_name = f"IndexII_{safe_doc}_{parsed['registration_year']}_{self.job_id.hex[:8]}.pdf"
            pdf_path = storage_service.build_path(pdf_name)
            try:
                await index_page.pdf(path=str(pdf_path), format="A4", print_background=True)
                saved_path = pdf_path
                mime_type = "application/pdf"
            except Exception:
                html_name = f"IndexII_{safe_doc}_{parsed['registration_year']}_{self.job_id.hex[:8]}.html"
                saved_path = storage_service.save_text(html_name, html_content)
                mime_type = "text/html"

        db = SessionLocal()
        try:
            record = (
                db.query(PropertyRecord)
                .filter(
                    PropertyRecord.sro_name == parsed["sro_name"],
                    PropertyRecord.document_number == parsed["document_number"],
                    PropertyRecord.registration_year == parsed["registration_year"],
                )
                .first()
            )
            district_val = criteria.get("district")
            tahsil_or_village = criteria.get("village") or criteria.get("area") or criteria.get("tahsil")
            if not record:
                record = PropertyRecord(
                    district=str(district_val)[:150] if district_val else None,
                    tahsil_or_village=str(tahsil_or_village)[:255] if tahsil_or_village else None,
                    sro_name=parsed["sro_name"],
                    document_number=parsed["document_number"],
                    registration_year=parsed["registration_year"],
                    registration_date=parsed["registration_date"],
                    article_type=parsed["article_type"],
                    consideration_amount=parsed["consideration_amount"],
                    market_value=parsed["market_value"],
                    party_details=parsed["party_details"],
                    property_details=parsed["property_details"],
                    survey_cts_number=parsed["survey_cts_number"],
                    raw_html_snapshot=html_content[:50000] if html_content else None,
                )
                db.add(record)
                db.flush()
            else:
                # Enrich existing record if fields were previously missing
                for attr in (
                    "registration_date",
                    "article_type",
                    "consideration_amount",
                    "market_value",
                    "party_details",
                    "survey_cts_number",
                ):
                    if getattr(record, attr) is None and parsed[attr] is not None:
                        setattr(record, attr, parsed[attr])

            job = db.query(SearchJob).filter(SearchJob.id == self.job_id).first()
            if job and record not in job.records:
                job.records.append(record)

            if saved_path and saved_path.exists():
                doc_file = DocumentFile(
                    record_id=record.id,
                    file_name=saved_path.name,
                    file_path=str(saved_path),
                    mime_type=mime_type,
                    file_size_bytes=saved_path.stat().st_size,
                )
                db.add(doc_file)

            db.commit()
            self._log(
                f"Saved record {parsed['document_number']} ({parsed['sro_name']})"
                + (f" with document {saved_path.name}" if saved_path else "."),
                step="EXTRACT",
            )
            return True
        finally:
            db.close()

    async def _open_and_extract_row(
        self,
        context: BrowserContext,
        page: Page,
        table_loc,
        row_index: int,
        row_cells: list[str],
        criteria: dict,
        fallback_sro: str,
        fallback_year: int,
    ) -> bool:
        rows = table_loc.locator("tr")
        row = rows.nth(row_index)
        link = row.locator(COMMON_SELECTORS["index_ii_link"]).first
        if await link.count() == 0:
            return False

        existing_pages = set(context.pages)
        downloaded_file: tuple[Path, str] | None = None
        popup_page: Page | None = None

        await self._arm_prm_listener(page)
        # IndexII postback on the government portal can take 10-30s before opening popup/download or updating #upReportSearch
        download_task = asyncio.create_task(page.wait_for_event("download", timeout=30000))
        page_task = asyncio.create_task(context.wait_for_event("page", timeout=30000))
        prm_task = asyncio.create_task(self._wait_for_prm_end(page, timeout=30.0))
        try:
            await link.click(timeout=15000, no_wait_after=True)
            done, pending = await asyncio.wait(
                {download_task, page_task, prm_task},
                timeout=32.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            # If PRM completed first, wait briefly in case it triggered window.open() or download right after endRequest
            if prm_task in done and download_task not in done and page_task not in done:
                done2, pending2 = await asyncio.wait(
                    {download_task, page_task},
                    timeout=5.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                done |= done2
                pending = pending2

            for t in pending:
                t.cancel()
            if download_task in done and not download_task.exception():
                dl = download_task.result()
                fname = dl.suggested_filename or f"IndexII_{self.job_id.hex[:8]}.pdf"
                dest = storage_service.build_path(fname)
                await dl.save_as(str(dest))
                mime = "application/pdf" if dest.suffix.lower() == ".pdf" else "application/octet-stream"
                downloaded_file = (dest, mime)
            elif page_task in done and not page_task.exception():
                popup_page = page_task.result()
        finally:
            for t in (download_task, page_task, prm_task):
                if not t.done():
                    t.cancel()

        if popup_page is None:
            new_pages = [p for p in context.pages if p not in existing_pages and not p.is_closed()]
            if new_pages:
                popup_page = new_pages[-1]

        if downloaded_file is not None:
            return await self._save_record(None, row_cells, criteria, fallback_sro, fallback_year, downloaded_file=downloaded_file)

        if popup_page is not None:
            popup_page.set_default_timeout(30000)
            await self._wait_for_postback(popup_page, delay=0.5)
            try:
                return await self._save_record(popup_page, row_cells, criteria, fallback_sro, fallback_year)
            finally:
                if not popup_page.is_closed():
                    await popup_page.close()

        # Fallback: check if same-page navigation or inline detail modal opened
        await self._wait_for_postback(page, delay=0.5)
        return await self._save_record(page, row_cells, criteria, fallback_sro, fallback_year)

    async def _extract_results(self, context: BrowserContext, page: Page, criteria: dict, fallback_sro: str) -> int:
        try:
            fallback_year = int(criteria.get("year") or datetime.utcnow().year)
        except ValueError:
            fallback_year = datetime.utcnow().year

        table_loc = page.locator("table[id*='RegistrationGrid' i], table[id*='Grid' i]").first
        if await table_loc.count() == 0 or not await table_loc.is_visible():
            table_loc = page.locator("table:has(input[value*='Index' i]), table:has(a:has-text('Index')), table:has(input[value*='सूची'])").first

        if await table_loc.count() == 0 or not await table_loc.is_visible():
            try:
                visible_tables = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('table')).filter(t => {
                        const r = t.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && t.querySelectorAll('tr').length >= 2;
                    }).map(t => ({ id: t.id || '', rows: t.querySelectorAll('tr').length, sample: (t.innerText || '').slice(0, 120) }))"""
                )
                self._log(f"Visible tables snapshot: {visible_tables}", level="WARNING", step="RESULTS")
            except Exception:
                pass
            self._log("No results table rendered for search criteria.", level="WARNING", step="RESULTS")
            return 0

        try:
            await table_loc.scroll_into_view_if_needed(timeout=3000)
            table_id = await table_loc.get_attribute("id") or "(unnamed)"
            self._log(f"Found results table '{table_id}'.", step="RESULTS")
        except Exception:
            pass

        page_num = 1
        total_saved = 0

        while True:
            self._check_cancelled()
            self._log(f"Scanning search results page {page_num} ({fallback_sro}).", step="RESULTS")
            rows = table_loc.locator("tr")
            row_count = await rows.count()

            for i in range(row_count):
                self._check_cancelled()
                row = rows.nth(i)
                if await row.locator(COMMON_SELECTORS["index_ii_link"]).count() == 0:
                    continue
                row_cells = await row.locator("td").all_inner_texts()
                if await self._open_and_extract_row(context, page, table_loc, i, row_cells, criteria, fallback_sro, fallback_year):
                    total_saved += 1

            next_pager = page.locator(f"a[href*='Page${page_num + 1}']").first
            if await next_pager.count() == 0:
                break
            page_num += 1
            await self._arm_prm_listener(page)
            await next_pager.click(timeout=20000, no_wait_after=True)
            await self._wait_for_prm_end(page, timeout=30.0)

        self._log(f"Saved {total_saved} Index-II record(s) for {fallback_sro}.", step="EXTRACT")
        return total_saved

    async def run(self):
        self._set_status("PROCESSING", error=None, portal_notice=None)
        self._log("Launching Playwright Chromium browser.", step="INIT")
        search_type, criteria, cancelled = self._get_job_snapshot()
        if cancelled:
            self._set_status("CANCELLED")
            return

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=settings.headless,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
                context = await browser.new_context(accept_downloads=True)
                page = await context.new_page()
                page.set_default_timeout(30000)
                self._attach_dialog_handler(page)

                await self._goto_with_retry(page, settings.igr_portal_url, attempts=3)
                await self._wait_for_postback(page, delay=0.8)
                await self._dismiss_popup_if_present(page)

                _, mode_cfg, label = await self._prepare_mode_and_fill(page, search_type, criteria)

                # Up to 3 CAPTCHA verification attempts in the same live session
                submitted_ok = False
                for attempt in range(1, 4):
                    self._check_cancelled()
                    if attempt > 1:
                        # Portal resets cascading selects like #ddlSROName after a failed CAPTCHA submit
                        if search_type == "DOCUMENT" and criteria.get("sro"):
                            sro_loc = page.locator(mode_cfg["sro_select"]).first
                            try:
                                cur_sro = (await sro_loc.input_value()).strip()
                                if not cur_sro or cur_sro == "0" or cur_sro.startswith("---"):
                                    await self._select_option(page, mode_cfg["sro_select"], criteria.get("sro"), "Sub-Registrar Office (SRO)")
                            except Exception:
                                pass
                    should_submit = await self._request_manual_captcha(page, mode_cfg)
                    if not should_submit:
                        if not await self._has_results_table(page):
                            await self._wait_for_prm_end(page, timeout=30.0)
                        submitted_ok = True
                        break

                    await self._wait_for_loading_to_finish(page)
                    self.last_dialog_message = None

                    if not await self._has_results_table(page):
                        await self._arm_prm_listener(page)
                        submit_btn = page.locator(mode_cfg["search_btn"]).first
                        await submit_btn.click(timeout=30000, no_wait_after=True)
                        self._log(f"Submitted search (attempt {attempt}/3). Waiting for portal response.", step="SEARCH")
                        await self._wait_for_prm_end(page, timeout=45.0)

                    is_captcha_err, portal_msg = await self._check_portal_error(page)
                    if is_captcha_err:
                        self._log(
                            f"Portal rejected CAPTCHA ({portal_msg}). Retrying with a fresh CAPTCHA.",
                            level="WARNING",
                            step="CAPTCHA",
                        )
                        continue
                    if portal_msg:
                        low_msg = portal_msg.lower()
                        if low_msg.startswith("select ") or "please select" in low_msg or "please enter" in low_msg:
                            raise ValueError(f"Portal validation error: {portal_msg}")
                        self._set_status("PROCESSING", portal_notice=portal_msg)
                        self._log(f"Portal message: {portal_msg}", level="INFO", step="RESULTS")
                    self._save_verified_captcha()  # portal accepted it -> label is trustworthy
                    submitted_ok = True
                    break

                if not submitted_ok:
                    raise ValueError("CAPTCHA verification failed after 3 attempts.")

                total_records = await self._extract_results(context, page, criteria, fallback_sro=label)
                if total_records == 0:
                    self._set_status(
                        "COMPLETED",
                        portal_notice="Search completed cleanly, but no matching records were returned by the portal.",
                    )
                else:
                    self._set_status("COMPLETED")
                self._log(f"Finished job. Total records saved: {total_records}.", step="COMPLETE")
                await browser.close()
        except JobCancelledError as exc:
            self._log(str(exc), level="WARNING", step="CANCELLED")
            self._set_status("CANCELLED", error=str(exc))
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            self._log(err_msg, level="ERROR", step="FAILED")
            self._set_status("FAILED", error=err_msg)


async def execute_igr_job(job_id: UUID):
    bot = IGRPortalBot(job_id)
    await bot.run()