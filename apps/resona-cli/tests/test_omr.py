"""`resona omr`: the scan and form packages bundled into one omr job, hub and --local."""
import json
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from resona_cli import settings_cache
from resona_cli.main import app
from resona_cli.omr import BundleError, build_bundle
from resona_client.client import JobRef, JobView, OmrOptions
from resona_client.config import EngineConfig
from resona_job_core import JobResult

runner = CliRunner()
TABLE = "| Form | Feld | Wert | p | Zustand |\n|---|---|---|---|---|\n| fbb | item_1 | 2 | 0.99 | ok |"


@pytest.fixture(autouse=True)
def _hub(monkeypatch, tmp_path):
    monkeypatch.setattr(EngineConfig, "load", classmethod(lambda cls: cls()))
    monkeypatch.setattr(settings_cache, "CACHE_DIR", tmp_path / "settings-cache")
    monkeypatch.setenv("RESONA_API_URL", "http://hub.test")


def _layout(form_id: str, pages: int) -> dict:
    """A valid omr-layout/v1 document: one single-choice field per reference page."""
    return {
        "schema": "omr-layout/v1", "id": form_id,
        "pages": [{"n": n, "image": f"pages/{n}.png"} for n in range(1, pages + 1)],
        "fields": [{"id": f"item_{n}", "page": n, "select": "single",
                    "options": [{"value": 0, "box": [0.1, 0.1, 0.02, 0.02]}]} for n in range(1, pages + 1)],
    }


