"""The hub image's Piper voice fetcher retries rate limits and server errors only."""
import hashlib
import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "fetch_piper_voices", Path(__file__).parents[1] / "docker" / "fetch_piper_voices.py")
fetcher = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fetcher)

URL = "https://huggingface.co/rhasspy/piper-voices/resolve/abc/de/de_DE/thorsten/medium/x.onnx"
BODY = b"onnx bytes"


def _answers(monkeypatch, *answers):
    """urlopen answers in order: an int is an HTTP error status, bytes a body."""
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        answer = answers[len(calls) - 1]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "error", {}, io.BytesIO())
        return io.BytesIO(answer)

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", urlopen)
    return calls


@pytest.mark.parametrize("status", [429, 503])
def test_retries_a_rate_limit_or_server_error_with_backoff(monkeypatch, tmp_path, status):
    calls = _answers(monkeypatch, status, status, BODY)
    sleeps = []
    digest = fetcher.download(URL, tmp_path / "x.part", sleep=sleeps.append)
    assert digest == hashlib.sha256(BODY).hexdigest()
    assert (tmp_path / "x.part").read_bytes() == BODY
    assert len(calls) == 3
    assert sleeps == [2, 4]


def test_gives_up_after_three_attempts(monkeypatch, tmp_path):
    calls = _answers(monkeypatch, 502, 502, 502)
    with pytest.raises(urllib.error.HTTPError):
        fetcher.download(URL, tmp_path / "x.part", sleep=lambda s: None)
    assert len(calls) == 3


def test_a_client_error_fails_at_once(monkeypatch, tmp_path):
    calls = _answers(monkeypatch, 404, BODY)
    with pytest.raises(urllib.error.HTTPError):
        fetcher.download(URL, tmp_path / "x.part", sleep=lambda s: None)
    assert len(calls) == 1
