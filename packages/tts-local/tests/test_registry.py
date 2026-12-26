import sys

import pytest

from resona_tts_local import registry
from resona_tts_local.errors import EngineUnavailableError, UnknownEngineError


def test_engines_registered():
    names = registry.ENGINES
    for expected in (
        "kokoro", "chatterbox", "chatterbox-turbo", "qwen", "qwen-custom-voice",
        "piper",
    ):
        assert expected in names


def test_recommended_is_kokoro():
    assert registry.recommended_engine() == "kokoro"


def test_recommended_offline_is_piper():
    assert registry.recommended_offline_engine() == "piper"


def test_piper_is_torch_free_in_info():
    assert registry.ENGINE_INFO["piper"]["torch_free"] is True


def test_every_engine_has_info():
    for name in registry.ENGINES:
        info = registry.ENGINE_INFO[name]
        assert info["languages"]
        assert "cloning" in info


def test_unknown_engine_raises():
    with pytest.raises(UnknownEngineError):
        registry.get_engine("does-not-exist")


def test_missing_native_lib_raises_unavailable(monkeypatch):
    # Force the native lib import to fail (a None entry in sys.modules makes
    # importlib raise ImportError) so the test is deterministic whether or not
    # chatterbox-tts happens to be installed in the dev env → clear, actionable
    # error instead of an attempt to load real weights.
    monkeypatch.setitem(sys.modules, "chatterbox", None)
    monkeypatch.setitem(sys.modules, "chatterbox.mtl_tts", None)
    with pytest.raises(EngineUnavailableError):
        registry.get_engine("chatterbox").synthesize("hi")


def test_get_engine_memoizes(fake_kokoro):
    a = registry.get_engine("kokoro")
    b = registry.get_engine("kokoro")
    assert a is b


def test_installed_engines_lists_only_engines_whose_library_is_present(monkeypatch, fake_piper):
    for module in ("kokoro", "chatterbox", "qwen_tts", "mlx_audio"):
        monkeypatch.setitem(sys.modules, module, None)
    assert registry.installed_engines() == ["piper"]


def test_installed_engines_is_a_subset_of_the_registered_ones():
    assert set(registry.installed_engines()) <= registry.ENGINES


def test_synthesize_encodes_the_requested_format(fake_piper):
    result = registry.synthesize("piper", "hallo", response_format="mp3", language="de")
    assert result["content_type"] == "audio/mpeg"
    assert result["audio"][:4] != b"RIFF"


def test_synthesize_stream_mp3_encodes_engine_chunks(fake_piper):
    stream = registry.synthesize_stream("piper", "hallo", response_format="mp3", language="de")
    assert stream["content_type"] == "audio/mpeg"
    assert b"".join(stream["chunks"])


def test_synthesize_stream_wav_is_the_engine_stream(fake_piper):
    stream = registry.synthesize_stream("piper", "hallo", response_format="wav", language="de")
    assert stream["content_type"] == "audio/wav"
    assert next(stream["chunks"])[:4] == b"RIFF"


def test_synthesize_stream_is_none_for_formats_it_cannot_stream(fake_piper):
    assert registry.synthesize_stream("piper", "hallo", response_format="flac", language="de") is None


def test_synthesize_stream_is_none_for_engines_without_chunks(fake_chatterbox):
    assert registry.synthesize_stream("chatterbox", "hi", response_format="mp3") is None
