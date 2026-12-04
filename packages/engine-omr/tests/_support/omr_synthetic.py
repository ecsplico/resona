"""Synthetic paper forms for the OMR tests: generator, mark painter, scanner distortions, zip builder.

Everything is drawn with OpenCV at 200 dpi A4 (1654 x 2339 px) from a seed: printed title
and random text (texture for ORB), a ruled table with rows of four boxes holding the digits
0-3, and on page 1 a three-option checkbox and a text area. No real scans are used.
"""

from __future__ import annotations

import io
import json
import random
import string
import zipfile
from dataclasses import dataclass, field

import cv2
import numpy as np
import pypdfium2 as pdfium

WIDTH, HEIGHT = 1654, 2339
BLUE = (165, 70, 25)
BLACK = (35, 35, 35)
FONT = cv2.FONT_HERSHEY_SIMPLEX


@dataclass
class Row:
    id: str
    page: int
    cells: list[tuple[int, int, int, int]]
    """Pixel boxes of options 0..3."""


@dataclass
class SynthForm:
    id: str
    pages: dict[int, np.ndarray]
    rows: list[Row]
    checkbox: tuple[int, list[tuple[int, int, int, int]]]
    """(page, pixel boxes of options a, b, c)."""
    text_box: tuple[int, tuple[int, int, int, int]]
    extra: dict = field(default_factory=dict)

    def layout(self) -> dict:
        """omr-layout/v1 document."""
        fields = [
            {"id": row.id, "page": row.page, "select": "single",
             "options": [{"value": k, "box": frac(cell)} for k, cell in enumerate(row.cells)]}
            for row in self.rows
        ]
        page, boxes = self.checkbox
        fields.append({"id": "who", "page": page, "select": "multi",
                       "options": [{"value": v, "box": frac(b)} for v, b in zip("abc", boxes)]})
        page, box = self.text_box
        fields.append({"id": "remarks", "page": page, "select": "text", "box": frac(box)})
        return {"schema": "omr-layout/v1", "id": self.id, "version": "1",
                "pages": [{"n": n, "image": f"pages/{n}.png"} for n in sorted(self.pages)], "fields": fields}

    def surveyjs(self) -> dict:
        """The same form as SurveyJS: rows as one matrix spanning both pages, checkbox, comment."""
        rows = {row.id: {"page": row.page, "cells": {str(k): frac(c) for k, c in enumerate(row.cells)}}
                for row in self.rows}
        page, boxes = self.checkbox
        text_page, text_box = self.text_box
        return {"title": "Synthetic", "pages": [{"name": "p1", "elements": [
            {"type": "matrix", "name": "items", "columns": [0, 1, 2, 3],
             "rows": [row.id for row in self.rows], "omr": {"page": 1, "rows": rows}},
            {"type": "checkbox", "name": "who", "choices": ["a", "b", "c"],
             "omr": {"page": page, "cells": {v: frac(b) for v, b in zip("abc", boxes)}}},
            {"type": "comment", "name": "remarks", "omr": {"page": text_page, "box": frac(text_box)}},
        ]}]}


def frac(box: tuple[int, int, int, int]) -> list[float]:
    x, y, w, h = box
    return [x / WIDTH, y / HEIGHT, w / WIDTH, h / HEIGHT]


def _words(rng: random.Random, n: int) -> str:
    return " ".join("".join(rng.choices(string.ascii_letters, k=rng.randint(3, 9))) for _ in range(n))