def _form(root: Path, form_id: str, pages: int = 2) -> Path:
    directory = root / form_id
    (directory / "pages").mkdir(parents=True)
    (directory / "form.json").write_text(json.dumps(_layout(form_id, pages)))
    for n in range(1, pages + 1):
        (directory / "pages" / f"{n}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([n]))
    return directory


def _pdf(tmp_path: Path) -> Path:
    scan = tmp_path / "scan_0001.pdf"
    scan.write_bytes(b"%PDF-1.4\n")
    return scan


def _names(bundle: Path) -> list[str]:
    with zipfile.ZipFile(bundle) as archive:
        return archive.namelist()


def _result() -> JobResult:
    return JobResult(
        kind="omr", raw_text=TABLE, markdown=TABLE,
        structured={"omr": {"schema": "omr-result/v1", "fields": {}}},
        provenance={"stages": [{"stage": "omr", "engine": "omr", "model": "opencv",
                                "accelerator": "cpu", "seconds": 0.5}]})


# -- Bundle -------------------------------------------------------------------

def test_bundle_holds_the_pdf_scan_and_every_form_package(tmp_path):
    forms = tmp_path / "forms"
    first, second = _form(forms, "fbb-ssv", pages=3), _form(forms, "fbb-adhs", pages=1)
    bundle = tmp_path / "job.zip"

    ids = build_bundle(_pdf(tmp_path), [first, second / "form.json"], bundle)

    assert ids == ["fbb-ssv", "fbb-adhs"]
    assert _names(bundle) == [
        "scan.pdf",
        "forms/fbb-ssv/form.json", "forms/fbb-ssv/pages/1.png", "forms/fbb-ssv/pages/2.png",
        "forms/fbb-ssv/pages/3.png",
        "forms/fbb-adhs/form.json", "forms/fbb-adhs/pages/1.png",
    ]


def test_png_scan_directory_becomes_numbered_pages_in_natural_order(tmp_path):
    scans = tmp_path / "scans"
    scans.mkdir()
    for name in ("page-10.png", "page-2.png", "page-1.PNG", "notes.txt"):
        (scans / name).write_bytes(name.encode())
    bundle = tmp_path / "job.zip"

    build_bundle(scans, [_form(tmp_path, "fbb")], bundle)

    with zipfile.ZipFile(bundle) as archive:
        pages = [(n, archive.read(n)) for n in archive.namelist() if n.startswith("scan")]
    assert pages == [("scan-0001.png", b"page-1.PNG"), ("scan-0002.png", b"page-2.png"),
                     ("scan-0003.png", b"page-10.png")]


@pytest.mark.parametrize("problem, message", [
    ("duplicate", "given twice"),
    ("bad_id", "not a valid form id"),
    ("no_pages", "no reference pages"),
    ("no_form_json", "not a form package"),
    ("bad_scan", "is not a PDF"),
    ("empty_scan_dir", "holds no PNG"),
])
def test_bundle_refuses_unusable_inputs(tmp_path, problem, message):
    scan = _pdf(tmp_path)
    forms = [_form(tmp_path / "a", "fbb")]
    if problem == "duplicate":
        forms.append(_form(tmp_path / "b", "fbb"))
    elif problem == "bad_id":
        forms = [_form(tmp_path, "FBB_ssv")]
    elif problem == "no_pages":
        empty = tmp_path / "empty"
        empty.mkdir()
        (empty / "form.json").write_text(json.dumps(_layout("empty", 1)))
        forms = [empty]
    elif problem == "no_form_json":
        forms = [tmp_path]
    elif problem == "bad_scan":
        scan = tmp_path / "scan.jpg"
        scan.write_bytes(b"\xff\xd8\xff")
    elif problem == "empty_scan_dir":
        scan = tmp_path / "nothing"
        scan.mkdir()

    with pytest.raises(BundleError, match=message):
        build_bundle(scan, forms, tmp_path / "job.zip")


def test_invalid_layout_names_the_form_and_field(tmp_path):
    directory = _form(tmp_path, "fbb")
    layout = _layout("fbb", 2)
    layout["fields"][1]["options"][0]["box"] = [0.9, 0.9, 0.5, 0.5]
    (directory / "form.json").write_text(json.dumps(layout))

    with pytest.raises(BundleError, match="^form fbb: invalid layout: field 'item_2' options\\[0\\].box"):
        build_bundle(_pdf(tmp_path), [directory], tmp_path / "job.zip")


def test_surveyjs_error_names_the_question_not_its_texts(tmp_path):
    directory = _form(tmp_path, "fbb")
    (directory / "form.json").write_text(json.dumps({"pages": [{"elements": [{
        "type": "radiogroup", "name": "q7", "choices": [{"value": "nie", "text": "Licensed wording"}],
        "omr": {"page": 1, "cells": {"oft": [0.1, 0.1, 0.02, 0.02]}}}]}]}))

    with pytest.raises(BundleError, match="^form fbb: question 'q7'") as raised:
        build_bundle(_pdf(tmp_path), [directory], tmp_path / "job.zip")
    assert not any(text in str(raised.value) for text in ("Licensed", "nie", "oft"))


def test_reference_page_outside_pages_is_refused(tmp_path):
    directory = _form(tmp_path, "fbb", pages=1)
    layout = _layout("fbb", 1)
    layout["pages"][0]["image"] = "scans/1.png"
    (directory / "form.json").write_text(json.dumps(layout))

    with pytest.raises(BundleError, match="reference page 1 \\(scans/1.png\\) is not under pages/"):
        build_bundle(_pdf(tmp_path), [directory], tmp_path / "job.zip")


def test_bundle_over_the_engine_file_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("resona_cli.omr.MAX_FILES", 3)

    with pytest.raises(BundleError, match="would hold 4 files, the engine accepts at most 3"):
        build_bundle(_pdf(tmp_path), [_form(tmp_path, "fbb")], tmp_path / "job.zip")


# -- Hub ----------------------------------------------------------------------

def _client(captured: dict):
    client = MagicMock()

    def submit(path, **kwargs):
        captured["names"] = _names(path)
        captured["kwargs"] = kwargs
        return JobRef(job_id=9, status="pending")

    client.submit_job.side_effect = submit
    client.wait_for_job.return_value = JobView.from_dict({
        "job_id": 9, "kind": "omr", "status": "completed", "private": True,
        "execution_profile": "cpu-private",
        "candidate": {"engine": "omr", "model": "opencv", "accelerator": "cpu"}})
    client.get_result.return_value = _result()
    return client


def test_omr_submits_one_bundle_job_and_writes_json_and_markdown(tmp_path):
    scan = _pdf(tmp_path)
    form = _form(tmp_path, "fbb-ssv", pages=1)
    captured: dict = {}
    client = _client(captured)

    with patch("resona_client.client.ResonaClient.from_config", return_value=client):
        result = runner.invoke(app, ["omr", str(scan), "--form", str(form), "--pen", "blue", "--dpi", "300",
                                     "--page-start", "2", "--page-end", "4", "--crops", "--forms", "fbb-ssv",
                                     "--output-dir", str(tmp_path / "out"), "--json"])

    assert result.exit_code == 0, result.output
    assert captured["names"] == ["scan.pdf", "forms/fbb-ssv/form.json", "forms/fbb-ssv/pages/1.png"]
    assert captured["kwargs"]["kind"] == "omr" and captured["kwargs"]["private"] is True
    assert captured["kwargs"]["options"] == OmrOptions(forms=["fbb-ssv"], pen="blue", dpi=300, page_start=2,
                                                       page_end=4, crops=True)
    stored = json.loads((tmp_path / "out" / "scan_0001.omr.json").read_text())
    assert stored["kind"] == "omr" and stored["structured"]["omr"]["schema"] == "omr-result/v1"
    markdown = (tmp_path / "out" / "scan_0001.omr.md").read_text()
    assert markdown.rstrip().endswith(TABLE) and 'engine: "omr"' in markdown
    [job] = json.loads(result.stdout)["jobs"]
    assert (job["job_id"], job["status"], job["input"]) == (9, "completed", str(scan))


def test_omr_outputs_default_to_the_scan_directory(tmp_path):
    scan = _pdf(tmp_path)
    client = _client({})

    with patch("resona_client.client.ResonaClient.from_config", return_value=client):
        result = runner.invoke(app, ["omr", str(scan), "--form", str(_form(tmp_path, "fbb"))])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "scan_0001.omr.json").exists() and (tmp_path / "scan_0001.omr.md").exists()


