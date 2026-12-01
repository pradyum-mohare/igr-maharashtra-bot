"""OCR solver for the IGR portal CAPTCHA (6 chars, A-Z / 0-9, dark text on flat background).

Place at: backend/app/captcha/ocr_solver.py  (and add an empty __init__.py next to it).
Requires: pip install ddddocr pillow
"""

import io
import re

import ddddocr
from PIL import Image, ImageOps

EXPECTED_LEN = 6

# Load the model once at import time; loading per call is slow.
_ocr = ddddocr.DdddOcr(show_ad=False)


def _prep(png: bytes) -> bytes:
    """Light preprocessing: grayscale, autocontrast, 4x upscale, white border."""
    img = Image.open(io.BytesIO(png)).convert("L")
    img = ImageOps.autocontrast(img)
    img = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
    img = ImageOps.expand(img, border=20, fill=255)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def solve_captcha(png: bytes) -> str | None:
    """Return a 6-char uppercase alphanumeric guess, or None if no valid-length result."""
    for data in (_prep(png), png):  # preprocessed first, raw image as backup
        raw = _ocr.classification(data)
        text = re.sub(r"[^A-Z0-9]", "", raw.upper())
        if len(text) == EXPECTED_LEN:
            return text
    return None


def warmup() -> None:
    """Optional: call once at FastAPI startup so the first real job isn't slow."""
    blank = Image.new("RGB", (70, 30), (160, 230, 160))
    buf = io.BytesIO()
    blank.save(buf, "PNG")
    try:
        _ocr.classification(buf.getvalue())
    except Exception:
        pass