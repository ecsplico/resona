"""Behavioural tests for form OMR on synthetic forms (``_support/omr_synthetic.py``).

Each scan is a filled synthetic form, distorted like a scanner (rotation, shift, scale,
blur, JPEG 70 with 4:2:0 chroma), wrapped into a zip with the form and its reference pages.
"""

from __future__ import annotations

import io
import json
import random
import stat
import struct
import zipfile
from functools import cache
from pathlib import Path

import omr_synthetic as s
import pypdfium2 as pdfium
import pytest
from resona_engine_omr import CALIBRATION, MAX_PIXELS, InvalidOmrBundle, convert_omr
from resona_engine_omr import bundle as bundle_module
from resona_job_core import JobResult
from resona_job_core.omr import BLANK_KEY, OmrResult
from resona_job_core.options import OmrOptions

FORM_A = "synth-a"
FORM_B = "synth-b"
VARIANTS = 8


@cache
def form(form_id: str) -> s.SynthForm:
    return s.make_form(form_id, {FORM_A: 1, FORM_B: 2}[form_id])


def _distortion(rng: random.Random) -> tuple[float, float, float, float]:
    return rng.uniform(-2, 2), rng.uniform(-40, 40), rng.uniform(-40, 40), rng.uniform(0.99, 1.01)


def _scan(images, rng: random.Random) -> list[bytes]:
    return [s.jpeg(s.distort(im, *_distortion(rng), seed=i)) for i, im in enumerate(images)]


def _write(tmp_path: Path, content: bytes, name: str = "job.zip") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _omr(result: JobResult) -> dict:
    return result.structured["omr"]


@cache
def _filled(variant: int):
    """Variant ``variant`` of form A: its filled pages, truth, zip and scan PDF."""
    rng = random.Random(variant)
    colours = {1: rng.choice([s.BLUE, s.BLACK]), 2: rng.choice([s.BLUE, s.BLACK])}
    pages, truth = s.fill(form(FORM_A), 1000 + variant, colours)
    scan = s.pdf_from_jpegs(_scan([pages[1], pages[2]], rng))
    content = s.bundle(scan, {FORM_A: form(FORM_A).layout()}, {FORM_A: form(FORM_A).pages})
    return pages, truth, content, scan


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> list[tuple[dict, dict]]:
    """(truth, omr result) for every variant."""
    tmp = tmp_path_factory.mktemp("omr")
    out = []
    for variant in range(VARIANTS):
        _, truth, content, _ = _filled(variant)
        result = convert_omr(_write(tmp, content, f"v{variant}.zip"), options=OmrOptions())
        out.append((truth, _omr(result)))
    return out


# ── Accuracy ─────────────────────────────────────────────────────────────────


def test_no_ok_field_carries_a_wrong_value(runs):
    wrong = [
        (i, field_id, truth.kind, result["fields"][field_id]["value"])
        for i, (truths, result) in enumerate(runs)
        for field_id, truth in truths.items()
        if result["fields"][field_id]["state"] == "ok" and result["fields"][field_id]["value"] != truth.value
    ]
    assert wrong == []


def test_clearly_marked_fields_are_read(runs):
    clear = [
        (truth, result["fields"][field_id])
        for truths, result in runs for field_id, truth in truths.items() if truth.kind == "clear"
    ]
    read = sum(field["state"] == "ok" and field["value"] == truth.value for truth, field in clear)
    assert read / len(clear) >= 0.95


@pytest.mark.parametrize("kind, state", [("blank", "blank"), ("spill_target", "blank"), ("double", "multiple")])
def test_unmarked_and_double_marked_fields(runs, kind, state):
    states = [
        result["fields"][field_id]["state"]
        for truths, result in runs for field_id, truth in truths.items() if truth.kind == kind
    ]
    assert states and all(st == state for st in states)


def test_crossed_out_answers_are_never_guessed(runs):
    """A struck-through mark next to the final one: either the final answer or no value."""
    for truths, result in runs:
        for field_id, truth in truths.items():
            if truth.kind == "correction":
                field = result["fields"][field_id]
                assert field["state"] != "ok" or field["value"] == truth.value


