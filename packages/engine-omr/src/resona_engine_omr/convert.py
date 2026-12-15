"""``convert_omr``: the input zip of an ``omr`` job to a :class:`JobResult` with ``structured["omr"]``.

Two passes over the scan pages so only one raster is held at a time: the first matches every
scan page against every reference page, then pages are assigned (a page whose best match is
not clear by itself is accepted when its form is the form the clearly matched pages belong
to and it beats that form's other pages), the second pass measures ink on assigned pages.
Nothing here logs: form texts, scan content and marks never leave the result.
"""

from __future__ import annotations

import base64
import json
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from resona_job_core.omr import (
    BLANK_KEY,
    FILLED_KEY,
    FieldResult,
    FormCoverage,
    LayoutField,
    OmrResult,
    PageAlignment,
    PageMatch,
    PageQuality,
    ResultPage,
    option_key,
)
from resona_job_core.options import OmrOptions
from resona_job_core.results import JobResult, Provenance, StageProvenance

from . import ink, register, score
from .bundle import Form, InvalidOmrBundle, read_bundle
from .calibration import CALIBRATION, Calibration
from .render import page_count, scan_pages


@dataclass(frozen=True)
class _Candidate:
    form: Form
    page: int
    alignment: register.Alignment


@dataclass(frozen=True)
class _Reference:
    form: Form
    page: int
    features: register.PageFeatures
    area: tuple[float, float, float, float]


def convert_omr(path: Path, *, options: OmrOptions, calibration: Calibration = CALIBRATION) -> JobResult:
    """Recognize the marks of the forms in the zip at ``path``.

    ``calibration`` replaces every engine tunable at once (the eval's ``--fit`` output).
    Raises :class:`InvalidOmrBundle` for an unsafe or incomplete zip, an invalid form, or a page
    range outside the scan."""
    started = time.perf_counter()
    bundle = read_bundle(path, form_ids=options.forms)
    total = page_count(bundle)
    first = options.page_start or 1
    last = min(options.page_end or total, total)
    if total == 0 or first > total:
        raise InvalidOmrBundle(f"page_start {first} is beyond the scan's {total} pages")

    references = [
        _Reference(form, n, register.features(image, calibration), _field_area(form, n))
        for form in bundle.forms for n, image in sorted(form.pages.items())
    ]
    candidates: dict[int, list[_Candidate]] = {}
    for number, image in scan_pages(bundle, dpi=options.dpi, first=first, last=last):
        scan = register.features(image, calibration)
        found = [
            _Candidate(ref.form, ref.page, alignment)
            for ref in references if (alignment := register.align(ref.features, ref.area, scan, calibration))
        ]
        candidates[number] = sorted(found, key=lambda c: -c.alignment.inliers)
    assigned = _assign(candidates, calibration)

    warnings: list[str] = []
    measuring: dict[tuple[str, int], int] = {}
    for number in sorted(assigned):
        chosen, _ = assigned[number]
        if chosen is None:
            warnings.append(f"scan_page_unmatched:{number}")
            continue
        key = (chosen.form.layout.id, chosen.page)
        previous = measuring.get(key)
        if previous is None:
            measuring[key] = number
            continue
        warnings.append(f"form_page_duplicate:{key[0]}:{key[1]}")
        if assigned[previous][0].alignment.inliers < chosen.alignment.inliers:
            measuring[key] = number
    measured_pages = set(measuring.values())

    pages: list[ResultPage] = []
    results: dict[tuple[str, str], FieldResult] = {}
    for number, image in scan_pages(bundle, dpi=options.dpi, first=first, last=last):
        chosen, match = assigned[number]
        if chosen is None:
            unmatched_pen = "any" if options.pen == "auto" else options.pen
            pages.append(ResultPage(scan_page=number, match=match,
                                    quality=PageQuality(pen=unmatched_pen, ink_threshold=0.0)))
            continue
        quality, fields = _read_page(image, chosen, options, calibration) if number in measured_pages else (None, {})
        if quality is None:
            quality = PageQuality(pen="any" if options.pen == "auto" else options.pen, ink_threshold=0.0)
        a = chosen.alignment
        pages.append(ResultPage(
            scan_page=number, form=chosen.form.layout.id, form_page=chosen.page, match=match,
            alignment=PageAlignment(matrix=tuple(tuple(float(v) for v in row) for row in a.matrix),
                                    residual_px=a.residual_px),
            quality=quality,
        ))
        results.update(((chosen.form.layout.id, field_id), result) for field_id, result in fields.items())

    coverage: list[FormCoverage] = []
    for form in bundle.forms:
        found = sorted(n for (form_id, n) in measuring if form_id == form.layout.id)
        missing = sorted(set(form.pages) - set(found))
        warnings.extend(f"form_page_missing:{form.layout.id}:{n}" for n in missing)
        coverage.append(FormCoverage(id=form.layout.id, pages_found=found, pages_missing=missing))
        for field in form.layout.fields:
            results.setdefault((form.layout.id, field.id), FieldResult(
                form=form.layout.id, question=field.question, page=field.page,
                state="unaligned", box=_union(field)))

    ordered = [(form, field) for form in bundle.forms for field in form.layout.fields]
    ids = Counter(field.id for _, field in ordered)
    fields_out = {
        (field.id if ids[field.id] == 1 else f"{form.layout.id}:{field.id}"): results[(form.layout.id, field.id)]
        for form, field in ordered
    }
    result = OmrResult(
        pages=pages, forms=coverage, fields=fields_out,
        data=_data(bundle.forms, results), warnings=warnings,
    )
    table = _markdown(fields_out)
    seconds = time.perf_counter() - started
    return JobResult(
        kind="omr", raw_text=table, markdown=table, warnings=warnings,
        structured={"omr": result.model_dump(mode="json", by_alias=True)},
        provenance=Provenance(stages=[StageProvenance(
            stage="omr", engine="omr", model="opencv", model_revision=f"calibration-{calibration['version']}",
            accelerator="cpu", seconds=round(seconds, 3),
        )]),
    )


