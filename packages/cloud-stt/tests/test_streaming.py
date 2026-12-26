"""Tests for live streaming sessions (Deepgram / ElevenLabs) and the dispatcher.

The provider WebSocket is faked via ``websockets.connect``; async coroutines are
driven with ``asyncio.run`` so no pytest-asyncio plugin is required.
"""
import asyncio
import base64
import json

import pytest

from resona_cloud_stt.streaming import open_stream, supports_streaming


class _FakeProviderWS:
    """Fake websockets client: records sends, async-iterates scripted messages."""

    def __init__(self, incoming=()):
        self.sent = []
        self._incoming = list(incoming)
        self.closed = False

    async def send(self, msg):
        self.sent.append(msg)

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for msg in self._incoming:
            yield msg


async def _collect(session):
    return [(t.text, t.is_final) async for t in session]


# ── Dispatcher ───────────────────────────────────────────────────────

def test_supports_streaming():
    assert supports_streaming("deepgram")
    assert supports_streaming("elevenlabs")
    assert not supports_streaming("openai")


def test_open_stream_rejects_non_streaming():
    with pytest.raises(ValueError):
        asyncio.run(open_stream("openai", api_key="k"))


# ── Deepgram ─────────────────────────────────────────────────────────

def test_deepgram_open_stream_url_and_headers(monkeypatch):
    import resona_cloud_stt.providers.deepgram as dg
    ws = _FakeProviderWS()
    captured = {}

    async def fake_connect(url, **kw):
        captured["url"] = url
        captured["kw"] = kw
        return ws

    monkeypatch.setattr("websockets.connect", fake_connect)
    asyncio.run(dg.open_stream(
        api_key="k", model="nova-3", language="de",
        sample_rate=16000, interim_results=True,
    ))
    assert captured["url"].startswith("wss://api.deepgram.com/v1/listen?")
    assert "encoding=linear16" in captured["url"]
    assert "sample_rate=16000" in captured["url"]
    assert "interim_results=true" in captured["url"]
    assert "language=de" in captured["url"]
    assert captured["kw"]["additional_headers"]["Authorization"] == "Token k"


def test_deepgram_results_parsing():
    ws = _FakeProviderWS([
        json.dumps({"type": "Metadata"}),
        json.dumps({"type": "Results", "is_final": False,
                    "channel": {"alternatives": [{"transcript": "guten"}]}}),
        json.dumps({"type": "Results", "is_final": True,
                    "channel": {"alternatives": [{"transcript": "guten tag"}]}}),
    ])
    from resona_cloud_stt.providers.deepgram import _DeepgramStream
    out = asyncio.run(_collect(_DeepgramStream(ws)))
    assert out == [("guten", False), ("guten tag", True)]


def test_deepgram_send_audio_and_finish():
    from resona_cloud_stt.providers.deepgram import _DeepgramStream
    ws = _FakeProviderWS()
    s = _DeepgramStream(ws)
    asyncio.run(s.send_audio(b"\x00\x01"))
    assert ws.sent == [b"\x00\x01"]              # raw binary frame
    asyncio.run(s.finish())
    assert json.loads(ws.sent[-1]) == {"type": "CloseStream"}


# ── ElevenLabs ───────────────────────────────────────────────────────

def test_elevenlabs_open_stream_url_and_headers(monkeypatch):
    import resona_cloud_stt.providers.elevenlabs as el
    ws = _FakeProviderWS()
    captured = {}

    async def fake_connect(url, **kw):
        captured["url"] = url
        captured["kw"] = kw
        return ws

    monkeypatch.setattr("websockets.connect", fake_connect)
    asyncio.run(el.open_stream(api_key="k", model="scribe_v1", language="de", sample_rate=16000))
    assert captured["url"].startswith("wss://api.elevenlabs.io/v1/speech-to-text/realtime?")
    assert "audio_format=pcm_16000" in captured["url"]
    assert "commit_strategy=vad" in captured["url"]
    assert "language_code=de" in captured["url"]
    assert captured["kw"]["additional_headers"]["xi-api-key"] == "k"


def test_elevenlabs_audio_format_mapping():
    from resona_cloud_stt.providers.elevenlabs import _audio_format
    assert _audio_format(16000) == "pcm_16000"
    assert _audio_format(44100) == "pcm_44100"
    assert _audio_format(12345) == "pcm_16000"  # unsupported → default


