"""Scan pages as BGR rasters: PDF pages rendered with pypdfium2, PNG pages decoded."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import cv2
import numpy as np
import pypdfium2 as pdfium

from .bundle import Bundle, InvalidOmrBundle, check_pixels, decode_png


def page_count(bundle: Bundle) -> int:
    if bundle.scan_pdf is None:
        return len(bundle.scan_images)
    with _open_pdf(bundle.scan_pdf) as pdf:
        return len(pdf)


def scan_pages(bundle: Bundle, *, dpi: int, first: int, last: int) -> Iterator[tuple[int, np.ndarray]]:
    """Yield ``(1-based scan page, BGR image)`` for pages ``first..last`` (inclusive), one at a time."""
    if bundle.scan_pdf is None:
        for number in range(first, last + 1):
            yield number, decode_png(bundle.scan_images[number - 1], f"scan page {number}")
        return
    scale = dpi / 72
    with _open_pdf(bundle.scan_pdf) as pdf:
        for number in range(first, last + 1):
            try:
                page = pdf[number - 1]
            except pdfium.PdfiumError as exc:
                raise InvalidOmrBundle(f"scan.pdf page {number} cannot be read") from exc
            try:
                width, height = page.get_size()
                check_pixels(width * scale, height * scale, f"scan.pdf page {number} at {dpi} dpi")
                try:
                    bitmap = page.render(scale=scale, may_draw_forms=False)
                except pdfium.PdfiumError as exc:
                    raise InvalidOmrBundle(f"scan.pdf page {number} cannot be rendered") from exc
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
