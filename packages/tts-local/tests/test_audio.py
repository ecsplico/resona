import io
import struct

import numpy as np
import soundfile as sf

from resona_tts_local.audio import to_numpy, to_wav_bytes, wav_result, wav_stream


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
