"""Form OMR contracts: the form package a client uploads and the ``omr-result/v1`` result.

An ``omr`` job's single input is a zip::

    scan.pdf                      # or scan-001.png, scan-002.png, ...
    forms/<form-id>/form.json     # SurveyJS with ``omr`` extensions, or omr-layout/v1
    forms/<form-id>/pages/<n>.png # reference pages (blank or ink-cleaned form)

Form descriptions travel in the zip, never in job options: the options are stored in the
non-content execution snapshot, and form texts are licensed material.

Every :data:`Box` is ``[x, y, w, h]`` in fractions (0..1) of the reference page image,
origin top-left, so reference and scan resolution do not matter. Results add
``scan_box`` in scan pixels. Option values are keyed by :func:`option_key` (the
SurveyJS choice value as a string) wherever they are dictionary keys.

Pure pydantic, no image dependencies: the engine (recognition), the hub (validation)
and clients (via the JSON Schemas from :func:`omr_json_schemas`, committed under
``contract/omr/``) share it.
"""

from __future__ import annotations

import json
from typing import Annotated, Literal, Union

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, RootModel, ValidationError, model_validator

LAYOUT_SCHEMA = "omr-layout/v1"
RESULT_SCHEMA = "omr-result/v1"

FORM_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"
"""Form id: lowercase slug (``disyps3-fbb-ssv``), also the folder name under ``forms/``."""

# Bundle limits: the engine refuses a zip beyond them, clients check them before uploading.
MAX_FILES = 500
"""Upper bound on the number of zip members (directories included)."""
MAX_TOTAL_BYTES = 200 * 1024 * 1024
"""Upper bound on the summed uncompressed size of all zip members."""
MAX_PIXELS = 120_000_000
"""Upper bound on the pixels of one decoded image or rendered PDF page (A3 at 600 dpi is ~70 MP)."""

BLANK_KEY = "_blank"
"""Key in :attr:`FieldResult.p` for "no option marked" (single-choice fields)."""

FILLED_KEY = "filled"
"""Key in :attr:`FieldResult.p` / :attr:`FieldResult.ink` of a ``text`` field: something is written in the box."""

# 1e-6 slack: boxes measured on an image and divided by its size may round just past 1.
_EDGE = 1.0 + 1e-6

FormId = Annotated[str, Field(pattern=FORM_ID_PATTERN)]
Fraction = Annotated[float, Field(ge=0.0, le=1.0)]
PageNumber = Annotated[int, Field(ge=1)]
OptionValue = Union[bool, int, float, str]
"""A choice value as in SurveyJS ``choices``/``columns`` (``0``, ``"m"``, ``true``)."""

Select = Literal["single", "multi", "text"]
FieldState = Literal["ok", "weak", "multiple", "blank", "unaligned"]
ResolvedPen = Literal["blue", "black", "any"]


def _check_box(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x, y, w, h = box
    if w <= 0 or h <= 0:
        raise ValueError("box width and height must be > 0")
    if x + w > _EDGE or y + h > _EDGE:
        raise ValueError("box must lie within the page (x + w <= 1, y + h <= 1)")
    return box


Box = Annotated[tuple[Fraction, Fraction, Fraction, Fraction], AfterValidator(_check_box)]
"""``[x, y, w, h]`` as fractions of the reference page image, origin top-left."""

_Pixels = Annotated[float, Field(ge=0.0)]
ScanBox = tuple[_Pixels, _Pixels, _Pixels, _Pixels]
"""``[x, y, w, h]`` in pixels of the rendered scan page, origin top-left."""


def option_key(value: OptionValue) -> str:
    """Dictionary key of an option value: strings as they are, others as JSON (``0`` → ``"0"``, ``True`` → ``"true"``)."""
    return value if isinstance(value, str) else json.dumps(value)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ── Layout (omr-layout/v1) ────────────────────────────────────────────────────


class LayoutPage(_Strict):
    n: PageNumber
    image: str = Field(
        pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$",
        description="Reference page image, relative to the form folder (pages/1.png); no segment starts with '.'.",
    )


class LayoutOption(_Strict):
    value: OptionValue
    box: Box


class LayoutField(_Strict):
    """One answer on paper. ``single``/``multi`` carry ``options`` with a box each, ``text`` one ``box``.

    ``question`` names the group a field belongs to (the SurveyJS matrix of a row field)."""

    id: str = Field(min_length=1)
    page: PageNumber
    select: Select
    options: list[LayoutOption] | None = Field(default=None, min_length=1)
    box: Box | None = None
    question: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _shape_matches_select(self) -> LayoutField:
        if self.select == "text":
            if self.box is None or self.options is not None:
                raise ValueError(f"text field {self.id!r} needs box and no options")
            return self
        if self.options is None or self.box is not None:
            raise ValueError(f"{self.select} field {self.id!r} needs options and no box")
        keys = [option_key(option.value) for option in self.options]
        if len(set(keys)) != len(keys) or BLANK_KEY in keys:
            raise ValueError(f"field {self.id!r} has duplicate option values or uses {BLANK_KEY!r}")
        return self


class OmrLayout(_Strict):
    """Neutral form layout; recognition runs on this (SurveyJS forms are converted to it)."""

    schema_: Literal["omr-layout/v1"] = Field(alias="schema")
    id: FormId
    version: str | None = None
    pages: list[LayoutPage] = Field(min_length=1)
    fields: list[LayoutField] = Field(min_length=1)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True)

    @model_validator(mode="after")
    def _consistent(self) -> OmrLayout:
        numbers = [page.n for page in self.pages]
        if len(set(numbers)) != len(numbers):
            raise ValueError("layout page numbers must be unique")
        ids = [field.id for field in self.fields]
        if len(set(ids)) != len(ids):
            raise ValueError("layout field ids must be unique")
        unknown = sorted({field.page for field in self.fields} - set(numbers))
        if unknown:
            raise ValueError(f"fields reference pages not in pages: {unknown}")
        return self