def test_checkbox_and_text_fields(runs):
    for _, result in runs:
        who, remarks = result["fields"]["who"], result["fields"]["remarks"]
        assert (who["state"], who["value"]) == ("ok", ["a", "c"])
        assert remarks["state"] == "ok" and remarks["value"] is None
        assert remarks["p"]["filled"] > 0.9


def test_result_shape(runs, tmp_path):
    truths, result = runs[0]
    OmrResult.model_validate(result)
    assert [(p["scan_page"], p["form"], p["form_page"]) for p in result["pages"]] == [(1, FORM_A, 1), (2, FORM_A, 2)]
    assert result["forms"] == [{"id": FORM_A, "pages_found": [1, 2], "pages_missing": []}]
    single = result["fields"]["synth_a_01"]
    assert BLANK_KEY in single["p"] and abs(sum(single["p"].values()) - 1) < 1e-3
    assert single["scan_box"] is not None and single["crop"] is None
    ok = {k: f["value"] for k, f in result["fields"].items() if f["state"] == "ok" and k != "remarks"}
    assert result["data"] == {FORM_A: ok}, "ok choice values only; text fields carry no value"

    calibration = {**CALIBRATION, "version": "fit-7"}
    job = convert_omr(_write(tmp_path, _filled(0)[2]), options=OmrOptions(crops=True), calibration=calibration)
    assert job.kind == "omr"
    assert job.markdown == job.raw_text
    assert job.markdown.splitlines()[0] == "| Form | Feld | Wert | p | Zustand |"
    [stage] = job.provenance.stages
    assert (stage.stage, stage.engine, stage.model, stage.accelerator) == ("omr", "omr", "opencv", "cpu")
    assert stage.model_revision == "calibration-fit-7", "the calibration actually used"
    assert _omr(job)["fields"]["synth_a_01"]["crop"]


def test_forced_pen_colour(tmp_path):
    rng = random.Random(7)
    pages, truth = s.fill(form(FORM_A), 77, {1: s.BLACK, 2: s.BLACK})
    content = s.bundle(s.pdf_from_jpegs(_scan([pages[1], pages[2]], rng)), {FORM_A: form(FORM_A).layout()},
                       {FORM_A: form(FORM_A).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions(pen="black")))
    assert {p["quality"]["pen"] for p in result["pages"]} == {"black"}
    clear = [k for k, t in truth.items() if t.kind == "clear"]
    assert sum(result["fields"][k]["value"] == truth[k].value for k in clear) / len(clear) >= 0.95


# ── Page matching ────────────────────────────────────────────────────────────


def test_page_of_another_form_stays_unmatched(tmp_path):
    """Scan: form A page 1 and form B page 2; the zip only knows form A."""
    pages_a, _ = s.fill(form(FORM_A), 5, {1: s.BLUE, 2: s.BLUE})
    pages_b, _ = s.fill(form(FORM_B), 6, {1: s.BLUE, 2: s.BLUE})
    rng = random.Random(3)
    content = s.bundle(s.pdf_from_jpegs(_scan([pages_a[1], pages_b[2]], rng)),
                       {FORM_A: form(FORM_A).layout()}, {FORM_A: form(FORM_A).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions()))
    assert [(p["form"], p["form_page"], p["alignment"]) for p in result["pages"]][1] == (None, None, None)
    assert result["forms"] == [{"id": FORM_A, "pages_found": [1], "pages_missing": [2]}]
    assert "scan_page_unmatched:2" in result["warnings"]
    assert f"form_page_missing:{FORM_A}:2" in result["warnings"]
    page2 = [f for f in result["fields"].values() if f["page"] == 2]
    assert page2 and all(f["state"] == "unaligned" and f["value"] is None and f["scan_box"] is None for f in page2)
    assert any(f["state"] == "ok" for f in result["fields"].values() if f["page"] == 1)


