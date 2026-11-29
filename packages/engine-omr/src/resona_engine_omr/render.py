"""Scan pages as BGR rasters: PDF pages rendered with pypdfium2, PNG pages decoded."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import cv2
import numpy as np
import pypdfium2 as pdfium

from .bundle import Bundle, InvalidOmrBundle


def page_count(bundle: Bundle) -> int:
    if bundle.scan_pdf is None:
        return len(bundle.scan_images)
    with _open_pdf(bundle.scan_pdf) as pdf:
        return len(pdf)


def scan_pages(bundle: Bundle, *, dpi: int, first: int, last: int) -> Iterator[tuple[int, np.ndarray]]:
    """Yield ``(1-based scan page, BGR image)`` for pages ``first..last`` (inclusive), one at a time."""
    if bundle.scan_pdf is None:
        for number in range(first, last + 1):
            image = cv2.imdecode(np.frombuffer(bundle.scan_images[number - 1], np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise InvalidOmrBundle(f"scan page {number} is not a readable PNG")
            yield number, image
        return
    with _open_pdf(bundle.scan_pdf) as pdf:
        for number in range(first, last + 1):
            page = pdf[number - 1]
            try:
                bitmap = page.render(scale=dpi / 72, may_draw_forms=False)
                try:
                    yield number, _bgr(bitmap)
                finally:
                    bitmap.close()
            finally:
                page.close()


def _bgr(bitmap: pdfium.PdfBitmap) -> np.ndarray:
    array = bitmap.to_numpy()
    mode = bitmap.mode
    if mode in ("BGRA", "BGRX"):
        return np.ascontiguousarray(array[..., :3])
    if mode == "BGR":
        return np.ascontiguousarray(array)
    if mode in ("RGBA", "RGBX"):
        return cv2.cvtColor(array, cv2.COLOR_RGBA2BGR)
    if mode == "RGB":
        return cv2.cvtColor(array, cv2.COLOR_RGB2BGR)
    if mode == "L":
        return cv2.cvtColor(array, cv2.COLOR_GRAY2BGR)
    raise InvalidOmrBundle(f"unexpected PDF bitmap mode {mode}")


@contextmanager
def _open_pdf(data: bytes) -> Iterator[pdfium.PdfDocument]:
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise InvalidOmrBundle("scan.pdf is not a readable PDF") from exc
    try:
        yield pdf
    finally:
        pdf.close()
