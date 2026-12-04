"""Synthetic form-OMR bundle for ``prepare``: one printed form page and a filled, slightly rotated scan of it.

Generated in code (OpenCV, a dependency of the ``omr`` extra) instead of shipped as a file, so the
fixture stays tiny in the wheel and holds no real form or handwriting. The form has
:data:`FIELDS` rows of four numbered boxes (single choice); only :data:`MARKED_FIELD` is crossed,
at option :data:`MARKED_VALUE`, every other row stays blank.
"""

from __future__ import annotations

import io
import json
import random
import string
import zipfile

FORM_ID = "prepare-synthetic"
FIELDS = 4
MARKED_FIELD = "item_2"
MARKED_VALUE = 2

_WIDTH, _HEIGHT = 1240, 1754  # A4 at 150 dpi
_TOP, _ROW, _BOX_X, _BOX_STEP, _BOX = 520, 90, 760, 100, 56


def _cells(row: int) -> list[tuple[int, int, int, int]]:
    y = _TOP + row * _ROW
    return [(_BOX_X + k * _BOX_STEP, y + 12, _BOX, _BOX) for k in range(4)]


def _frac(box: tuple[int, int, int, int]) -> list[float]:
    x, y, w, h = box
    return [x / _WIDTH, y / _HEIGHT, w / _WIDTH, h / _HEIGHT]


def _layout() -> dict:
    return {
        "schema": "omr-layout/v1",
        "id": FORM_ID,
        "version": "1",
        "pages": [{"n": 1, "image": "pages/1.png"}],
        "fields": [
            {"id": f"item_{row + 1}", "page": 1, "select": "single",
             "options": [{"value": k, "box": _frac(cell)} for k, cell in enumerate(_cells(row))]}
            for row in range(FIELDS)
        ],
    }


def _reference():
    import cv2
    import numpy as np

    rng = random.Random(7)
    font = cv2.FONT_HERSHEY_SIMPLEX
    image = np.full((_HEIGHT, _WIDTH, 3), 255, np.uint8)
    cv2.putText(image, "Synthetischer Fragebogen", (70, 120), font, 1.4, (0, 0, 0), 3, cv2.LINE_AA)
    # Printed filler text: texture the page registration matches on.
    for line in range(8):
        words = " ".join("".join(rng.choices(string.ascii_letters, k=rng.randint(3, 9))) for _ in range(6))
        cv2.putText(image, words, (70, 190 + 36 * line), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
    cv2.rectangle(image, (60, _TOP - 30), (_WIDTH - 60, _TOP + FIELDS * _ROW + 20), (0, 0, 0), 2)
    for row in range(FIELDS):
        y = _TOP + row * _ROW
        words = " ".join("".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 8))) for _ in range(3))
        cv2.putText(image, f"{row + 1}. {words}", (80, y + 50), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
        for k, (x, by, w, h) in enumerate(_cells(row)):
            cv2.rectangle(image, (x, by), (x + w, by + h), (0, 0, 0), 2)
            cv2.putText(image, str(k), (x + 18, by + 40), font, 0.9, (0, 0, 0), 2, cv2.LINE_AA)
    for line in range(4):
        words = " ".join("".join(rng.choices(string.ascii_letters, k=rng.randint(3, 9))) for _ in range(5))
        cv2.putText(image, words, (70, 1100 + 40 * line), font, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
    return image


def _scan(reference):
    """A blue cross in the marked box, then a scanner's small rotation and shift."""
    import cv2

    image = reference.copy()
    row = int(MARKED_FIELD.rsplit("_", 1)[1]) - 1
    x, y, w, h = _cells(row)[MARKED_VALUE]
    blue = (165, 70, 25)
    cv2.line(image, (x + 8, y + 8), (x + w - 8, y + h - 8), blue, 3, cv2.LINE_AA)
    cv2.line(image, (x + w - 8, y + 8), (x + 8, y + h - 8), blue, 3, cv2.LINE_AA)
    matrix = cv2.getRotationMatrix2D((_WIDTH / 2, _HEIGHT / 2), 0.8, 1.0)
    matrix[:, 2] += (12, -9)
    return cv2.warpAffine(image, matrix, (_WIDTH, _HEIGHT), borderValue=(255, 255, 255))


def _png(image) -> bytes:
    import cv2

    ok, buffer = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError("could not encode the synthetic OMR page")
    return buffer.tobytes()


def omr_bundle() -> bytes:
    """The zip an ``omr`` job uploads: ``scan-0001.png`` and ``forms/<id>/{form.json,pages/1.png}``."""
    reference = _reference()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("scan-0001.png", _png(_scan(reference)))
        archive.writestr(f"forms/{FORM_ID}/form.json", json.dumps(_layout()))
        archive.writestr(f"forms/{FORM_ID}/pages/1.png", _png(reference))
    return out.getvalue()