def test_two_forms_in_one_zip_and_png_scans(tmp_path):
    """Scan pages of two forms in mixed order, as scan-NNN.png; ids clash, so fields get prefixed."""
    pages_a, truth_a = s.fill(form(FORM_A), 8, {1: s.BLUE, 2: s.BLACK})
    pages_b, truth_b = s.fill(form(FORM_B), 9, {1: s.BLACK, 2: s.BLUE})
    rng = random.Random(4)
    images = [s.distort(im, *_distortion(rng), seed=i) for i, im in enumerate([pages_b[2], pages_a[1], pages_b[1]])]
    content = s.bundle([s.png(im) for im in images],
                       {FORM_A: form(FORM_A).layout(), FORM_B: form(FORM_B).layout()},
                       {FORM_A: form(FORM_A).pages, FORM_B: form(FORM_B).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions()))
    assert [(p["form"], p["form_page"]) for p in result["pages"]] == [(FORM_B, 2), (FORM_A, 1), (FORM_B, 1)]
    assert result["forms"] == [
        {"id": FORM_A, "pages_found": [1], "pages_missing": [2]},
        {"id": FORM_B, "pages_found": [1, 2], "pages_missing": []},
    ]
    assert result["fields"][f"{FORM_A}:who"]["value"] == ["a", "c"]
    for field_id, truth in truth_b.items():
        field = result["fields"][field_id]
        assert field["state"] != "ok" or field["value"] == truth.value


def test_forms_option_restricts_the_forms(tmp_path):
    pages_a, _ = s.fill(form(FORM_A), 8, {1: s.BLUE, 2: s.BLUE})
    content = s.bundle([s.png(pages_a[1])], {FORM_A: form(FORM_A).layout(), FORM_B: form(FORM_B).layout()},
                       {FORM_A: form(FORM_A).pages, FORM_B: form(FORM_B).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions(forms=[FORM_A])))
    assert [f["id"] for f in result["forms"]] == [FORM_A]
    with pytest.raises(InvalidOmrBundle, match="forms not in zip"):
        convert_omr(_write(tmp_path, content), options=OmrOptions(forms=["other"]))


def test_layout_form_data_stays_flat_with_question_groups(tmp_path):
    """``question`` on an omr-layout/v1 field groups it, but layout ``data`` is flat by field id."""
    layout = form(FORM_A).layout()
    for field in layout["fields"]:
        if field["select"] == "single":
            field["question"] = "items"
    content = s.bundle(_filled(0)[3], {FORM_A: layout}, {FORM_A: form(FORM_A).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions()))
    ok = {k: f["value"] for k, f in result["fields"].items() if f["state"] == "ok" and k != "remarks"}
    assert result["fields"]["synth_a_01"]["question"] == "items"
    assert "items" not in result["data"][FORM_A]
    assert result["data"] == {FORM_A: ok}


# ── SurveyJS forms ───────────────────────────────────────────────────────────


def test_surveyjs_form(tmp_path):
    pages, truth, _, _ = _filled(2)
    rng = random.Random(11)
    scan = s.pdf_from_jpegs(_scan([pages[1], pages[2]], rng))
    content = s.bundle(scan, {FORM_A: form(FORM_A).surveyjs()}, {FORM_A: form(FORM_A).pages})
    result = _omr(convert_omr(_write(tmp_path, content), options=OmrOptions()))
    items = result["data"][FORM_A]["items"]
    for field_id, t in truth.items():
        field = result["fields"][field_id]
        assert field["question"] == "items"
        assert field["state"] != "ok" or field["value"] == t.value
        assert items.get(field_id) == (field["value"] if field["state"] == "ok" else None)
    clear = [k for k, t in truth.items() if t.kind == "clear"]
    assert sum(k in items for k in clear) / len(clear) >= 0.95
    assert result["data"][FORM_A]["who"] == ["a", "c"]
    assert "remarks" not in result["data"][FORM_A]


# ── Zip safety ───────────────────────────────────────────────────────────────


