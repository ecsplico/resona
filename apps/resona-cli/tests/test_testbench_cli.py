"""`resona testbench add|list|reference|rerun|rate|status`."""
import json
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from resona_cli.main import app
from resona_client.client import ResonaAPIError
from resona_client.config import EngineConfig

runner = CliRunner()


@pytest.fixture(autouse=True)
def _hub(monkeypatch):
    monkeypatch.setattr(EngineConfig, "load", classmethod(lambda cls: cls()))
    monkeypatch.setenv("RESONA_API_URL", "http://hub.test")


def _run(client, *args):
    with patch("resona_client.client.ResonaClient.from_config", return_value=client):
        return runner.invoke(app, ["testbench", *args])


def test_add_contributes_each_file_in_directory(tmp_path):
    (tmp_path / "a.wav").write_bytes(b"a")
    (tmp_path / "b.wav").write_bytes(b"b")
    client = MagicMock()
    client.testbench_contribute.side_effect = [
        {"id": 1, "status": "awaiting_draft", "kind": "audio"},
        {"id": 2, "status": "awaiting_draft", "kind": "audio"},
    ]

    result = _run(client, "add", str(tmp_path), "--language", "de", "--label", "x")

    assert result.exit_code == 0, result.output
    assert client.testbench_contribute.call_count == 2
    assert client.testbench_contribute.call_args.kwargs == {"language": "de", "label": "x"}
    assert "awaiting_draft" in result.stdout


def test_add_json(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"a")
    client = MagicMock()
    client.testbench_contribute.return_value = {"id": 7, "status": "awaiting_draft", "kind": "audio"}

    result = _run(client, "add", str(f), "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["id"] == 7


def test_add_disabled_hints_settings(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"a")
    client = MagicMock()
    client.testbench_contribute.side_effect = ResonaAPIError(403, "testbench_disabled", "off")

    result = _run(client, "add", str(f))

    assert result.exit_code == 1
    assert "testbench_enabled" in result.output and "resona settings set --file" in result.output


def test_add_partial_failure_exits_1(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"a")
    client = MagicMock()
    client.testbench_contribute.side_effect = ResonaAPIError(415, "unsupported_media", "nope")

    result = _run(client, "add", str(f))

    assert result.exit_code == 1
    assert "unsupported_media" in result.output


def test_list_filters_and_prints():
    client = MagicMock()
    client.testbench_list_items.return_value = {
        "items": [{"id": 3, "kind": "audio", "status": "corrected", "run_count": 4, "label": "memo"}],
        "next_cursor": None,
    }

    result = _run(client, "list", "--status", "corrected", "--kind", "audio")

    assert result.exit_code == 0, result.output
    assert client.testbench_list_items.call_args.kwargs["status"] == "corrected"
    assert "3\taudio\tcorrected\truns=4\tmemo" in result.stdout


def test_status_disabled():
    client = MagicMock()
    client.testbench_status.return_value = {"enabled": False, "items": 0, "corrected": 0, "runs": 0}

    result = _run(client, "status")

    assert result.exit_code == 0, result.output
    assert "enabled: false" in result.stdout


def test_reference_uploads_the_corrected_file(tmp_path):
    f = tmp_path / "scan.md"
    f.write_text("# Befund\n", encoding="utf-8")
    client = MagicMock()
    client.testbench_set_reference_file.return_value = {"id": 4, "status": "corrected", "reference": "# Befund\n"}

    result = _run(client, "reference", "4", str(f))

    assert result.exit_code == 0, result.output
    assert client.testbench_set_reference_file.call_args.args == (4, f)
    assert "4\tcorrected\treference: 9 characters" in result.stdout


def test_rerun_parses_candidates_and_items():
    client = MagicMock()
    client.testbench_rerun.return_value = {
        "items": [{"item_id": 1, "id": 5, "status": "queued",
                   "candidate": {"engine": "docling", "model": "docling-standard", "accelerator": "cpu",
                                 "ocr_engine": "rapidocr"}}],
        "skipped": 2,
    }

    result = _run(client, "rerun", "-c", "docling/docling-standard@cpu#rapidocr", "-i", "1", "--include-uncorrected")

    assert result.exit_code == 0, result.output
    assert client.testbench_rerun.call_args.args == (
        [{"engine": "docling", "model": "docling-standard", "accelerator": "cpu", "ocr_engine": "rapidocr"}],
    )
    assert client.testbench_rerun.call_args.kwargs == {"item_ids": [1], "corrected_only": False}
    assert "1\t5\tqueued\tdocling/docling-standard@cpu#rapidocr" in result.stdout
    assert "skipped (already active): 2" in result.output


def test_rerun_defaults_to_every_offered_candidate():
    cand = {"engine": "faster-whisper", "model": "m", "accelerator": "cpu"}
    client = MagicMock()
    client.testbench_candidates.return_value = {"items": [{"kind": "audio", "candidate": cand}]}
    client.testbench_rerun.return_value = {"items": [], "skipped": 0}

    result = _run(client, "rerun")

    assert result.exit_code == 0, result.output
    assert client.testbench_rerun.call_args.args == ([cand],)
    assert client.testbench_rerun.call_args.kwargs == {"item_ids": None, "corrected_only": True}


def test_rerun_rejects_a_malformed_candidate():
    result = _run(MagicMock(), "rerun", "-c", "docling@cpu")

    assert result.exit_code == 1
    assert "engine/model@accelerator" in result.output


def test_rate_and_clear():
    client = MagicMock()
    client.testbench_rate_run.return_value = {"id": 9, "rating": 4}
    result = _run(client, "rate", "3", "9", "4", "--note", "gut")
    assert result.exit_code == 0, result.output
    assert client.testbench_rate_run.call_args.args == (3, 9, 4, "gut")

    client.testbench_rate_run.return_value = {"id": 9, "rating": None}
    result = _run(client, "rate", "3", "9", "--clear")
    assert result.exit_code == 0, result.output
    assert client.testbench_rate_run.call_args.args == (3, 9, None, None)
    assert "rating: -" in result.stdout

    assert _run(client, "rate", "3", "9").exit_code == 1
    assert _run(client, "rate", "3", "9", "6").exit_code != 0
