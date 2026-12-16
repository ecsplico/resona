"""Typed job options: the wire contract shared by clients, the MCP server and engines.

Only these validated fields reach an engine; there is no pass-through of engine
keyword arguments, so job payloads cannot select arbitrary models or paths.
Document fields left unset are resolved by the execution profile/engine.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .omr import FORM_ID_PATTERN

# Document languages. Each OCR engine translates them to its own identifiers and rejects
# languages it cannot serve offline (e.g. Korean on the bundled RapidOCR recognizer).
Language = Literal["de", "en", "fr", "it", "es", "ko"]
# auto: OCR only bitmap regions, digital text is kept. force: full-page OCR. off: no OCR.
OcrMode = Literal["auto", "force", "off"]
OcrEngine = Literal["ocrmac", "rapidocr", "tesseract"]
DocumentPipeline = Literal["standard"]

# The OCR engine a document job runs with when neither its options nor its candidate pin one.
DEFAULT_OCR_ENGINE: OcrEngine = "ocrmac"
# Only RapidOCR exposes a recognition-confidence threshold (Docling ``RapidOcrOptions.text_score``).
_CONFIDENCE_OCR_ENGINES = frozenset({"rapidocr"})
# Languages the pinned rapidocr wheel (3.10.1) serves offline: all share its bundled multilingual
# PP-OCRv6 recognizer. Korean needs a PP-OCRv5 recognizer downloaded on first use, which a job never does.
_RAPIDOCR_LANGUAGES = frozenset({"de", "en", "fr", "it", "es"})

MAX_INSTRUCTIONS_CHARS = 8000
"""Upper bound (characters) for a job's user ``instructions`` to its postprocess profile's LLM steps."""

MAX_CONTEXT_CHARS = 4000
"""Upper bound (characters) for each part of a job's ``context`` (``before``, ``selection``, ``after``)."""

CONTEXT_KEYS = ("before", "selection", "after")
"""The parts of a job's ``context``: the text around the spot its result is inserted at."""


class JobContext(BaseModel):
    """Text around the spot a job's result is inserted at, for its postprocess LLM steps.

    ``before``/``after`` surround the insertion point, ``selection`` is the text the result
    replaces. Each part is at most :data:`MAX_CONTEXT_CHARS`; at least one must carry text.
    The parts are kept verbatim (whitespace matters for continuity); empty ones count as absent.
    """

    model_config = ConfigDict(extra="forbid")

    before: str | None = Field(default=None, max_length=MAX_CONTEXT_CHARS)
    selection: str | None = Field(default=None, max_length=MAX_CONTEXT_CHARS)
    after: str | None = Field(default=None, max_length=MAX_CONTEXT_CHARS)

    @model_validator(mode="after")
    def _not_empty(self) -> "JobContext":
        if not self.parts():
            raise ValueError("context needs text in before, selection or after")
        return self

    def parts(self) -> dict[str, str]:
        """The parts with text, in :data:`CONTEXT_KEYS` order."""
        return {key: value for key in CONTEXT_KEYS if (value := getattr(self, key)) and value.strip()}


# Word documents (Office Open XML). Docling reads their XML directly: no pages are rendered and
# nothing is OCRed, so the options below have nothing to act on.
DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PAGE_AND_OCR_OPTIONS = (
    "ocr", "ocr_engine", "page_start", "page_end", "image_scale", "ocr_min_confidence", "remove_repeated_headers",
)
# Values of those options that request nothing a DOCX would need: they stay allowed.
_DOCX_NO_OP = {"ocr": "off", "remove_repeated_headers": False}