def make_form(form_id: str, seed: int, *, pages: int = 2, rows_per_page: int = 22,
              top: int = 430, row_height: int = 70, box_x: int = 1130) -> SynthForm:
    rng = random.Random(seed)
    images: dict[int, np.ndarray] = {}
    rows: list[Row] = []
    checkbox = text_box = None
    for n in range(1, pages + 1):
        im = np.full((HEIGHT, WIDTH, 3), 255, np.uint8)
        cv2.putText(im, f"{form_id.upper()} Fragebogen Seite {n}", (90, 150), FONT, 1.6, (0, 0, 0), 3, cv2.LINE_AA)
        for i in range(4):
            cv2.putText(im, _words(rng, 7), (90, 220 + 42 * i), FONT, 0.85, (0, 0, 0), 2, cv2.LINE_AA)
        cv2.rectangle(im, (80, top - 40), (WIDTH - 80, top + rows_per_page * row_height + 10), (0, 0, 0), 2)
        for r in range(rows_per_page):
            y = top + r * row_height
            number = (n - 1) * rows_per_page + r + 1
            cv2.putText(im, f"{number}. {_words(rng, rng.randint(2, 5))}", (100, y + 38), FONT, 0.75,
                        (0, 0, 0), 2, cv2.LINE_AA)
            cv2.line(im, (80, y + row_height - 4), (WIDTH - 80, y + row_height - 4), (120, 120, 120), 1)
            cells = []
            for k in range(4):
                x = box_x + k * 110
                cell = (x, y + 6, 58, 50)
                cv2.rectangle(im, (x, y + 6), (x + 58, y + 56), (0, 0, 0), 2)
                cv2.putText(im, str(k), (x + 20, y + 42), FONT, 0.9, (0, 0, 0), 2, cv2.LINE_AA)
                cells.append(cell)
            rows.append(Row(id=f"{form_id.replace('-', '_')}_{number:02d}", page=n, cells=cells))
        bottom = top + rows_per_page * row_height + 60
        if n == 1:
            cv2.putText(im, "Ausgefuellt von:", (100, bottom + 40), FONT, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
            boxes = []
            for k, label in enumerate(("Mutter", "Vater", "Andere")):
                x = 420 + k * 260
                cv2.rectangle(im, (x, bottom + 8), (x + 50, bottom + 52), (0, 0, 0), 2)
                cv2.putText(im, label, (x + 62, bottom + 42), FONT, 0.75, (0, 0, 0), 2, cv2.LINE_AA)
                boxes.append((x, bottom + 8, 50, 44))
            checkbox = (1, boxes)
            cv2.putText(im, "Bemerkungen:", (100, bottom + 120), FONT, 0.8, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.rectangle(im, (100, bottom + 140), (1400, bottom + 240), (0, 0, 0), 2)
            text_box = (1, (100, bottom + 140, 1300, 100))
        cv2.putText(im, f"{_words(rng, 3)} - {n}/{pages}", (90, HEIGHT - 90), FONT, 0.7, (0, 0, 0), 2, cv2.LINE_AA)
        images[n] = im
    return SynthForm(id=form_id, pages=images, rows=rows, checkbox=checkbox, text_box=text_box)


# ── Marks ────────────────────────────────────────────────────────────────────


def _jitter(rng: random.Random, cell, amount=0.12):
    x, y, w, h = cell
    return x + rng.uniform(-amount, amount) * w, y + rng.uniform(-amount, amount) * h, w, h


def cross(im, cell, color, rng, *, spill: int = 0):
    """An X over the cell; ``spill`` px: the second stroke runs on downward (into the next row)."""
    x, y, w, h = _jitter(rng, cell)
    t = rng.choice((2, 3))
    cv2.line(im, (int(x + 0.1 * w), int(y + 0.1 * h)), (int(x + 0.9 * w), int(y + 0.9 * h)), color, t, cv2.LINE_AA)
    end = (int(x + 0.1 * w - 0.2 * spill), int(y + 0.9 * h + spill))
    cv2.line(im, (int(x + 0.9 * w), int(y + 0.1 * h)), end, color, t, cv2.LINE_AA)


def circle(im, cell, color, rng):
    """A ring around the printed digit, a bit larger than the box."""
    x, y, w, h = _jitter(rng, cell, 0.06)
    axes = (int(0.62 * w), int(0.6 * h))
    cv2.ellipse(im, (int(x + w / 2), int(y + h / 2)), axes, rng.uniform(-20, 20), 15, 345, color, 3, cv2.LINE_AA)


def dot(im, cell, color, rng):
    x, y, w, h = _jitter(rng, cell, 0.08)
    cv2.circle(im, (int(x + w / 2), int(y + h / 2)), int(0.34 * min(w, h)), color, -1, cv2.LINE_AA)


def scribble(im, cell, color, rng):
    """A correction: the cell crossed out with dense zig-zag strokes."""
    x, y, w, h = cell
    points = []
    for i in range(9):
        points.append((int(x + 0.08 * w + (0.84 * w) * (i % 2)), int(y + 0.1 * h + i * 0.1 * h)))
    cv2.polylines(im, [np.int32(points)], False, color, 3, cv2.LINE_AA)


PAINTERS = {"cross": cross, "circle": circle, "dot": dot}


@dataclass
class Truth:
    kind: str
    """clear | blank | double | correction | spill_target"""
    value: int | None = None


def fill(form: SynthForm, seed: int, color_of_page: dict[int, tuple[int, int, int]]) -> tuple[dict[int, np.ndarray], dict[str, Truth]]:
    """Paint marks on copies of the reference pages; returns pages and the truth per row id.

    Mix per page: mostly one clear mark (cross/circle/dot), some blank rows, one double mark,
    one correction (scribbled-out box plus a cross elsewhere), one cross whose stroke spills
    down into the next (blank) row. Page 1 also gets two checkbox marks and handwriting."""
    rng = random.Random(seed)
    pages = {n: im.copy() for n, im in form.pages.items()}
    truth: dict[str, Truth] = {}
    by_page: dict[int, list[Row]] = {}
    for row in form.rows:
        by_page.setdefault(row.page, []).append(row)
    for n, rows in by_page.items():
        im, color = pages[n], color_of_page[n]
        special = {2: "double", 5: "correction", 8: "spill", 9: "blank", 13: "blank", 17: "blank"}
        for i, row in enumerate(rows):
            kind = special.get(i, "clear")
            if special.get(i - 1) == "spill":
                truth[row.id] = Truth("spill_target")
                continue
            if kind == "blank":
                truth[row.id] = Truth("blank")
                continue
            value = rng.randrange(4)
            if kind == "clear":
                PAINTERS[rng.choice(tuple(PAINTERS))](im, row.cells[value], color, rng)
                truth[row.id] = Truth("clear", value)
            elif kind == "double":
                other = (value + rng.randint(1, 3)) % 4
                cross(im, row.cells[value], color, rng)
                cross(im, row.cells[other], color, rng)
                truth[row.id] = Truth("double")
            elif kind == "correction":
                wrong = (value + rng.randint(1, 3)) % 4
                cross(im, row.cells[wrong], color, rng)
                scribble(im, row.cells[wrong], color, rng)
                cross(im, row.cells[value], color, rng)
                truth[row.id] = Truth("correction", value)
            elif kind == "spill":
                cross(im, row.cells[value], color, rng, spill=45)
                truth[row.id] = Truth("clear", value)
    page, boxes = form.checkbox
    cross(pages[page], boxes[0], color_of_page[page], rng)
    cross(pages[page], boxes[2], color_of_page[page], rng)
    text_page, (x, y, w, h) = form.text_box
    cv2.putText(pages[text_page], "sehr unruhig", (x + 30, y + 65), cv2.FONT_HERSHEY_SCRIPT_SIMPLEX, 1.6,
                color_of_page[text_page], 3, cv2.LINE_AA)
    return pages, truth


# ── Scanner ──────────────────────────────────────────────────────────────────


def distort(im: np.ndarray, angle: float, tx: float, ty: float, scale: float, seed: int = 0) -> np.ndarray:
    """Rotate/shift/scale, paper tone and sensor noise, slight blur (Kenny ``abnahme.synthetisch``)."""
    h, w = im.shape[:2]
    matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, scale)
    matrix[:, 2] += (tx, ty)
    out = cv2.warpAffine(im, matrix, (w, h), flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
    noise = np.random.default_rng(seed).normal(0, 3, out.shape)
    out = np.clip(out.astype(np.float32) * 0.96 + noise, 0, 255).astype(np.uint8)
    return cv2.GaussianBlur(out, (3, 3), 0.8)


def jpeg(im: np.ndarray, quality: int = 70) -> bytes:
    ok, buf = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, quality,
                                         cv2.IMWRITE_JPEG_SAMPLING_FACTOR, cv2.IMWRITE_JPEG_SAMPLING_FACTOR_420])
    assert ok
    return buf.tobytes()


