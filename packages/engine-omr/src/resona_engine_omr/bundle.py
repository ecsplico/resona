"""Read an ``omr`` job's input zip: the scan and the form descriptions with their reference pages.

Layout of the zip (see :mod:`resona_job_core.omr`)::

    scan.pdf                      # or scan-001.png, scan-002.png, ...
    forms/<form-id>/form.json     # omr-layout/v1, or SurveyJS with ``omr`` extensions
    forms/<form-id>/pages/<n>.png # reference pages

The archive is untrusted: member names must be relative paths without ``..`` segments,
symlinks are refused, and the member count and declared uncompressed size are bounded
before anything is read. Images are PNG only; their pixel count (from the IHDR header) and
that of rendered PDF pages are bounded by :data:`MAX_PIXELS` before anything is decoded.
"""

from __future__ import annotations

import json
import re
import stat
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import cv2
import numpy as np
from resona_job_core.omr import FORM_ID_PATTERN, MAX_FILES, MAX_PIXELS, MAX_TOTAL_BYTES, OmrLayout
from resona_job_core.omr_surveyjs import read_form

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_SCAN_PNG = re.compile(r"^scan-(\d{1,4})\.png$")
_FORM_JSON = re.compile(r"^forms/([^/]+)/form\.json$")
_FORM_ID = re.compile(FORM_ID_PATTERN)


class InvalidOmrBundle(ValueError):
    """The input zip is unsafe, incomplete or holds an invalid form description."""


def check_pixels(width: float, height: float, what: str) -> None:
    """Raise :class:`InvalidOmrBundle` when a ``width`` x ``height`` raster exceeds :data:`MAX_PIXELS`."""
    if width * height > MAX_PIXELS:
        raise InvalidOmrBundle(f"{what} is larger than {MAX_PIXELS // 1_000_000} megapixels")


def decode_png(data: bytes, what: str) -> np.ndarray:
    """Decode a PNG to BGR after checking its IHDR size against :data:`MAX_PIXELS`."""
    if len(data) < 24 or not data.startswith(_PNG_SIGNATURE) or data[12:16] != b"IHDR":
        raise InvalidOmrBundle(f"{what} is not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    check_pixels(width, height, what)
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise InvalidOmrBundle(f"{what} is not a readable PNG")
    return image


@dataclass(frozen=True)
class Form:
    layout: OmrLayout
    pages: dict[int, np.ndarray]
    """Reference page number -> BGR image."""
    surveyjs: bool


@dataclass(frozen=True)
class Bundle:
    scan_pdf: bytes | None
    scan_images: list[bytes]
    """Encoded PNGs in page order (``scan-001.png`` ...); empty when ``scan_pdf`` is set."""
    forms: list[Form]


def read_bundle(path: Path, *, form_ids: list[str] | None = None) -> Bundle:
    """Open and validate the zip at ``path``; ``form_ids`` restricts the forms that are loaded."""
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise InvalidOmrBundle("input is not a readable zip archive") from exc
    with archive:
        members = _checked_members(archive)
        return _load(archive, members, form_ids)


def _checked_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise InvalidOmrBundle(f"zip holds more than {MAX_FILES} entries")
    if sum(info.file_size for info in infos) > MAX_TOTAL_BYTES:
        raise InvalidOmrBundle(f"zip expands to more than {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
    members: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = info.filename
        if not _safe_name(name):
            raise InvalidOmrBundle(f"unsafe path in zip: {name!r}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise InvalidOmrBundle(f"symlink in zip: {name!r}")
        if info.is_dir():
            continue
        if name in members:
            raise InvalidOmrBundle(f"duplicate path in zip: {name!r}")
        members[name] = info
    return members


def _safe_name(name: str) -> bool:
    if not name or "\\" in name or "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return False
    parts = PurePosixPath(name).parts
    return all(part not in ("..", ".") for part in parts) and not name.startswith("./")


def _read(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    try:
        return archive.read(info)
    # CRC mismatch, encrypted member, corrupt deflate stream, truncated member, unknown compression
    except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError, NotImplementedError) as exc:
        raise InvalidOmrBundle(f"cannot read {info.filename!r} from zip") from exc


def _load(archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo], form_ids: list[str] | None) -> Bundle:
    scan_pdf = _read(archive, members["scan.pdf"]) if "scan.pdf" in members else None
    numbered = sorted((int(m.group(1)), name) for name in members if (m := _SCAN_PNG.match(name)))
    if scan_pdf is not None and numbered:
        raise InvalidOmrBundle("zip holds both scan.pdf and scan-*.png")
    if scan_pdf is None and not numbered:
        raise InvalidOmrBundle("zip holds no scan (scan.pdf or scan-001.png ...)")
    numbers = [n for n, _ in numbered]
    if len(set(numbers)) != len(numbers):
        raise InvalidOmrBundle("scan page images are numbered twice")
    scan_images = [_read(archive, members[name]) for _, name in numbered]

    available = {m.group(1): name for name in members if (m := _FORM_JSON.match(name))}
    wanted = sorted(available) if form_ids is None else list(dict.fromkeys(form_ids))
    unknown = sorted(set(wanted) - set(available))
    if unknown:
        raise InvalidOmrBundle(f"forms not in zip: {', '.join(unknown)}")
    if not wanted:
        raise InvalidOmrBundle("zip holds no form (forms/<form-id>/form.json)")
    forms = [_load_form(archive, members, form_id, available[form_id]) for form_id in wanted]
    return Bundle(scan_pdf=scan_pdf, scan_images=scan_images, forms=forms)


def _load_form(archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo], form_id: str, name: str) -> Form:
    if not _FORM_ID.match(form_id):
        raise InvalidOmrBundle(f"form folder {form_id!r} is not a form id slug")
    try:
        document = json.loads(_read(archive, members[name]))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidOmrBundle(f"form {form_id}: form.json is not valid JSON") from exc
    try:
        layout, surveyjs = read_form(document, form_id=form_id)
    except ValueError as exc:  # names the question or field, never form texts
        raise InvalidOmrBundle(f"form {form_id}: {exc}") from None
    pages: dict[int, np.ndarray] = {}
    for page in layout.pages:
        member = f"forms/{form_id}/{page.image}"
        if member not in members:
            raise InvalidOmrBundle(f"form {form_id}: reference page {page.n} ({page.image}) missing")
        pages[page.n] = decode_png(_read(archive, members[member]), f"form {form_id}: reference page {page.n}")
    return Form(layout=layout, pages=pages, surveyjs=surveyjs)
