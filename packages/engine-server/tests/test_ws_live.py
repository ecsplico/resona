"""WS /ws/live: ``finalize`` flushes the audio so far and keeps the session open."""
import base64
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

import resona_asr_core.live_transcriber as lt_mod


class _ScriptedEngine:
    """Windowed engine: each transcribe call returns the next scripted text."""

    def __init__(self, texts):
        self.texts = list(texts)

    def transcribe(self, audio, **kwargs):
        return {"text": self.texts.pop(0), "language": "de", "segments": []}


def _audio(seconds: float) -> dict:
    pcm = np.zeros(int(16000 * seconds), dtype=np.int16).tobytes()
    return {"type": "audio", "data": base64.b64encode(pcm).decode("ascii"), "sample_rate": 16000}


def test_finalize_flushes_and_keeps_the_session_open(monkeypatch):
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(
        ["eins zwei", "drei vier"]
    ))
    with patch("resona_engine_server.auth.config", return_value=None):
        from resona_engine_server.app import app
        client = TestClient(app)
        with client.websocket_connect("/ws/live?language=de") as ws:
            ws.send_json(_audio(1.0))
            ws.send_json({"type": "finalize"})
            first = ws.receive_json()
            ws.send_json({"type": "finalize"})  # nothing buffered
            empty = ws.receive_json()
            ws.send_json(_audio(1.0))
            ws.send_json({"type": "finalize"})
            second = ws.receive_json()
            ws.send_json({"type": "stop"})
            closing = ws.receive_json()
            stopped = ws.receive_json()

    assert first == {"type": "final", "text": "eins zwei", "delta": "eins zwei", "from_finalize": True}
    assert empty == {"type": "final", "text": "eins zwei", "delta": "", "from_finalize": True}
    assert second == {
        "type": "final", "text": "eins zwei drei vier", "delta": "drei vier", "from_finalize": True,
    }
    assert closing == {"type": "final", "text": "eins zwei drei vier", "delta": ""}
    assert stopped == {"type": "stopped"}