def _assign(
    candidates: dict[int, list[_Candidate]], calibration: Calibration,
) -> dict[int, tuple[_Candidate | None, PageMatch]]:
    """Per scan page the matched reference page (or ``None``) and the match it rests on."""
    out: dict[int, tuple[_Candidate | None, PageMatch]] = {}
    min_ratio = float(calibration["min_ratio"])
    unclear: list[int] = []
    for number, found in candidates.items():
        best = found[0].alignment.inliers if found else 0
        second = found[1].alignment.inliers if len(found) > 1 else 0
        match = PageMatch(inliers=best, ratio=round(best / max(second, 1), 3))
        if register.plausible(found[0].alignment if found else None, calibration) and best >= min_ratio * second:
            out[number] = (found[0], match)
        else:
            out[number] = (None, match)
            if register.plausible(found[0].alignment if found else None, calibration):
                unclear.append(number)
    clear_forms = {chosen.form.layout.id for chosen, _ in out.values() if chosen is not None}
    for number in unclear:
        best, *rest = candidates[number]
        if best.form.layout.id not in clear_forms:
            continue
        second = max((c.alignment.inliers for c in rest if c.form is best.form), default=0)
        if best.alignment.inliers >= min_ratio * second:
            ratio = round(best.alignment.inliers / max(second, 1), 3)
            out[number] = (best, PageMatch(inliers=best.alignment.inliers, ratio=ratio))
    return out


def _read_page(
    image: np.ndarray, chosen: _Candidate, options: OmrOptions, cal: Calibration,
) -> tuple[PageQuality, dict[str, FieldResult]]:
    form, alignment = chosen.form, chosen.alignment
    shrink = float(cal["shrink"])
    page = ink.canvas(image, form.pages[chosen.page], alignment.matrix, alignment.residual_px, cal)
    height, width = page.image.shape[:2]
    masks = ink.pen_masks(page.image, page.print_mask, cal)
    fields = [f for f in form.layout.fields if f.page == chosen.page]
    choice = [f for f in fields if f.select != "text"]
    cells = [_pixels(o.box, width, height) for f in choice for o in f.options]
    pen = options.pen
    if pen == "auto":
        pen = ink.resolve_pen(masks, cells, shrink, min_px=30 * page.px * page.px, calibration=cal)
    mask = masks[pen]
    fractions = ink.cell_ink(mask, cells, shrink=shrink, reach=float(cal["reach"]), px=page.px, join=page.join(pen))
    per_field: list[np.ndarray] = []
    start = 0
    for f in choice:
        per_field.append(fractions[start:start + len(f.options)])
        start += len(f.options)
    baseline = score.blank_baseline(per_field, [f.select == "single" for f in choice], cal)
    excess = [np.maximum(0.0, values - baseline) for values in per_field]
    threshold = score.page_threshold(excess, cal)

    out: dict[str, FieldResult] = {}
    for f, values, extra in zip(choice, per_field, excess):
        keys = [option_key(o.value) for o in f.options]
        by_key = {option_key(o.value): o.value for o in f.options}
        if f.select == "single":
            p = score.single_choice(keys, extra, threshold, cal)
            state, chosen_key = score.single_state(p, weak_below=options.weak_below, multiple_above=options.multiple_above)
            value = by_key[chosen_key] if chosen_key is not None else None
        else:
            p = score.multi_choice(keys, extra, threshold, cal)
            state, marked = score.multi_state(p, weak_below=options.weak_below)
            value = [by_key[k] for k in marked] if state == "ok" else None
        out[f.id] = _field_result(form, f, image, page, value, p, state,
                                  dict(zip(keys, (float(v) for v in values))), options.crops)
    mm = ink.PX_PER_MM_200DPI * page.px
    margin, line = round(float(cal["text_margin_mm"]) * mm), round(float(cal["text_line_mm"]) * mm)
    for f in fields:
        if f.select != "text":
            continue
        share = ink.area_ink(mask, _pixels(f.box, width, height), margin, line)
        p = score.text_filled(share, baseline, cal)
        state = score.text_state(p, weak_below=options.weak_below)
        out[f.id] = _field_result(form, f, image, page, None, p, state, {FILLED_KEY: share}, options.crops)
    return PageQuality(pen=pen, ink_threshold=round(threshold, 4)), out


