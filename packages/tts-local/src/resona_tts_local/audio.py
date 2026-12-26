"""Audio encoding helpers shared by the local TTS engines."""
import io
import struct
from collections.abc import Iterable, Iterator

import numpy as np

from .types import SpeechResult

# RIFF and data sizes of a WAV whose length is unknown while it is written.
_STREAMING_SIZE = 0xFFFFFFFF


def to_wav_bytes(samples: np.ndarray, sample_rate: int) -> bytes:
    """Encode a float waveform to 16-bit PCM WAV bytes."""
    import soundfile as sf

    samples = np.asarray(samples, dtype=np.float32).squeeze()
    if samples.ndim == 0:
        samples = samples.reshape(1)
    buf = io.BytesIO()
    sf.write(buf, samples, int(sample_rate), format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _pcm16(samples: np.ndarray, sample_rate: int) -> bytes:
    """Headerless little-endian 16-bit PCM, converted by libsndfile exactly as
    :func:`to_wav_bytes` converts (scaling, rounding, clipping)."""
    import soundfile as sf

    buf = io.BytesIO()
    sf.write(buf, np.asarray(samples, dtype=np.float32).reshape(-1), int(sample_rate),
             format="RAW", subtype="PCM_16", endian="LITTLE")
    return buf.getvalue()


def wav_stream(chunks: Iterable[tuple[np.ndarray, int]]) -> Iterator[bytes]:
    """Encode ``(float waveform, sample_rate)`` chunks as one streaming mono WAV.

    The 16-bit PCM header goes out with the first chunk, its sizes set to
    ``0xFFFFFFFF`` (length unknown); every chunk is encoded as soon as the
    engine yields it, with the same sample conversion as :func:`to_wav_bytes`.
    """
    header_sent = False
    for samples, sample_rate in chunks:
        pcm = _pcm16(samples, sample_rate)
        if not header_sent:
            header_sent = True
            rate = int(sample_rate)
            pcm = struct.pack(
                "<4sI4s4sIHHIIHH4sI",
                b"RIFF", _STREAMING_SIZE, b"WAVE",
                b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16,
                b"data", _STREAMING_SIZE,
            ) + pcm
        yield pcm


def to_numpy(audio) -> np.ndarray:
    """Coerce a torch.Tensor / MLX array / list to a float32 numpy array."""
    detach = getattr(audio, "detach", None)
    if callable(detach):  # torch.Tensor
        audio = detach().cpu().numpy()
    return np.asarray(audio, dtype=np.float32).squeeze()


def wav_result(samples: np.ndarray, sample_rate: int) -> SpeechResult:
    """Build a :class:`SpeechResult` (WAV) from a waveform + rate."""
    return SpeechResult(
        audio=to_wav_bytes(samples, sample_rate),
        content_type="audio/wav",
        sample_rate=int(sample_rate),
    )