def test_elevenlabs_transcript_parsing():
    from resona_cloud_stt.providers.elevenlabs import _ElevenLabsStream
    ws = _FakeProviderWS([
        json.dumps({"message_type": "session_started", "session_id": "x"}),
        json.dumps({"message_type": "partial_transcript", "text": "guten"}),
        json.dumps({"message_type": "committed_transcript", "text": "guten tag"}),
    ])
    out = asyncio.run(_collect(_ElevenLabsStream(ws, sample_rate=16000)))
    assert out == [("guten", False), ("guten tag", True)]


def test_elevenlabs_send_audio_and_commit():
    from resona_cloud_stt.providers.elevenlabs import _ElevenLabsStream
    ws = _FakeProviderWS()
    s = _ElevenLabsStream(ws, sample_rate=16000)
    asyncio.run(s.send_audio(b"\x00\x01\x02\x03"))
    chunk = json.loads(ws.sent[0])
    assert chunk["message_type"] == "input_audio_chunk"
    assert chunk["commit"] is False
    assert base64.b64decode(chunk["audio_base_64"]) == b"\x00\x01\x02\x03"
    asyncio.run(s.finish())
    assert json.loads(ws.sent[-1])["commit"] is True


def test_deepgram_finalize_and_keep_alive_frames():
    from resona_cloud_stt.providers.deepgram import _DeepgramStream
    ws = _FakeProviderWS()
    s = _DeepgramStream(ws)
    asyncio.run(s.finalize())
    asyncio.run(s.keep_alive())
    assert [json.loads(m) for m in ws.sent] == [{"type": "Finalize"}, {"type": "KeepAlive"}]


def test_deepgram_marks_the_finalize_result():
    from resona_cloud_stt.providers.deepgram import _DeepgramStream
    ws = _FakeProviderWS([
        json.dumps({"type": "Results", "is_final": True,
                    "channel": {"alternatives": [{"transcript": "guten"}]}}),
        json.dumps({"type": "Results", "is_final": True, "from_finalize": True,
                    "channel": {"alternatives": [{"transcript": "tag"}]}}),
    ])
    out = asyncio.run(_collect_finalize(_DeepgramStream(ws)))
    assert out == [("guten", False), ("tag", True)]


async def _collect_finalize(session):
    return [(t.text, t.from_finalize) async for t in session]


def test_elevenlabs_finalize_commits_and_marks_the_next_commit():
    from resona_cloud_stt.providers.elevenlabs import _ElevenLabsStream
    ws = _FakeProviderWS([
        json.dumps({"message_type": "committed_transcript", "text": "vad commit"}),
        json.dumps({"message_type": "partial_transcript", "text": "gut"}),
        json.dumps({"message_type": "committed_transcript", "text": "guten tag"}),
        json.dumps({"message_type": "committed_transcript", "text": "danach"}),
    ])
    s = _ElevenLabsStream(ws, sample_rate=16000)

    async def run():
        out = []
        async for t in s:
            out.append((t.text, t.from_finalize))
            if t.text == "vad commit":
                await s.finalize()  # the client finalizes after the first VAD commit
        return out

    assert asyncio.run(run()) == [
        ("vad commit", False), ("gut", False), ("guten tag", True), ("danach", False),
    ]
    commit = json.loads(ws.sent[0])
    assert commit["commit"] is True and commit["audio_base_64"] == ""


def test_elevenlabs_keep_alive_sends_silence():
    from resona_cloud_stt.providers.elevenlabs import _ElevenLabsStream
    ws = _FakeProviderWS()
    asyncio.run(_ElevenLabsStream(ws, sample_rate=16000).keep_alive())
    chunk = json.loads(ws.sent[0])
    assert chunk["commit"] is False
    assert base64.b64decode(chunk["audio_base_64"]) == b"\x00\x00" * 1600  # 100 ms at 16 kHz


# ── Keyterms ─────────────────────────────────────────────────────────

def _capture_connect(monkeypatch):
    captured = {}

    async def fake_connect(url, **kw):
        captured["url"] = url
        return _FakeProviderWS()

    monkeypatch.setattr("websockets.connect", fake_connect)
    return captured


def _query(url: str) -> dict[str, list[str]]:
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(url).query)