# ── SurveyJS extension (a question's "omr" property) ──────────────────────────


class SurveyJsOmrCells(_Strict):
    """``radiogroup``, ``rating``, ``boolean``, ``checkbox``: one box per choice value (as string)."""

    page: PageNumber
    cells: dict[str, Box] = Field(min_length=1)


class SurveyJsOmrRow(_Strict):
    """One matrix row; ``page`` overrides the question's page (matrices spanning two pages)."""

    page: PageNumber | None = None
    cells: dict[str, Box] = Field(min_length=1)


class SurveyJsOmrMatrix(_Strict):
    """``matrix`` (one choice per row): boxes per row value, then per column value."""

    page: PageNumber
    rows: dict[str, SurveyJsOmrRow] = Field(min_length=1)


class SurveyJsOmrBox(_Strict):
    """``text``/``comment``: the writing area; recognition reports only whether it is filled."""

    page: PageNumber
    box: Box


class SurveyJsOmr(RootModel[SurveyJsOmrCells | SurveyJsOmrMatrix | SurveyJsOmrBox]):
    """The ``omr`` property of one SurveyJS question; the shape follows the question type."""


SurveyJsOmrQuestion = SurveyJsOmrCells | SurveyJsOmrMatrix | SurveyJsOmrBox
"""The parsed ``omr`` property of a question (``SurveyJsOmr.model_validate(raw).root``)."""


def is_omr_layout(document: object) -> bool:
    """Whether a parsed ``form.json`` is ``omr-layout/v1`` (else it is read as SurveyJS)."""
    return isinstance(document, dict) and document.get("schema") == LAYOUT_SCHEMA


def validation_problems(exc: ValidationError, document: object = None, *, limit: int = 5) -> str:
    """``where: what`` per validation error, never the input values (form texts are licensed
    and must not reach errors or logs). A ``fields[i]`` location in a layout ``document`` is
    named by that field's id."""
    fields = document.get("fields") if isinstance(document, dict) else None
    errors = exc.errors(include_input=False, include_url=False, include_context=False)
    shown = [f"{_where(error['loc'], fields)}: {error['msg']}" for error in errors[:limit]]
    if len(errors) > limit:
        shown.append(f"{len(errors) - limit} more")
    return "; ".join(shown)


def _where(loc: tuple[int | str, ...], fields: object) -> str:
    head, rest = "", loc
    if len(loc) >= 2 and loc[0] == "fields" and isinstance(loc[1], int) and isinstance(fields, list) \
            and loc[1] < len(fields):
        item = fields[loc[1]]
        field_id = item.get("id") if isinstance(item, dict) else None
        head = f"field {field_id!r}" if isinstance(field_id, str) and field_id else f"fields[{loc[1]}]"
        rest = loc[2:]
    path = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in rest).lstrip(".")
    return " ".join(part for part in (head, path) if part) or "form"


# ── Result (omr-result/v1, JobResult.structured["omr"]) ───────────────────────


class PageMatch(_Strict):
    """Feature match of the scan page against its reference page."""

    inliers: int = Field(ge=0)
    ratio: float = Field(ge=0.0, description="Inliers of the best page over those of the runner-up.")


class PageAlignment(_Strict):
    """Affine map from reference-page pixels to scan pixels (OpenCV 2x3 layout)."""

    matrix: tuple[tuple[float, float, float], tuple[float, float, float]]
    residual_px: float = Field(ge=0.0)


