import sys

import pytest

from resona_tts_local import registry
from resona_tts_local.errors import EngineUnavailableError


def test_synthesize_returns_wav(fake_piper):
    result = registry.get_engine("piper").synthesize("hallo", language="de")
    assert result["content_type"] == "audio/wav"
    assert result["sample_rate"] == 22050
    assert result["audio"][:4] == b"RIFF"


def test_synthesize_array_concatenates_chunks(fake_piper):
    samples, sr = registry.get_engine("piper").synthesize_array("hi", language="de")
    assert sr == 22050
    assert len(samples) == 1200  # two 600-sample chunks
    assert samples.dtype.name == "float32"


def test_synthesize_stream_yields_wav_per_piper_chunk(fake_piper):
    stream = registry.get_engine("piper").synthesize_stream("hallo", language="de")
    assert stream["content_type"] == "audio/wav"
    first, second = list(stream["chunks"])
    assert first[:4] == b"RIFF"
    assert int.from_bytes(first[24:28], "little") == 22050
    assert len(first) == 44 + 600 * 2
    assert len(second) == 600 * 2


def test_language_maps_to_voice(fake_piper):
    registry.get_engine("piper").synthesize("x", language="en")
    voice, _ = fake_piper["downloaded"][-1] if fake_piper["downloaded"] else (None, None)
    # en pre-seeded? No — download happens, voice id is the english default.
    assert fake_piper["voice_cls"].loaded_from.endswith("en_US-lessac-medium.onnx")


def test_unknown_language_falls_back_to_german(fake_piper):
    registry.get_engine("piper").synthesize("x", language="xx")
    assert fake_piper["voice_cls"].loaded_from.endswith("de_DE-thorsten-medium.onnx")


def test_explicit_voice_overrides_language(fake_piper):
    registry.get_engine("piper").synthesize(
        "x", language="en", voice="de_DE-kerstin-low"
    )
    assert fake_piper["voice_cls"].loaded_from.endswith("de_DE-kerstin-low.onnx")


def test_text_without_punctuation_reaches_piper_in_bounded_pieces(fake_piper):
    from resona_tts_local.engines.piper import MAX_PIECE_CHARS

    text = " ".join(f"wort{i}" for i in range(700))[:4000]  # no sentence end at all
    engine = registry.get_engine("piper")
    engine.synthesize(text, language="de")
    texts = engine._voices["de_DE-thorsten-medium"].texts
    assert len(texts) > 1
    assert all(0 < len(t) <= MAX_PIECE_CHARS for t in texts)
    assert " ".join(texts).split() == text.split()  # cut at spaces, no word lost or split


def test_long_sentence_is_cut_at_a_comma_and_short_text_stays_one_piper_call(fake_piper):
    from resona_tts_local.engines.piper import MAX_PIECE_CHARS

    clause = "und dann ging es weiter " * 5
    long_sentence = ", ".join([clause.strip()] * 8) + "."
    engine = registry.get_engine("piper")
    engine.synthesize(long_sentence, language="de")
    texts = engine._voices["de_DE-thorsten-medium"].texts
    assert all(len(t) <= MAX_PIECE_CHARS for t in texts)
    assert all(t.endswith(",") for t in texts[:-1])

    texts.clear()
    engine.synthesize("Erster Satz. Zweiter Satz!\nDritter Satz?", language="de")
    assert texts == ["Erster Satz. Zweiter Satz! Dritter Satz?"]


def test_speed_maps_to_inverse_length_scale(fake_piper):
    engine = registry.get_engine("piper")
    engine.synthesize("x", language="de", speed=2.0)
    voice = engine._voices["de_DE-thorsten-medium"]
    assert abs(voice.last_config.length_scale - 0.5) < 1e-6


def test_missing_voice_download_failure_raises(fake_piper, monkeypatch):
    # download_voice raises (offline) and no .onnx pre-exists → clear error.
    def boom(voice, download_dir, force_redownload=False):
        raise RuntimeError("offline")

    sys.modules["piper.download_voices"].download_voice = boom
    with pytest.raises(EngineUnavailableError) as exc:
        registry.get_engine("piper").synthesize("x", language="fr")
    assert "python -m piper.download_voices" in str(exc.value)


def test_missing_native_lib_raises_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "piper", None)
    with pytest.raises(EngineUnavailableError):
        registry.get_engine("piper").synthesize("hi")


def test_downloads_off_reports_a_missing_voice_without_fetching_or_creating_dirs(
    fake_piper, monkeypatch, tmp_path,
):
    voices = tmp_path / "baked"  # does not exist: a read-only image must not need mkdir
    monkeypatch.setenv("PIPER_VOICES_DIR", str(voices))
    monkeypatch.setenv("PIPER_DOWNLOAD_VOICES", "false")
    with pytest.raises(EngineUnavailableError) as exc:
        registry.get_engine("piper").synthesize("x", language="fr")
    assert "fr_FR-siwis-medium" in str(exc.value)
    assert "PIPER_DOWNLOAD_VOICES" in str(exc.value)
    assert fake_piper["downloaded"] == []
    assert not voices.exists()


def test_downloads_off_uses_a_present_voice(fake_piper, monkeypatch):
    (fake_piper["dir"] / "de_DE-thorsten-medium.onnx").write_bytes(b"onnx")
    monkeypatch.setenv("PIPER_DOWNLOAD_VOICES", "false")
    result = registry.get_engine("piper").synthesize("hallo", language="de")
    assert result["audio"][:4] == b"RIFF"
    assert fake_piper["downloaded"] == []
