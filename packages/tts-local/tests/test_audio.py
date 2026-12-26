import io
import struct

import numpy as np
import soundfile as sf

from resona_tts_local.audio import (
    STREAM_FORMATS,
    content_type,
    encode,
    encoded_stream,
    to_numpy,
    to_wav_bytes,
    transcode,
    wav_result,
    wav_stream,
)


def test_wav_bytes_roundtrip():
    data = np.linspace(-1.0, 1.0, 2400, dtype=np.float32)
    raw = to_wav_bytes(data, 24000)
    assert raw[:4] == b"RIFF"
    arr, sr = sf.read(io.BytesIO(raw))
    assert sr == 24000
    assert len(arr) == 2400


def test_wav_result_shape():
    result = wav_result(np.zeros(16, dtype=np.float32), 16000)
    assert result["content_type"] == "audio/wav"
    assert result["sample_rate"] == 16000
    assert isinstance(result["audio"], bytes)


def test_wav_stream_sends_header_with_first_chunk_then_pcm_per_chunk():
    produced = []

    def chunks():
        for value in (0.5, -1.5):
            produced.append(value)
            yield np.full(3, value, dtype=np.float32), 16000

    stream = wav_stream(chunks())
    first = next(stream)
    assert produced == [0.5]  # nothing synthesized ahead of the consumer
    header, pcm = first[:44], first[44:]
    riff, riff_size, wave, fmt, fmt_size, pcm_tag, channels, rate, byte_rate, align, bits, data, data_size = (
        struct.unpack("<4sI4s4sIHHIIHH4sI", header))
    assert (riff, wave, fmt, data) == (b"RIFF", b"WAVE", b"fmt ", b"data")
    assert (pcm_tag, channels, rate, byte_rate, align, bits) == (1, 1, 16000, 32000, 2, 16)
    assert riff_size == data_size == 0xFFFFFFFF  # length unknown while streaming
    assert np.frombuffer(pcm, dtype="<i2").tolist() == [16384] * 3
    # Out-of-range samples are clipped, not wrapped.
    assert np.frombuffer(next(stream), dtype="<i2").tolist() == [-32768] * 3
    assert list(stream) == []


def test_wav_stream_pcm_matches_to_wav_bytes():
    sr = 16000
    sine = np.sin(np.linspace(0, 8 * np.pi, 4001, dtype=np.float32))
    samples = np.concatenate([sine, np.array([1.0, -1.0, 0.5, -0.5], dtype=np.float32)])
    whole = to_wav_bytes(samples, sr)
    assert whole[36:40] == b"data"  # soundfile's header is 44 bytes too
    # One chunk and several chunks both encode exactly as the batch path.
    assert b"".join(wav_stream([(samples, sr)]))[44:] == whole[44:]
    assert b"".join(wav_stream((part, sr) for part in np.array_split(samples, 3)))[44:] == whole[44:]


def test_to_numpy_from_list():
    out = to_numpy([0.0, 0.5, 1.0])
    assert out.dtype == np.float32
    assert out.shape == (3,)


def test_to_numpy_detaches_tensor_like():
    class _Tensorish:
        def detach(self):
            return self

        def cpu(self):
            return self

        def numpy(self):
            return np.array([1.0, 2.0], dtype=np.float32)

    out = to_numpy(_Tensorish())
    assert list(out) == [1.0, 2.0]


def _tone(seconds: float, sample_rate: int = 22050) -> np.ndarray:
    t = np.arange(int(seconds * sample_rate), dtype=np.float32) / sample_rate
    return (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


def test_encode_mp3_decodes_to_the_same_audio_length():
    result = encode(_tone(1.0), 22050, "mp3")
    assert result["content_type"] == "audio/mpeg"
    assert result["sample_rate"] == 22050
    decoded, sr = sf.read(io.BytesIO(result["audio"]))
    assert sr == 22050
    assert len(decoded) == 22050


def test_encode_falls_back_to_wav_for_formats_it_cannot_write():
    for fmt in ("wav", "opus", "aac", "pcm"):
        result = encode(_tone(0.1), 22050, fmt)
        assert result["content_type"] == "audio/wav"
        assert result["audio"][:4] == b"RIFF"


def test_transcode_turns_an_engine_wav_into_mp3():
    wav = wav_result(_tone(0.5), 22050)
    mp3 = transcode(wav, "mp3")
    assert mp3["content_type"] == "audio/mpeg"
    assert len(sf.read(io.BytesIO(mp3["audio"]))[0]) == len(_tone(0.5))
    assert transcode(wav, "wav") is wav


def test_mp3_stream_sends_audio_per_chunk_and_decodes_whole():
    produced = []

    def chunks():
        for n in range(3):
            produced.append(n)
            yield _tone(1.0), 22050

    stream = encoded_stream(chunks(), "mp3")
    first = next(stream)
    assert first  # encoded audio of the first chunk ...
    assert produced == [0]  # ... before the engine synthesized the next one
    body = first + b"".join(stream)
    decoded, sr = sf.read(io.BytesIO(body))
    assert sr == 22050
    # Encoder delay and padding stay in a stream (no seek back to a LAME tag).
    assert 3 * 22050 <= len(decoded) <= 3 * 22050 + 4096


def test_stream_formats_and_content_types():
    assert {fmt for fmt in ("wav", "mp3", "flac", "opus") if fmt in STREAM_FORMATS} == {"wav", "mp3"}
    assert content_type("mp3") == "audio/mpeg"
    assert content_type("flac") == "audio/flac"
    assert content_type("opus") == "audio/wav"