class PageQuality(_Strict):
    pen: ResolvedPen = Field(description="Ink colour mask used on this page (``auto`` resolved).")
    ink_threshold: Fraction


class ResultPage(_Strict):
    """One scan page; ``form``/``form_page``/``alignment`` are null when no reference page matched."""

    scan_page: PageNumber
    form: FormId | None = None
    form_page: PageNumber | None = None
    match: PageMatch
    alignment: PageAlignment | None = None
    quality: PageQuality

    @model_validator(mode="after")
    def _form_and_page_together(self) -> ResultPage:
        if (self.form is None) != (self.form_page is None):
            raise ValueError("form and form_page are set together")
        if self.form is None and self.alignment is not None:
            raise ValueError("an unmatched page has no alignment")
        return self


class FormCoverage(_Strict):
    id: FormId
    pages_found: list[PageNumber] = []
    pages_missing: list[PageNumber] = []


class FieldResult(_Strict):
    """One recognized field.

    ``p``: probability per option key (:func:`option_key`); single choice adds
    :data:`BLANK_KEY` and sums to 1, ``multi`` holds independent p(marked) per option,
    ``text`` holds :data:`FILLED_KEY`. ``ink``: measured ink share per key. ``value``:
    the option value (single), the list of marked values (multi), null when not ``ok``
    or for ``text``. ``box``: the field's area on the reference page (union of its option
    boxes); ``scan_box`` the same in scan pixels, null when ``unaligned``. ``crop``:
    base64 PNG of the scan area, only with ``OmrOptions.crops``.
    """

    form: FormId
    question: str | None = None
    page: PageNumber
    value: OptionValue | list[OptionValue] | None = None
    p: dict[str, Fraction] = {}
    state: FieldState
    ink: dict[str, Annotated[float, Field(ge=0.0)]] = {}
    box: Box
    scan_box: ScanBox | None = None
    crop: str | None = None


class OmrResult(_Strict):
    """``omr-result/v1``: per-page matching, per-form coverage, per-field values and SurveyJS ``data``.

    ``data``: per form id, only ``ok`` values, shaped as SurveyJS ``data`` (matrix rows
    nested under the matrix name; layout forms flat by field id).
    """

    schema_: Literal["omr-result/v1"] = Field(default=RESULT_SCHEMA, alias="schema")
    pages: list[ResultPage] = []
    forms: list[FormCoverage] = []
    fields: dict[str, FieldResult] = {}
    data: dict[str, dict[str, object]] = {}
    warnings: list[str] = []

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True)

    @model_validator(mode="after")
    def _forms_known(self) -> OmrResult:
        known = {form.id for form in self.forms}
        named = {page.form for page in self.pages if page.form} | {f.form for f in self.fields.values()} | set(self.data)
        unknown = sorted(named - known)
        if unknown:
            raise ValueError(f"forms referenced but not listed in forms: {unknown}")
        return self


# ── JSON Schemas (contract/omr/) ──────────────────────────────────────────────

_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_FILES: dict[str, type[BaseModel]] = {
    "omr-layout.v1.schema.json": OmrLayout,
    "surveyjs-omr.v1.schema.json": SurveyJsOmr,
    "omr-result.v1.schema.json": OmrResult,
}
"""File name under ``contract/omr/`` → model whose JSON Schema it holds."""


def omr_json_schemas() -> dict[str, dict]:
    """The published JSON Schemas (validation mode, aliases), keyed by file name."""
    schemas = {}
    for name, model in SCHEMA_FILES.items():
        schema = model.model_json_schema(by_alias=True, mode="validation")
        schemas[name] = {"$schema": _SCHEMA_DIALECT, "$id": name, **schema}
    return schemas


__all__ = [
    "BLANK_KEY",
    "FILLED_KEY",
    "FORM_ID_PATTERN",
    "LAYOUT_SCHEMA",
    "RESULT_SCHEMA",
    "SCHEMA_FILES",
    "Box",
    "FieldResult",
    "FieldState",
    "FormCoverage",
    "FormId",
    "LayoutField",
    "LayoutOption",
    "LayoutPage",
    "OmrLayout",
    "OmrResult",
    "OptionValue",
    "PageAlignment",
    "PageMatch",
    "PageQuality",
    "ResolvedPen",
    "ResultPage",
    "ScanBox",
    "Select",
    "SurveyJsOmr",
    "SurveyJsOmrBox",
    "SurveyJsOmrCells",
    "SurveyJsOmrMatrix",
    "SurveyJsOmrQuestion",
    "SurveyJsOmrRow",
    "is_omr_layout",
    "omr_json_schemas",
    "option_key",
]
