"""``resona omr``: a scanned paper form + its form packages -> one hub ``omr`` job (or ``--local``).

The job input is a zip bundle built here in a temporary directory::

    scan.pdf                      # or scan-0001.png, scan-0002.png, ... from a directory of PNGs
    forms/<form-id>/form.json     # omr-layout/v1, or SurveyJS with ``omr`` extensions
    forms/<form-id>/pages/<n>.png # reference pages

A form package is a directory holding ``form.json`` and ``pages/``; its name is the form id.
Writes ``<stem>.omr.json`` (the whole job result) and ``<stem>.omr.md`` (the field table).
"""
from __future__ import annotations

import json
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError
from resona_job_core.omr import FORM_ID_PATTERN, MAX_FILES, MAX_TOTAL_BYTES
from resona_job_core.omr_surveyjs import read_form
from resona_job_core.options import OmrOptions

from .hub import WEBHOOK_HELP, check_privacy_flags, fail
from .media import MediaRequest, run_media
from .outputs import OutputPaths

_FORM_ID = re.compile(FORM_ID_PATTERN)
_DIGITS = re.compile(r"(\d+)")
# The engine numbers PNG scan pages with at most four digits (scan-0001.png ... scan-9999.png).
MAX_SCAN_PAGES = 9999


class BundleError(ValueError):
    """The scan or a form package cannot be bundled; the message names the path."""


def _natural_key(path: Path) -> list[object]:
    """``page-2.png`` before ``page-10.png``."""
    return [int(part) if part.isdigit() else part.casefold() for part in _DIGITS.split(path.name)]


def scan_members(scan: Path) -> list[tuple[str, Path]]:
    """Zip member names for the scan: ``scan.pdf`` for a PDF, ``scan-NNNN.png`` for PNG pages
    (a single PNG or a directory of them, in natural name order)."""
    if scan.is_dir():
        pages = sorted((p for p in scan.iterdir() if p.is_file() and p.suffix.lower() == ".png"), key=_natural_key)
        if not pages:
            raise BundleError(f"{scan} holds no PNG scan pages")
    elif scan.is_file() and scan.suffix.lower() == ".pdf":
        return [("scan.pdf", scan)]
    elif scan.is_file() and scan.suffix.lower() == ".png":
        pages = [scan]
    else:
        raise BundleError(f"{scan} is not a PDF, a PNG or a directory of PNG scan pages")
    if len(pages) > MAX_SCAN_PAGES:
        raise BundleError(f"{scan} holds more than {MAX_SCAN_PAGES} PNG scan pages")
    return [(f"scan-{n:04d}.png", page) for n, page in enumerate(pages, 1)]


def form_members(form: Path) -> tuple[str, list[tuple[str, Path]]]:
    """(form id, zip members) of one form package: ``form.json`` and every file under ``pages/``.

    ``form`` is the package directory or its ``form.json``; the directory name is the form id.
    The form description is validated here, so an error names the form and the offending
    question or field before anything is uploaded (never form texts: they are licensed)."""
    directory = form.parent if form.is_file() and form.name == "form.json" else form
    if not (directory / "form.json").is_file():
        raise BundleError(f"{form} is not a form package (a directory with form.json and pages/)")
    form_id = directory.resolve().name
    if not _FORM_ID.match(form_id):
        raise BundleError(f"form package directory name {form_id!r} is not a valid form id "
                          "(lowercase letters, digits and '-', at most 64 characters)")
    try:
        document = json.loads((directory / "form.json").read_bytes())
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BundleError(f"form {form_id}: form.json is not valid JSON") from None
    try:
        layout, _ = read_form(document, form_id=form_id)
    except ValueError as exc:
        raise BundleError(f"form {form_id}: {exc}") from None
    pages_dir = directory / "pages"
    pages = sorted(p for p in pages_dir.rglob("*") if p.is_file()) if pages_dir.is_dir() else []
    if not pages:
        raise BundleError(f"form package {directory} has no reference pages under pages/")
    members = [(f"forms/{form_id}/form.json", directory / "form.json")]
    members += [(f"forms/{form_id}/pages/{p.relative_to(pages_dir).as_posix()}", p) for p in pages]
    names = {name for name, _ in members}
    for page in layout.pages:
        if f"forms/{form_id}/{page.image}" not in names:
            raise BundleError(f"form {form_id}: reference page {page.n} ({page.image}) is not under pages/")
    return form_id, members