@pytest.mark.parametrize("args, message", [
    (["--pen", "red"], "invalid omr options"),
    (["--dpi", "50"], "invalid omr options"),
    (["--page-start", "4", "--page-end", "2"], "invalid omr options"),
    (["--forms", "Not_An_Id"], "invalid omr options"),
])
def test_omr_rejects_invalid_options_before_submitting(tmp_path, args, message):
    client = _client({})

    with patch("resona_client.client.ResonaClient.from_config", return_value=client):
        result = runner.invoke(app, ["omr", str(_pdf(tmp_path)), "--form", str(_form(tmp_path, "fbb")), *args])

    assert result.exit_code == 1
    assert message in result.output
    client.submit_job.assert_not_called()


def test_omr_without_usable_form_fails_with_the_reason_on_stderr(tmp_path):
    client = _client({})

    with patch("resona_client.client.ResonaClient.from_config", return_value=client):
        result = runner.invoke(app, ["omr", str(_pdf(tmp_path)), "--form", str(tmp_path / "missing")])

    assert result.exit_code == 1
    assert "not a form package" in result.stderr
    client.submit_job.assert_not_called()


# -- Local --------------------------------------------------------------------

class _FakeExecution:
    """Stands in for the execution subprocess: records snapshot and bundle names, writes a result."""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, argv, *, env, **kwargs):
        args = dict(zip(argv[3::2], argv[4::2]))
        self.calls.append({"snapshot": json.loads(Path(args["--snapshot"]).read_text()),
                           "names": _names(Path(args["--input"]))})
        Path(args["--out"]).write_text(_result().model_dump_json())
        return subprocess.CompletedProcess(argv, 0)


def test_omr_local_runs_the_omr_candidate_on_the_bundle(tmp_path, monkeypatch):
    fake = _FakeExecution()
    monkeypatch.setattr("resona_cli.local_run.subprocess.run", fake)
    scans = tmp_path / "scans"
    scans.mkdir()
    (scans / "1.png").write_bytes(b"\x89PNG")
    forms = [_form(tmp_path, "fbb", pages=1), _form(tmp_path, "teacher", pages=1)]

    with patch("resona_client.client.ResonaClient.from_config") as from_config:
        result = runner.invoke(app, ["omr", str(scans), *(a for f in forms for a in ("--form", str(f))),
                                     "--local", "--execution-profile", "cpu-private", "--pen", "black",
                                     "--output-dir", str(tmp_path / "out")])

    assert result.exit_code == 0, result.output
    from_config.assert_not_called()
    [call] = fake.calls
    assert call["snapshot"]["kind"] == "omr"
    assert call["snapshot"]["candidate"] == {"engine": "omr", "model": "opencv", "model_revision": None,
                                             "accelerator": "cpu", "ocr_engine": None}
    assert call["snapshot"]["options"]["pen"] == "black"
    assert call["names"] == ["scan-0001.png", "forms/fbb/form.json", "forms/fbb/pages/1.png",
                             "forms/teacher/form.json", "forms/teacher/pages/1.png"]
    assert (tmp_path / "out" / "scans.omr.json").exists() and (tmp_path / "out" / "scans.omr.md").exists()