def png(im: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", im)
    assert ok
    return buf.tobytes()


def pdf_from_jpegs(jpegs: list[bytes], dpi: int = 200) -> bytes:
    """A scanner-style PDF: one JPEG image filling each page."""
    pdf = pdfium.PdfDocument.new()
    for data in jpegs:
        h, w = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE).shape
        width, height = w * 72 / dpi, h * 72 / dpi
        page = pdf.new_page(width, height)
        image = pdfium.PdfImage.new(pdf)
        image.load_jpeg(io.BytesIO(data), inline=True)
        image.set_matrix(pdfium.PdfMatrix().scale(width, height))
        page.insert_obj(image)
        page.gen_content()
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def bundle(scan: bytes | list[bytes], forms: dict[str, dict], references: dict[str, dict[int, np.ndarray]]) -> bytes:
    """Zip with ``scan.pdf`` (bytes) or ``scan-NNN.png`` (list), and ``forms/<id>/form.json`` + pages."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        if isinstance(scan, bytes):
            z.writestr("scan.pdf", scan)
        else:
            for i, data in enumerate(scan, 1):
                z.writestr(f"scan-{i:03d}.png", data)
        for form_id, document in forms.items():
            z.writestr(f"forms/{form_id}/form.json", json.dumps(document))
            for n, im in references[form_id].items():
                z.writestr(f"forms/{form_id}/pages/{n}.png", png(im))
    return out.getvalue()
