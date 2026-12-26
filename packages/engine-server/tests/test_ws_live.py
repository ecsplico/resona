"""WS /ws/live: ``finalize`` flushes the audio so far and keeps the session open."""
import base64
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import resona_asr_core.live_transcriber as lt_mod


class _ScriptedEngine:
    """Windowed engine: each transcribe call returns the next scripted text."""

    def __init__(self, texts):
        self.texts = list(texts)

    def transcribe(self, audio, **kwargs):
        return {"text": self.texts.pop(0), "language": "de", "segments": []}


def _audio(seconds: float, level: int = 0) -> dict:
    pcm = np.full(int(16000 * seconds), level, dtype=np.int16).tobytes()
    return {"type": "audio", "data": base64.b64encode(pcm).decode("ascii"), "sample_rate": 16000}


def _speech(seconds: float) -> dict:
    return _audio(seconds, level=16384)


def _loud_vad(frame) -> float:
    """Deterministic frame VAD: a loud frame is speech."""
    return 1.0 if np.abs(frame).max() > 0.05 else 0.0


@pytest.fixture
def live_client(monkeypatch):
    """A /ws/live client whose turn detection reads loudness instead of Silero."""
    from resona_engine_server import ws_live

    monkeypatch.setattr(ws_live, "frame_vad_available", lambda: True)
    monkeypatch.setattr(ws_live, "_frame_vad", lambda: _loud_vad)
    with patch("resona_engine_server.auth.config", return_value=None):
        from resona_engine_server.app import app
        yield TestClient(app)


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


TURNS = "endpointing=700&utterance_end_ms=1200&vad_events=true"


def test_turns_speech_silence_speech(monkeypatch, live_client):
    """SpeechStarted, finals inside the turn with speech_final false, the turn's final with
    speech_final true after 700 ms of silence, UtteranceEnd, SpeechStarted again."""
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(
        ["eins zwei drei", "eins zwei drei vier", "eins zwei drei vier", "fünf"]
    ))
    with live_client.websocket_connect(f"/ws/live?language=de&{TURNS}") as ws:
        ws.send_json(_speech(3.2))          # 100 frames of speech
        started = ws.receive_json()
        first = ws.receive_json()            # first window: nothing agreed yet
        ws.send_json(_speech(0.512))         # speech ends at 3.712 s
        second = ws.receive_json()           # local agreement confirms three words
        ws.send_json(_audio(1.0))            # 704 ms of silence end the turn
        turn_end = ws.receive_json()
        ws.send_json(_audio(0.6))            # 1216 ms of silence end the utterance
        utterance_end = ws.receive_json()
        ws.send_json(_speech(0.32))
        restarted = ws.receive_json()
        ws.send_json({"type": "stop"})
        closing = ws.receive_json()
        stopped = ws.receive_json()

    assert started == {"type": "speech_started", "timestamp": 0.0}
    assert first == {"type": "partial", "text": "eins zwei drei", "confirmed": "", "delta": "",
                     "speech_final": False}
    assert second == {"type": "partial", "text": "vier", "confirmed": "eins zwei drei",
                      "delta": "eins zwei drei", "speech_final": False}
    assert turn_end == {"type": "final", "text": "eins zwei drei vier", "delta": "vier",
                        "speech_final": True}
    assert utterance_end == {"type": "utterance_end", "last_word_end": 3.712}
    assert restarted == {"type": "speech_started", "timestamp": 5.312}
    assert closing == {"type": "final", "text": "eins zwei drei vier fünf", "delta": "fünf",
                       "speech_final": True}
    assert stopped == {"type": "stopped"}


def test_finalize_with_turns_still_flushes_and_keeps_the_session_open(monkeypatch, live_client):
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(["eins", "zwei"]))
    with live_client.websocket_connect(f"/ws/live?language=de&{TURNS}") as ws:
        ws.send_json(_speech(0.32))
        started = ws.receive_json()
        ws.send_json({"type": "finalize"})
        first = ws.receive_json()
        ws.send_json(_speech(0.32))
        ws.send_json({"type": "finalize"})
        second = ws.receive_json()
        ws.send_json({"type": "stop"})
        closing = ws.receive_json()

    assert started["type"] == "speech_started"
    # A flush inside the turn does not end it.
    assert first == {"type": "final", "text": "eins", "delta": "eins", "from_finalize": True,
                     "speech_final": False}
    assert second == {"type": "final", "text": "eins zwei", "delta": "zwei", "from_finalize": True,
                      "speech_final": False}
    # The end of the stream ends the open turn.
    assert closing == {"type": "final", "text": "eins zwei", "delta": "", "speech_final": True}


def test_stop_ends_an_open_turn_without_new_words(monkeypatch, live_client):
    """All words confirmed, turn still open: the closing final is empty with speech_final true."""
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(["eins"]))
    with live_client.websocket_connect("/ws/live?language=de&vad_events=true") as ws:
        ws.send_json(_speech(0.32))
        started = ws.receive_json()
        ws.send_json({"type": "finalize"})
        confirmed = ws.receive_json()
        ws.send_json({"type": "stop"})
        closing = ws.receive_json()
        stopped = ws.receive_json()

    assert started["type"] == "speech_started"
    assert confirmed["delta"] == "eins" and confirmed["speech_final"] is False
    assert closing == {"type": "final", "text": "eins", "delta": "", "speech_final": True}
    assert stopped == {"type": "stopped"}