def test_dispatcher_passes_keyterms_to_deepgram_stream(monkeypatch):
    captured = _capture_connect(monkeypatch)
    asyncio.run(open_stream("deepgram", api_key="k", model="nova-3", keyterms=["Monic", "Quetiapin", "monic"]))
    query = _query(captured["url"])
    assert query["keyterm"] == ["Monic", "Quetiapin"]
    assert "keywords" not in query


def test_deepgram_stream_uses_keywords_for_nova_2(monkeypatch):
    import resona_cloud_stt.providers.deepgram as dg
    captured = _capture_connect(monkeypatch)
    asyncio.run(dg.open_stream(api_key="k", model="nova-2", keyterms=["Quetiapin"]))
    query = _query(captured["url"])
    assert query["keywords"] == ["Quetiapin"]
    assert "keyterm" not in query


def test_elevenlabs_stream_sends_keyterms_query_params_within_1000_chars(monkeypatch):
    import resona_cloud_stt.providers.elevenlabs as el
    captured = _capture_connect(monkeypatch)
    terms = [f"{i:02d}" + "x" * 48 for i in range(30)]  # 50 chars each
    asyncio.run(el.open_stream(api_key="k", model="scribe_v2_realtime", keyterms=terms))
    assert _query(captured["url"])["keyterms"] == terms[:20]


def test_elevenlabs_stream_without_keyterms_has_none(monkeypatch):
    import resona_cloud_stt.providers.elevenlabs as el
    captured = _capture_connect(monkeypatch)
    asyncio.run(el.open_stream(api_key="k", model="scribe_v2_realtime"))
    assert "keyterms" not in _query(captured["url"])


# ── Turn detection (Deepgram endpointing / UtteranceEnd / SpeechStarted) ──────

def test_turn_events_only_for_deepgram():
    from resona_cloud_stt.streaming import supports_turn_events

    assert supports_turn_events("deepgram")
    assert not supports_turn_events("elevenlabs")
    assert not supports_turn_events("openai")


def test_deepgram_stream_passes_turn_detection_options(monkeypatch):
    captured = _capture_connect(monkeypatch)
    asyncio.run(open_stream("deepgram", api_key="k", model="nova-3", interim_results=True, options={
        "endpointing": 700, "utterance_end_ms": 1200, "vad_events": True, "smart_format": True,
    }))
    query = _query(captured["url"])
    assert query["endpointing"] == ["700"]
    assert query["utterance_end_ms"] == ["1200"]
    assert query["vad_events"] == ["true"]
    assert query["smart_format"] == ["true"]
    assert query["interim_results"] == ["true"]


def test_deepgram_stream_endpointing_false(monkeypatch):
    captured = _capture_connect(monkeypatch)
    asyncio.run(open_stream("deepgram", api_key="k", options={"endpointing": False}))
    assert _query(captured["url"])["endpointing"] == ["false"]


def test_deepgram_stream_without_turn_options_sends_none(monkeypatch):
    captured = _capture_connect(monkeypatch)
    asyncio.run(open_stream("deepgram", api_key="k"))
    query = _query(captured["url"])
    assert not {"endpointing", "utterance_end_ms", "vad_events", "smart_format"} & query.keys()


def test_deepgram_stream_yields_speech_final_and_turn_events():
    from resona_cloud_stt.providers.deepgram import _DeepgramStream
    from resona_cloud_stt.streaming import StreamEvent, StreamTranscript

    started = {"type": "SpeechStarted", "channel": [0], "timestamp": 0.5}
    ended = {"type": "UtteranceEnd", "channel": [0, 1], "last_word_end": 2.1}

    def results(text, is_final, speech_final):
        return {"type": "Results", "is_final": is_final, "speech_final": speech_final,
                "channel": {"alternatives": [{"transcript": text}]}}

    ws = _FakeProviderWS([
        json.dumps(started),
        json.dumps(results("guten", True, False)),
        json.dumps(results("tag", True, True)),
        json.dumps(ended),
        json.dumps({"type": "Metadata"}),
    ])

    async def collect():
        return [item async for item in _DeepgramStream(ws)]

    assert asyncio.run(collect()) == [
        StreamEvent("SpeechStarted", started),
        StreamTranscript("guten", True, speech_final=False),
        StreamTranscript("tag", True, speech_final=True),
        StreamEvent("UtteranceEnd", ended),
    ]
