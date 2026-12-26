"""Tests for the resona-api engine registry."""
import httpx
import respx

from resona_api import engine_registry as reg


@respx.mock
def test_build_catalogue_probes_local_and_lists_cloud(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://eng-a:7001")
    monkeypatch.setenv("OPENAI_API_KEY", "set")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "")  # empty overrides any .env value
    monkeypatch.setenv("ELEVENLABS_API_KEY", "")
    respx.get("http://eng-a:7001/health").mock(
        return_value=httpx.Response(
            200, json={"status": "ok", "engine": "faster-whisper",
                       "models": ["large-v3"]}
        )
    )
    catalogue = reg.build_catalogue()
    by_name = {e.name: e for e in catalogue}

    assert by_name["faster-whisper"].kind == "local"
    assert by_name["faster-whisper"].private is True
    assert by_name["faster-whisper"].available is True
    assert by_name["faster-whisper"].capabilities == ["stt"]
    assert by_name["faster-whisper"].live_finalize is False  # /health predating finalize

    assert by_name["openai"].kind == "cloud"
    assert by_name["openai"].private is False
    assert by_name["openai"].available is True
    assert "tts" in by_name["openai"].capabilities

    assert by_name["deepgram"].available is False


@respx.mock
def test_unreachable_local_is_listed_unavailable(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://dead:7001")
    respx.get("http://dead:7001/health").mock(side_effect=httpx.ConnectError("x"))
    catalogue = reg.build_catalogue()
    local = [e for e in catalogue if e.kind == "local"]
    assert len(local) == 1
    assert local[0].available is False


@respx.mock
def test_duplicate_local_engine_name_is_deduped(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://a:7001,http://b:7001")
    body = {"status": "ok", "engine": "whisper", "models": ["large-v3"]}
    respx.get("http://a:7001/health").mock(return_value=httpx.Response(200, json=body))
    respx.get("http://b:7001/health").mock(return_value=httpx.Response(200, json=body))
    catalogue = reg.build_catalogue()
    local = [e for e in catalogue if e.kind == "local"]
    assert len(local) == 1


@respx.mock
def test_local_engine_reports_live_finalize(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://a:7001")
    body = {"status": "ok", "engine": "whisper", "models": ["large-v3"], "live_finalize": True}
    respx.get("http://a:7001/health").mock(return_value=httpx.Response(200, json=body))
    local = [e for e in reg.build_catalogue() if e.kind == "local"]
    assert local[0].live_finalize is True
    assert local[0].live_turn_events is False  # an engine-server predating turn events


@respx.mock
def test_local_engine_reports_live_turn_events(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://a:7001")
    body = {"status": "ok", "engine": "faster-whisper", "models": ["large-v3"],
            "live_finalize": True, "live_turn_events": True}
    respx.get("http://a:7001/health").mock(return_value=httpx.Response(200, json=body))
    local = [e for e in reg.build_catalogue() if e.kind == "local"]
    assert local[0].live_turn_events is True


def _cat():
    """A fixed catalogue for resolve() tests."""
    return [
        reg.EngineInfo("faster-whisper", "local", ["stt"], True, True, ["large-v3"]),
        reg.EngineInfo("whisper", "local", ["stt"], True, False, []),
        reg.EngineInfo("deepgram", "cloud", ["stt", "tts"], False, True,
                       ["nova-3"], provider="deepgram"),
    ]


def test_resolve_explicit_engine():
    info = reg.resolve("deepgram", "stt", False, catalogue=_cat())
    assert info.name == "deepgram"


def test_resolve_unknown_engine_raises():
    import pytest
    with pytest.raises(reg.EngineNotFoundError):
        reg.resolve("nope", "stt", False, catalogue=_cat())


def test_resolve_unavailable_engine_raises():
    import pytest
    with pytest.raises(reg.EngineUnavailableError):
        reg.resolve("whisper", "stt", False, catalogue=_cat())


def test_resolve_capability_mismatch_raises():
    import pytest
    with pytest.raises(reg.CapabilityError):
        reg.resolve("faster-whisper", "tts", False, catalogue=_cat())


def test_resolve_private_refuses_cloud_engine():
    import pytest
    with pytest.raises(reg.PrivacyViolationError):
        reg.resolve("deepgram", "stt", True, catalogue=_cat())


def test_resolve_default_prefers_local(monkeypatch):
    monkeypatch.delenv("RESONA_DEFAULT_ENGINE", raising=False)
    info = reg.resolve(None, "stt", False, catalogue=_cat())
    assert info.name == "faster-whisper"


def test_resolve_default_honours_env(monkeypatch):
    monkeypatch.setenv("RESONA_DEFAULT_ENGINE", "deepgram")
    info = reg.resolve(None, "stt", False, catalogue=_cat())
    assert info.name == "deepgram"


def test_resolve_preferred_wins_over_env(monkeypatch):
    """An organization's ``live.engine`` ranks before RESONA_DEFAULT_ENGINE."""
    monkeypatch.setenv("RESONA_DEFAULT_ENGINE", "faster-whisper")
    info = reg.resolve(None, "stt", False, catalogue=_cat(), preferred="deepgram")
    assert info.name == "deepgram"


def test_resolve_ineligible_preferred_falls_back(monkeypatch):
    """A preferred engine that is unavailable or not private is skipped, never an error."""
    monkeypatch.delenv("RESONA_DEFAULT_ENGINE", raising=False)
    assert reg.resolve(None, "stt", True, catalogue=_cat(), preferred="deepgram").name == "faster-whisper"
    assert reg.resolve(None, "stt", False, catalogue=_cat(), preferred="whisper").name == "faster-whisper"


def test_resolve_explicit_engine_ignores_preferred():
    assert reg.resolve("faster-whisper", "stt", False, catalogue=_cat(), preferred="deepgram").name == "faster-whisper"


def test_resolve_no_private_engine_for_tts_raises():
    import pytest
    with pytest.raises(reg.NoEngineError):
        reg.resolve(None, "tts", True, catalogue=_cat())


def test_run_tts_cloud_dispatches_to_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "oakey")

    class FakeProvider:
        @staticmethod
        def synthesize(text, *, api_key, model=None, voice=None,
                       response_format="mp3", options=None):
            return {"audio": b"sound", "content_type": "audio/mpeg"}

    monkeypatch.setattr(
        "resona_cloud_tts.registry.get_provider", lambda n: FakeProvider
    )
    info = reg.EngineInfo("openai", "cloud", ["stt", "tts"], False, True,
                          [], provider="openai")
    result = reg.run_tts(info, "hallo")
    assert result["audio"] == b"sound"


def test_catalogue_marks_only_installed_local_tts_engines_available(monkeypatch):
    monkeypatch.setenv("RESONA_ENGINE_URLS", "http://x:7001")
    monkeypatch.setattr("resona_tts_local.registry.installed_engines", lambda: ["piper"])
    import respx
    import httpx
    with respx.mock:
        respx.get("http://x:7001/health").mock(side_effect=httpx.ConnectError("x"))
        by_name = {e.name: e for e in reg.build_catalogue()}
    piper = by_name["piper"]
    assert piper.kind == "local-tts"
    assert piper.capabilities == ["tts"]
    assert piper.private is True
    assert piper.available is True
    # Registered but not installed: known (so a request for it is 503), not available.
    assert by_name["chatterbox"].available is False


def test_private_tts_default_is_piper_when_no_other_local_engine_is_installed(monkeypatch):
    monkeypatch.setattr("resona_tts_local.registry.installed_engines", lambda: ["piper"])
    info = reg.resolve(None, "tts", private=True, catalogue=reg.speech_catalogue())
    assert (info.name, info.kind) == ("piper", "local-tts")


def test_run_tts_local_dispatches_to_engine_and_encodes_the_format(monkeypatch):
    import io

    import numpy as np
    import soundfile as sf
    from resona_tts_local.audio import wav_result

    captured = {}

    class FakeEngine:
        def synthesize(self, text, *, voice=None, language="en", speed=None):
            captured.update(text=text, voice=voice, language=language, speed=speed)
            return wav_result(np.zeros(2400, dtype=np.float32), 24000)

    monkeypatch.setattr(
        "resona_tts_local.registry.get_engine", lambda name: FakeEngine()
    )
    info = reg.EngineInfo("kokoro", "local-tts", ["tts"], True, True, ["Kokoro"])
    result = reg.run_tts(info, "hallo", voice="af_heart", language="de", response_format="mp3", speed=1.5)
    assert set(result) == {"audio", "content_type"}
    assert result["content_type"] == "audio/mpeg"
    assert sf.read(io.BytesIO(result["audio"]))[1] == 24000
    assert captured == {"text": "hallo", "voice": "af_heart", "language": "de", "speed": 1.5}

    # No language: the engine's own default applies (piper: German), not "en".
    captured.clear()

    class NoLanguage:
        def synthesize(self, text, **kwargs):
            captured.update(kwargs)
            return wav_result(np.zeros(10, dtype=np.float32), 24000)

    monkeypatch.setattr("resona_tts_local.registry.get_engine", lambda name: NoLanguage())
    reg.run_tts(info, "hallo", response_format="wav")
    assert "language" not in captured


def test_stream_tts_cloud_streams_through_provider(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "elkey")
    captured = {}

    class FakeProvider:
        @staticmethod
        def synthesize_stream(text, *, api_key, model=None, voice=None,
                              response_format="mp3", options=None):
            captured.update(text=text, api_key=api_key, options=options)
            return {"content_type": "audio/mpeg", "chunks": iter([b"a", b"b"])}

    monkeypatch.setattr("resona_cloud_tts.registry.get_provider", lambda n: FakeProvider)
    info = reg.EngineInfo("elevenlabs", "cloud", ["stt", "tts"], False, True,
                          [], provider="elevenlabs")
    stream = reg.stream_tts(info, "hallo", speed=1.2)
    assert stream["content_type"] == "audio/mpeg"
    assert list(stream["chunks"]) == [b"a", b"b"]
    assert captured == {"text": "hallo", "api_key": "elkey", "options": {"speed": 1.2}}


def test_stream_tts_is_none_for_providers_without_streaming(monkeypatch):
    monkeypatch.setattr("resona_cloud_tts.registry.get_provider",
                        lambda n: (_ for _ in ()).throw(AssertionError("no provider call")))
    info = reg.EngineInfo("openai", "cloud", ["stt", "tts"], False, True,
                          [], provider="openai")
    assert reg.stream_tts(info, "hallo") is None


def test_stream_tts_local_uses_engine_stream(monkeypatch):
    captured = {}

    class StreamingEngine:
        def synthesize_stream(self, text, *, voice=None, language="en"):
            captured.update(text=text, voice=voice, language=language)
            return {"content_type": "audio/wav", "chunks": iter([b"RIFF"])}

    monkeypatch.setattr("resona_tts_local.registry.get_engine", lambda name: StreamingEngine())
    info = reg.EngineInfo("kokoro", "local-tts", ["tts"], True, True, ["Kokoro"])
    stream = reg.stream_tts(info, "hallo", voice="af_heart", language="de", response_format="wav")
    assert list(stream["chunks"]) == [b"RIFF"]
    assert captured == {"text": "hallo", "voice": "af_heart", "language": "de"}


def test_stream_tts_local_is_none_without_engine_stream(monkeypatch):
    class BatchEngine:
        def synthesize(self, text, **kwargs):
            raise AssertionError("stream_tts never synthesizes")

    monkeypatch.setattr("resona_tts_local.registry.get_engine", lambda name: BatchEngine())
    info = reg.EngineInfo("chatterbox", "local-tts", ["tts"], True, True, [])
    assert reg.stream_tts(info, "hallo") is None