class AudioOptions(BaseModel):
    """Typed audio job options; the hub forwards nothing else to the engine."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    translate: bool = False
    word_timestamps: bool = False
    vad_filter: bool = True
    # Split the transcript into speaker turns ("who spoke when"). Only workers that
    # prepared the diarizer claim such jobs; segments then carry ``speaker``.
    diarize: bool = False


class TextOptions(BaseModel):
    """Text (postprocess-only) jobs take no options: the postprocess profile is the whole job."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class DocumentOptions(BaseModel):
    """Typed document job options. Unset fields are resolved by the execution profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    languages: list[Language] | None = Field(default=None, min_length=1)
    ocr: OcrMode | None = None
    ocr_engine: OcrEngine | None = None
    # Inclusive, 1-based page range. Either bound may be omitted.
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)
    pipeline: DocumentPipeline | None = None
    image_scale: float | None = Field(
        default=None, ge=1.0, le=4.0,
        description="Multiplier on the OCR raster resolution (1.0 = 216 dpi, 4.0 = 864 dpi). Requires OCR.",
    )
    ocr_min_confidence: float | None = Field(
        default=None, ge=0.0, le=1.0,
        description="Drop OCR text below this recognizer confidence. Only engines with a threshold (rapidocr).",
    )
    remove_repeated_headers: bool | None = Field(
        default=None,
        description=(
            "Drop text blocks repeated in the top or bottom band of most pages (letterheads, patient header "
            "lines, fax headers, footers); the first occurrence stays."
        ),
    )

    @model_validator(mode="after")
    def _check_page_range(self) -> DocumentOptions:
        if self.page_start is not None and self.page_end is not None and self.page_start > self.page_end:
            raise ValueError("page_start must be <= page_end")
        return self

    @model_validator(mode="after")
    def _check_ocr_only_fields(self) -> DocumentOptions:
        # Both fields only act on OCR input/output; with OCR off they would be silently ignored.
        # image_scale 1.0 is the neutral raster, so it is not a conflict.
        if self.ocr == "off":
            if self.ocr_min_confidence is not None:
                raise ValueError("ocr_min_confidence requires OCR; ocr is 'off'")
            if self.image_scale not in (None, 1.0):
                raise ValueError("image_scale changes only the OCR raster; ocr is 'off'")
        return self


# Ink colour mask. auto: estimated per page (a filled-in form keeps one pen). blue/black: only
# ink of that colour counts. any: every dark pixel the reference page lacks counts.
OmrPen = Literal["auto", "blue", "black", "any"]


class OmrOptions(BaseModel):
    """Typed form-OMR job options. Non-content only: form descriptions travel in the upload zip
    (``resona_job_core.omr``), never here, because options are stored in the job snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    forms: list[Annotated[str, Field(pattern=FORM_ID_PATTERN)]] | None = Field(
        default=None, min_length=1, description="Consider only these form ids from the package (default: all).",
    )
    pen: OmrPen = "auto"
    dpi: int = Field(default=200, ge=100, le=400, description="Render resolution of PDF scan pages.")
    # Inclusive, 1-based range of scan pages. Either bound may be omitted.
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)
    crops: bool = Field(default=False, description="Attach each field's scan area as a PNG (review view).")
    weak_below: float = Field(
        default=0.8, ge=0.0, le=1.0, description="A field whose best p is below this is 'weak'.",
    )
    multiple_above: float = Field(
        default=0.3, ge=0.0, le=1.0, description="A single-choice field with two options above this is 'multiple'.",
    )

    @model_validator(mode="after")
    def _check_page_range(self) -> OmrOptions:
        if self.page_start is not None and self.page_end is not None and self.page_start > self.page_end:
            raise ValueError("page_start must be <= page_end")
        return self


def document_options_conflict(
    options: DocumentOptions, ocr_engine: str, *, media_type: str | None = None,
) -> str | None:
    """Why ``options`` cannot run with ``ocr_engine`` on any host, or ``None`` if they can.

    Pure and dependency-free, so the hub filters candidates at admission with the same rule
    the Docling adapter enforces. Host-specific limits (platform, installed tesseract packs)
    are not covered: another worker may still serve those.

    With ``media_type`` :data:`DOCX_MEDIA_TYPE` the OCR engine plays no part: every explicitly
    set page or OCR option is a conflict (``ocr="off"`` and ``remove_repeated_headers=False``
    excepted, they describe what happens), so DOCX jobs fail at admission instead of silently
    ignoring them. Only fields in ``model_fields_set`` count, so the engine's resolved defaults
    are not mistaken for requests.
    """
    if media_type == DOCX_MEDIA_TYPE:
        refused = [
            name for name in _PAGE_AND_OCR_OPTIONS
            if name in options.model_fields_set
            and getattr(options, name) is not None
            and getattr(options, name) != _DOCX_NO_OP.get(name)
        ]
        if refused:
            return f"{', '.join(refused)} not supported for DOCX input (no pages, no OCR)"
        return None
    if options.ocr == "off":
        return None
    if options.ocr_min_confidence is not None and ocr_engine not in _CONFIDENCE_OCR_ENGINES:
        return (
            f"ocr_engine {ocr_engine!r} has no confidence threshold; ocr_min_confidence needs "
            f"{', '.join(sorted(_CONFIDENCE_OCR_ENGINES))}"
        )
    if ocr_engine == "rapidocr":
        unbundled = [lang for lang in options.languages or () if lang not in _RAPIDOCR_LANGUAGES]
        if unbundled:
            return f"ocr_engine 'rapidocr' has no bundled offline recognizer for {', '.join(unbundled)}"
    return None


__all__ = [
    "DEFAULT_OCR_ENGINE",
    "DOCX_MEDIA_TYPE",
    "CONTEXT_KEYS",
    "MAX_CONTEXT_CHARS",
    "JobContext",
    "AudioOptions",
    "DocumentOptions",
    "DocumentPipeline",
    "Language",
    "OcrEngine",
    "OcrMode",
    "OmrOptions",
    "OmrPen",
    "document_options_conflict",
]