def _field_result(form: Form, field: LayoutField, image: np.ndarray, page: ink.Canvas, value: object,
                  p: dict[str, float], state: str, measured: dict[str, float], crops: bool) -> FieldResult:
    box = _union(field)
    height, width = page.image.shape[:2]
    x, y, w, h = box[0] * width, box[1] * height, box[2] * width, box[3] * height
    corners = cv2.transform(np.float32([[[x, y], [x + w, y], [x, y + h], [x + w, y + h]]]), page.to_scan)[0]
    scan_h, scan_w = image.shape[:2]
    x0, y0 = np.clip(corners.min(0), 0, [scan_w, scan_h])
    x1, y1 = np.clip(corners.max(0), 0, [scan_w, scan_h])
    scan_box = (round(float(x0), 1), round(float(y0), 1), round(float(x1 - x0), 1), round(float(y1 - y0), 1))
    crop = _crop(image, scan_box) if crops else None
    return FieldResult(
        form=form.layout.id, question=field.question, page=field.page, value=value,
        p={k: round(v, 4) for k, v in p.items()}, state=state,
        ink={k: round(v, 4) for k, v in measured.items()}, box=box, scan_box=scan_box, crop=crop,
    )


def _crop(image: np.ndarray, scan_box: tuple[float, float, float, float], margin: int = 6) -> str | None:
    x, y, w, h = scan_box
    height, width = image.shape[:2]
    x0, y0 = max(0, int(x) - margin), max(0, int(y) - margin)
    x1, y1 = min(width, int(x + w) + margin), min(height, int(y + h) + margin)
    if x1 <= x0 or y1 <= y0:
        return None
    ok, png = cv2.imencode(".png", image[y0:y1, x0:x1])
    return base64.b64encode(png.tobytes()).decode() if ok else None


def _pixels(box: tuple[float, float, float, float], width: int, height: int) -> tuple[int, int, int, int]:
    x, y, w, h = box
    return round(x * width), round(y * height), max(1, round(w * width)), max(1, round(h * height))


def _union(field: LayoutField) -> tuple[float, float, float, float]:
    boxes = [field.box] if field.box is not None else [o.box for o in field.options]
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = min(1.0, max(b[0] + b[2] for b in boxes))
    y1 = min(1.0, max(b[1] + b[3] for b in boxes))
    return (x0, y0, x1 - x0, y1 - y0)


def _field_area(form: Form, page: int) -> tuple[float, float, float, float]:
    """Where matching inliers count: the full-width band from the page's first to its last field,
    widened by 2 % of the page (item texts beside the answer cells, not a header two forms share)."""
    boxes = [_union(f) for f in form.layout.fields if f.page == page]
    if not boxes:
        return (0.0, 0.0, 1.0, 1.0)
    top = max(0.0, min(b[1] for b in boxes) - 0.02)
    bottom = min(1.0, max(b[1] + b[3] for b in boxes) + 0.02)
    return (0.0, top, 1.0, bottom)


def _data(forms: list[Form], results: dict[tuple[str, str], FieldResult]) -> dict[str, dict[str, object]]:
    """``data`` per form: ``ok`` choice values only. SurveyJS forms are shaped as SurveyJS ``data``
    (matrix rows nested under their question); layout forms stay flat by field id."""
    data: dict[str, dict[str, object]] = {}
    for form in forms:
        values: dict[str, object] = {}
        for field in form.layout.fields:
            result = results[(form.layout.id, field.id)]
            if result.state != "ok" or field.select == "text":
                continue
            if form.surveyjs and field.question is not None:
                values.setdefault(field.question, {})[field.id] = result.value
            else:
                values[field.id] = result.value
        data[form.layout.id] = values
    return data


def _markdown(fields: dict[str, FieldResult]) -> str:
    lines = ["| Form | Feld | Wert | p | Zustand |", "|---|---|---|---|---|"]
    for key, field in fields.items():
        lines.append(f"| {_cell(field.form)} | {_cell(key)} | {_cell(_shown(field.value))} | {_confidence(field)} | {field.state} |")
    return "\n".join(lines) + "\n"


def _shown(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(_shown(v) for v in value)
    return value if isinstance(value, str) else json.dumps(value)


def _confidence(field: FieldResult) -> str:
    """The probability of the reported decision: the top ``p`` (single, text) or the least certain option (multi)."""
    if not field.p:
        return "–"
    if BLANK_KEY in field.p or FILLED_KEY in field.p:
        return f"{max(field.p.values()):.2f}"
    return f"{min(max(v, 1 - v) for v in field.p.values()):.2f}"


def _cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")