def _zip(entries: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
    return out.getvalue()


def _minimal() -> dict[str, bytes]:
    layout = form(FORM_A).layout()
    return {
        "scan-001.png": s.png(form(FORM_A).pages[1]),
        f"forms/{FORM_A}/form.json": json.dumps(layout).encode(),
        **{f"forms/{FORM_A}/pages/{n}.png": s.png(im) for n, im in form(FORM_A).pages.items()},
    }


@pytest.mark.parametrize("name", ["../evil.txt", "/etc/evil", "forms/../../evil", "C:/evil", "forms\\evil", "./scan.pdf"])
def test_zip_path_traversal_is_rejected(tmp_path, name):
    with pytest.raises(InvalidOmrBundle, match="unsafe path"):
        convert_omr(_write(tmp_path, _zip({**_minimal(), name: b"x"})), options=OmrOptions())


def test_zip_symlink_is_rejected(tmp_path):
    with pytest.raises(InvalidOmrBundle, match="symlink"):
        convert_omr(_write(tmp_path, _zip(_minimal(), symlink="forms/link")), options=OmrOptions())


def test_zip_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle_module, "MAX_FILES", 3)
    with pytest.raises(InvalidOmrBundle, match="more than 3 entries"):
        convert_omr(_write(tmp_path, _zip(_minimal())), options=OmrOptions())
    monkeypatch.setattr(bundle_module, "MAX_FILES", 500)
    monkeypatch.setattr(bundle_module, "MAX_TOTAL_BYTES", 1024 * 1024)
    with pytest.raises(InvalidOmrBundle, match="expands to more than"):
        convert_omr(_write(tmp_path, _zip(_minimal())), options=OmrOptions())


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda e: e.pop("scan-001.png"), "no scan"),
        (lambda e: e.pop(f"forms/{FORM_A}/pages/2.png"), "reference page 2"),
        (lambda e: e.update({f"forms/{FORM_A}/form.json": b"{"}), "not valid JSON"),
        (lambda e: e.update({f"forms/{FORM_A}/form.json": b"{}"}), "neither omr-layout"),
        (lambda e: e.update({"scan.pdf": b"%PDF-broken"}), "both scan.pdf"),
    ],
)
def test_incomplete_bundles(tmp_path, change, message):
    entries = _minimal()
    change(entries)
    with pytest.raises(InvalidOmrBundle, match=message):
        convert_omr(_write(tmp_path, _zip(entries)), options=OmrOptions())


def test_not_a_zip(tmp_path):
    with pytest.raises(InvalidOmrBundle, match="not a readable zip"):
        convert_omr(_write(tmp_path, b"plain text"), options=OmrOptions())


def test_corrupt_deflate_member_is_an_invalid_bundle(tmp_path):
    entries = _minimal()
    name = f"forms/{FORM_A}/form.json"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for member, data in entries.items():
            z.writestr(member, data, compress_type=zipfile.ZIP_DEFLATED if member == name else zipfile.ZIP_STORED)
        info = z.getinfo(name)
    content = bytearray(out.getvalue())
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    # 0xff opens a deflate block of the reserved type 3: zlib.error, not a CRC mismatch.
    content[start:start + info.compress_size] = b"\xff" * info.compress_size
    with pytest.raises(InvalidOmrBundle, match="cannot read"):
        convert_omr(_write(tmp_path, bytes(content)), options=OmrOptions())


def _png_header(width: int, height: int) -> bytes:
    """A PNG signature and IHDR claiming ``width`` x ``height``; no image data follows."""
    ihdr = struct.pack(">II", width, height) + bytes([8, 2, 0, 0, 0])
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\0\0\0\0"


@pytest.mark.parametrize("member", ["scan-001.png", f"forms/{FORM_A}/pages/1.png"])
def test_oversized_png_is_rejected_before_decoding(tmp_path, member):
    side = int(MAX_PIXELS ** 0.5) + 1
    entries = {**_minimal(), member: _png_header(side, side)}
    with pytest.raises(InvalidOmrBundle, match="larger than 120 megapixels"):
        convert_omr(_write(tmp_path, _zip(entries)), options=OmrOptions())


def test_non_png_image_is_rejected(tmp_path):
    entries = {**_minimal(), "scan-001.png": s.jpeg(form(FORM_A).pages[1])}
    with pytest.raises(InvalidOmrBundle, match="scan page 1 is not a PNG"):
        convert_omr(_write(tmp_path, _zip(entries)), options=OmrOptions())


def test_oversized_pdf_page_is_rejected_before_rendering(tmp_path):
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(14400, 14400)  # the largest PDF page: 400 x 400 MP at 200 dpi
    out = io.BytesIO()
    pdf.save(out)
    pdf.close()
    entries = _minimal()
    entries.pop("scan-001.png")
    entries["scan.pdf"] = out.getvalue()
    with pytest.raises(InvalidOmrBundle, match="scan.pdf page 1 at 200 dpi is larger than"):
        convert_omr(_write(tmp_path, _zip(entries)), options=OmrOptions())


def test_calibration_is_versioned():
    assert isinstance(CALIBRATION["version"], str)
