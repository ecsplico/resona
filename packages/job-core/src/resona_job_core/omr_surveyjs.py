"""SurveyJS form with ``omr`` question extensions → neutral :class:`~resona_job_core.omr.OmrLayout`.

Recognition runs on ``omr-layout/v1`` only; a ``form.json`` that is SurveyJS goes through
:func:`surveyjs_to_layout` first. Questions without an ``omr`` property are skipped. Field ids
are the SurveyJS question names, matrix rows become one ``single`` field per row with the row
value as id and the matrix name as ``question``, so the engine can rebuild SurveyJS-shaped data.

Error messages name the question (and matrix row) and the kind of problem, never choice or item
contents: SurveyJS texts are licensed and must not reach errors or logs.

Pure Python, no image dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from pydantic import ValidationError

from .omr import (
    LAYOUT_SCHEMA,
    LayoutField,
    LayoutOption,
    LayoutPage,
    OmrLayout,
    OptionValue,
    SurveyJsOmr,
    SurveyJsOmrBox,
    SurveyJsOmrCells,
    SurveyJsOmrMatrix,
    is_omr_layout,
    option_key,
    validation_problems,
)

_SINGLE_TYPES = frozenset({"radiogroup", "rating", "boolean", "dropdown"})
_MULTI_TYPES = frozenset({"checkbox"})
_CELL_TYPES = _SINGLE_TYPES | _MULTI_TYPES
_TEXT_TYPES = frozenset({"text", "comment"})
_MATRIX_TYPES = frozenset({"matrix"})
_CONTAINER_KEYS = ("elements", "templateElements")


def is_surveyjs(doc: object) -> bool:
    """Whether a parsed ``form.json`` looks like a SurveyJS form (``pages`` or top-level ``elements``)."""
    if not isinstance(doc, dict) or is_omr_layout(doc):
        return False
    return isinstance(doc.get("pages"), list) or isinstance(doc.get("elements"), list)


def read_form(document: object, *, form_id: str) -> tuple[OmrLayout, bool]:
    """The layout of a parsed ``form.json`` of form ``form_id`` and whether it came from SurveyJS.

    Raises :class:`ValueError` naming the offending question or field, never form texts:
    for a document that is neither ``omr-layout/v1`` nor SurveyJS, an invalid layout, an
    inconsistent SurveyJS question, or a layout id that differs from ``form_id``."""
    if is_omr_layout(document):
        try:
            layout, surveyjs = OmrLayout.model_validate(document), False
        except ValidationError as exc:
            raise ValueError(f"invalid layout: {validation_problems(exc, document)}") from None
    elif is_surveyjs(document):
        try:
            layout, surveyjs = surveyjs_to_layout(document, form_id=form_id), True
        except ValidationError as exc:
            raise ValueError(f"invalid layout: {validation_problems(exc)}") from None
    else:
        raise ValueError("form.json is neither omr-layout/v1 nor SurveyJS")
    if layout.id != form_id:
        raise ValueError(f"layout id {layout.id!r} differs from the form id")
    return layout, surveyjs


def surveyjs_to_layout(
    doc: dict,
    *,
    form_id: str,
    page_image: Callable[[int], str] = lambda n: f"pages/{n}.png",
) -> OmrLayout:
    """Convert a SurveyJS form with ``omr`` extensions into ``omr-layout/v1``.

    Raises :class:`ValueError` naming the question (and matrix row) on any inconsistency:
    an ``omr`` shape that does not fit the question type, a cell key that is no choice value,
    a matrix row that is not a row of the question, an unsupported question type.
    """
    if not is_surveyjs(doc):
        raise ValueError("not a SurveyJS form (no pages or elements)")
    fields: list[LayoutField] = []
    seen: dict[str, str] = {}
    for question in _questions(doc):
        for field in _fields(question):
            owner = _label(question)
            if field.id in seen:
                raise ValueError(f"{owner}: field id {field.id!r} already used by {seen[field.id]}")
            seen[field.id] = owner
            fields.append(field)
    if not fields:
        raise ValueError("SurveyJS form has no question with an 'omr' property")
    metadata = doc.get("metadata")
    version = metadata.get("version") if isinstance(metadata, dict) else None
    pages = sorted({field.page for field in fields})
    return OmrLayout(
        schema=LAYOUT_SCHEMA,
        id=form_id,
        version=None if version is None else str(version),
        pages=[LayoutPage(n=n, image=page_image(n)) for n in pages],
        fields=fields,
    )


def _questions(doc: dict) -> Iterator[dict]:
    """Every element of the form, depth first, panels and dynamic-panel templates included."""
    roots: list[Any] = []
    for page in doc.get("pages") or ():
        if isinstance(page, dict):
            roots.extend(page.get("elements") or ())
    roots.extend(doc.get("elements") or ())
    yield from _walk(roots)


def _walk(elements: Any) -> Iterator[dict]:
    for element in elements:
        if not isinstance(element, dict):
            continue
        yield element
        for key in _CONTAINER_KEYS:
            children = element.get(key)
            if isinstance(children, list):
                yield from _walk(children)


def _label(question: dict) -> str:
    return f"question {question.get('name')!r}"


def _fields(question: dict) -> list[LayoutField]:
    raw = question.get("omr")
    if raw is None:
        return []
    label = _label(question)
    name = question.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError(f"{label}: has 'omr' but no name")
    kind = question.get("type")
    try:
        omr = SurveyJsOmr.model_validate(raw).root
    except ValidationError as exc:
        raise ValueError(f"{label}: invalid 'omr': {validation_problems(exc)}") from exc

    if kind in _CELL_TYPES:
        if not isinstance(omr, SurveyJsOmrCells):
            raise ValueError(f"{label}: type {kind!r} needs 'omr' with page and cells")
        options = _options(_choice_values(question, label), omr.cells, label)
        select = "single" if kind in _SINGLE_TYPES else "multi"
        return [LayoutField(id=name, page=omr.page, select=select, options=options)]

    if kind in _MATRIX_TYPES:
        if not isinstance(omr, SurveyJsOmrMatrix):
            raise ValueError(f"{label}: type 'matrix' needs 'omr' with page and rows")
        row_values = {option_key(value): value for value in _values(question.get("rows"), label, "rows")}
        columns = _values(question.get("columns"), label, "columns")
        fields = []
        for row_key, row in omr.rows.items():
            row_label = f"{label} row {row_key!r}"
            if row_key not in row_values:
                raise ValueError(f"{row_label}: not a row value of the matrix")
            fields.append(
                LayoutField(
                    id=row_key,
                    page=row.page or omr.page,
                    select="single",
                    options=_options(columns, row.cells, row_label),
                    question=name,
                )
            )
        return fields

    if kind in _TEXT_TYPES:
        if not isinstance(omr, SurveyJsOmrBox):
            raise ValueError(f"{label}: type {kind!r} needs 'omr' with page and box")
        return [LayoutField(id=name, page=omr.page, select="text", box=omr.box)]

    raise ValueError(f"{label}: type {kind!r} does not support 'omr'")


def _options(values: list[OptionValue], cells: dict, label: str) -> list[LayoutOption]:
    """One option per cell, in choice order; every cell key must be a choice value."""
    by_key = {option_key(value): value for value in values}
    unknown = [key for key in cells if key not in by_key]
    if unknown:
        raise ValueError(f"{label}: {len(unknown)} of {len(cells)} cell keys match no choice value")
    return [LayoutOption(value=value, box=cells[key]) for key, value in by_key.items() if key in cells]


def _choice_values(question: dict, label: str) -> list[OptionValue]:
    kind = question.get("type")
    if kind == "boolean":
        return [question.get("valueTrue", True), question.get("valueFalse", False)]
    if kind == "rating":
        if question.get("rateValues"):
            return _values(question["rateValues"], label, "rateValues")
        low, high, step = question.get("rateMin", 1), question.get("rateMax", 5), question.get("rateStep", 1)
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (low, high, step)) or step <= 0:
            raise ValueError(f"{label}: rateMin/rateMax/rateStep must be integers, step > 0")
        return list(range(low, high + 1, step))
    values = _values(question.get("choices") or [], label, "choices")
    if question.get("showNoneItem") or question.get("hasNone"):
        values.append("none")
    if question.get("showOtherItem") or question.get("hasOther"):
        values.append("other")
    return values


def _values(items: Any, label: str, prop: str) -> list[OptionValue]:
    """Values of a SurveyJS item list (plain values or ``{value, text}``), type kept."""
    if not isinstance(items, list):
        raise ValueError(f"{label}: {prop!r} must be a list")
    values: list[OptionValue] = []
    for index, item in enumerate(items):
        value = item.get("value") if isinstance(item, dict) else item
        if not isinstance(value, (bool, int, float, str)):
            raise ValueError(f"{label}: {prop!r} item {index} has no plain value (got {type(value).__name__})")
        values.append(value)
    return values