def test_default_endpointing_keeps_a_dip_between_words_in_the_turn(monkeypatch, live_client):
    """Without endpointing, two silent frames (64 ms) between words do not end the turn."""
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(["eins zwei"]))
    with live_client.websocket_connect("/ws/live?language=de&vad_events=true") as ws:
        ws.send_json(_speech(0.32))
        ws.send_json(_audio(1024 / 16000))
        ws.send_json(_speech(0.32))
        ws.send_json({"type": "stop"})
        messages = []
        while not messages or messages[-1]["type"] != "stopped":
            messages.append(ws.receive_json())

    assert messages == [
        {"type": "speech_started", "timestamp": 0.0},
        {"type": "final", "text": "eins zwei", "delta": "eins zwei", "speech_final": True},
        {"type": "stopped"},
    ]


def test_a_failing_frame_vad_closes_with_an_error(monkeypatch, live_client):
    from resona_engine_server import ws_live

    def broken():
        raise RuntimeError("model file missing")

    monkeypatch.setattr(ws_live, "_frame_vad", broken)
    with live_client.websocket_connect("/ws/live?vad_events=true") as ws:
        error = ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
    assert error == {"type": "error", "message": "turn detection unavailable: model file missing"}
    assert excinfo.value.code == 1011


WORD_SECONDS = 0.5


def _word_level(n: int) -> int:
    return 2000 + 100 * n


class _NumberedWordsEngine:
    """Slow windowed engine that hears word ``n`` wherever the audio holds level
    :func:`_word_level` ``(n)``, with word timestamps; silence decodes to nothing."""

    def __init__(self):
        self.calls = []  # loudest sample of each decoded window

    def transcribe(self, audio, **kwargs):
        time.sleep(0.05)
        levels = np.rint(audio * 32768).astype(int)
        self.calls.append(int(np.abs(levels).max()) if len(levels) else 0)
        words = []
        start = 0
        for end in range(1, len(levels) + 1):
            if end == len(levels) or levels[end] != levels[start]:
                if levels[start] >= _word_level(0):
                    n = (levels[start] - 2000) // 100
                    words.append(SimpleNamespace(word=f" w{n}", start=start / 16000, end=end / 16000))
                start = end
        text = "".join(w.word for w in words).strip()
        segments = [SimpleNamespace(words=words)] if words else []
        return {"text": text, "language": "de", "segments": segments}


def _word(n: int) -> dict:
    return _audio(WORD_SECONDS, level=_word_level(n))


def test_long_turn_after_long_silence_keeps_every_word_once(monkeypatch, live_client):
    """35 s of silence after a turn stay out of the buffer: no decode while nobody speaks,
    and the 20 s turn after it comes through word by word, each word once."""
    engine = _NumberedWordsEngine()
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: engine)
    with live_client.websocket_connect("/ws/live?language=de&vad_events=true") as ws:
        for n in range(1, 4):
            ws.send_json(_word(n))
        ws.send_json(_audio(1.0))           # the first turn ends after 300 ms
        for _ in range(34):
            ws.send_json(_audio(1.0))
        for n in range(4, 44):              # 40 words, 20 s, at about 25 × real time
            ws.send_json(_word(n))
            time.sleep(0.02)
        ws.send_json({"type": "stop"})
        messages = []
        while not messages or messages[-1]["type"] != "stopped":
            messages.append(ws.receive_json())

    deltas = " ".join(m["delta"] for m in messages if m["type"] in ("partial", "final") and m["delta"])
    assert deltas.split() == [f"w{n}" for n in range(1, 44)]
    assert messages[-2]["text"] == " ".join(f"w{n}" for n in range(1, 44))
    assert [m["type"] for m in messages].count("speech_started") == 2
    assert all(loudest >= _word_level(0) for loudest in engine.calls)  # never only silence


@pytest.mark.parametrize("endpointing", ["false", "2000"])
def test_utterance_end_follows_the_words_it_ends(monkeypatch, live_client, endpointing):
    """Without a turn end before it, the utterance end flushes its words first."""
    monkeypatch.setattr(lt_mod, "get_transcriber", lambda *a, **k: _ScriptedEngine(["eins"]))
    with live_client.websocket_connect(
        f"/ws/live?language=de&endpointing={endpointing}&utterance_end_ms=1200"
    ) as ws:
        ws.send_json(_speech(0.32))
        ws.send_json(_audio(1.3))
        words = ws.receive_json()
        utterance_end = ws.receive_json()

    assert words == {"type": "final", "text": "eins", "delta": "eins", "speech_final": False}
    assert utterance_end == {"type": "utterance_end", "last_word_end": 0.32}


@pytest.mark.parametrize("param", ["endpointing=soon", "utterance_end_ms=0", "utterance_end_ms=x"])
def test_invalid_turn_values_close_the_session(live_client, param):
    with live_client.websocket_connect(f"/ws/live?{param}") as ws:
        error = ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
    assert error["type"] == "error" and param.split("=")[0] in error["message"]
    assert excinfo.value.code == 1003


def test_turns_without_a_frame_vad_close_the_session(monkeypatch, live_client):
    from resona_engine_server import ws_live

    monkeypatch.setattr(ws_live, "frame_vad_available", lambda: False)
    with live_client.websocket_connect("/ws/live?vad_events=true") as ws:
        error = ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
    assert error["type"] == "error"
    assert excinfo.value.code == 1003