def build_bundle(scan: Path, forms: list[Path], dest: Path) -> list[str]:
    """Write the job's zip to ``dest``; returns the form ids in order. Raises :class:`BundleError`."""
    if not forms:
        raise BundleError("at least one --form is required")
    members = scan_members(scan)
    form_ids: list[str] = []
    for form in forms:
        form_id, form_files = form_members(form)
        if form_id in form_ids:
            raise BundleError(f"form id {form_id!r} is given twice")
        form_ids.append(form_id)
        members += form_files
    if len(members) > MAX_FILES:
        raise BundleError(f"the bundle would hold {len(members)} files, the engine accepts at most {MAX_FILES}")
    if sum(path.stat().st_size for _, path in members) > MAX_TOTAL_BYTES:
        raise BundleError(f"the bundle would exceed {MAX_TOTAL_BYTES // (1024 * 1024)} MB, the engine's limit")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in members:
            # PNG and PDF scans are already compressed.
            compress = zipfile.ZIP_STORED if path.suffix.lower() in (".png", ".pdf") else zipfile.ZIP_DEFLATED
            archive.write(path, name, compress_type=compress)
    return form_ids


def scan_stem(scan: Path) -> str:
    return scan.name if scan.is_dir() else scan.stem


@dataclass
class OmrRequest(MediaRequest):
    """A media request for the one bundle of an OMR run; outputs are named after the scan."""

    scan: Path = field(default_factory=Path)

    def paths(self, source: Path) -> OutputPaths:
        directory = self.output_dir or self.scan.resolve().parent
        stem = scan_stem(self.scan)
        return OutputPaths(markdown=directory / f"{stem}.omr.md", result=directory / f"{stem}.omr.json")


def omr_options(forms: Optional[str], pen: Optional[str], dpi: Optional[int], page_start: Optional[int],
                page_end: Optional[int], crops: bool) -> OmrOptions:
    values = {
        "forms": [x.strip() for x in forms.split(",") if x.strip()] if forms is not None else None,
        "pen": pen, "dpi": dpi, "page_start": page_start, "page_end": page_end, "crops": crops or None,
    }
    try:
        return OmrOptions(**{k: v for k, v in values.items() if v is not None})
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
        fail(f"invalid omr options: {problems}")


def omr_scan(
    scan: Path = typer.Argument(..., help="Scan PDF, a PNG, or a directory of PNG scan pages.", metavar="SCAN"),
    form: list[Path] = typer.Option(..., "--form",
        help="Form package directory (form.json + pages/<n>.png) or its form.json; repeat for more forms."),
    local: bool = typer.Option(False, "--local",
        help="Process on this machine with cached hub settings instead of the hub."),
    output_dir: Optional[Path] = typer.Option(None, "--output-dir",
        help="Directory for <stem>.omr.json and <stem>.omr.md (default: next to the scan)."),
    as_json: bool = typer.Option(False, "--json", help="Print a JSON report on stdout."),
    pen: Optional[str] = typer.Option(None, "--pen", help="Ink colour: auto (default), blue, black or any."),
    dpi: Optional[int] = typer.Option(None, "--dpi", help="Render resolution of PDF scan pages (100-400, default 200)."),
    page_start: Optional[int] = typer.Option(None, "--page-start", help="First scan page to read (1-based)."),
    page_end: Optional[int] = typer.Option(None, "--page-end", help="Last scan page to read (inclusive)."),
    crops: bool = typer.Option(False, "--crops", help="Attach each field's scan area as a PNG (review view)."),
    forms: Optional[str] = typer.Option(None, "--forms",
        help="Comma-separated form ids to consider (default: every --form)."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing outputs."),
    no_wait: bool = typer.Option(False, "--no-wait", help="Submit and print the job ID; do not wait."),
    timeout: Optional[float] = typer.Option(None, "--timeout",
        help="Seconds to wait; the job keeps running on the hub afterwards."),
    private: bool = typer.Option(False, "--private", help="Require private processing (the default)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud",
        help="Allow cloud stages; still requires the organization to enable cloud processing."),
    execution_profile: Optional[str] = typer.Option(None, "--execution-profile",
        help="Execution profile (approved engine candidates), e.g. cpu-private."),
    webhook: Optional[str] = typer.Option(None, "--webhook", help=WEBHOOK_HELP),
):
    """Read the marks of scanned paper forms (form OMR) through the hub (or explicitly with --local).

    Bundles the scan with the form packages into one job. Writes <stem>.omr.json (the job
    result; its structured.omr is an omr-result/v1 document) and <stem>.omr.md (field table).
    """
    want_private = check_privacy_flags(private, allow_cloud)
    options = omr_options(forms, pen, dpi, page_start, page_end, crops)
    with tempfile.TemporaryDirectory(prefix="resona-omr-") as tmp:
        bundle = Path(tmp) / f"{scan_stem(scan)}.zip"
        try:
            build_bundle(scan, form, bundle)
        except (BundleError, OSError) as e:
            fail(str(e))
        run_media(OmrRequest(
            kind="omr",
            files=[bundle],
            output_dir=output_dir,
            force=force,
            as_json=as_json,
            no_wait=no_wait,
            wait_timeout=timeout,
            private=want_private,
            execution_profile=execution_profile,
            language=None,
            engine=None,
            model=None,
            profile=None,
            options=options,
            local=local,
            webhook=webhook,
            input_label=str(scan),
            scan=scan,
        ))
