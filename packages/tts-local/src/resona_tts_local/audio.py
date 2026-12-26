"""Audio encoding helpers shared by the local TTS engines."""
import io
import struct
from collections.abc import Iterable, Iterator

import numpy as np

from .types import SpeechResult

# RIFF and data sizes of a WAV whose length is unknown while it is written.
_STREAMING_SIZE = 0xFFFFFFFF

# OpenAI ``response_format`` -> (libsndfile format, subtype, MIME type). Formats
# libsndfile cannot write at the engines' rates (opus, aac, pcm) fall back to WAV.
_ENCODINGS = {
    "wav": ("WAV", "PCM_16", "audio/wav"),
    "mp3": ("MP3", "MPEG_LAYER_III", "audio/mpeg"),
    "flac": ("FLAC", "PCM_16", "audio/flac"),
}
# Formats :func:`encoded_stream` sends while the engine synthesizes. FLAC writes
# its stream header last, so it is only produced whole.
STREAM_FORMATS = frozenset({"wav", "mp3"})
# Constant bitrate: a streamed MP3 carries no LAME/Xing header (it is rewritten
# at the start on close), and decoders size a VBR stream without it wrongly.
_MP3_OPTIONS = {"bitrate_mode": "CONSTANT", "compression_level": 0.5}


def output_format(response_format: str | None) -> str:
    """The format actually produced for ``response_format``: itself, or ``wav``."""
    return response_format if response_format in _ENCODINGS else "wav"


def content_type(response_format: str | None) -> str:
    """MIME type of the audio produced for ``response_format``."""
    return _ENCODINGS[output_format(response_format)][2]


def _mono(samples: np.ndarray) -> np.ndarray:
    return np.asarray(samples, dtype=np.float32).reshape(-1)


def _options(fmt: str) -> dict:
    return _MP3_OPTIONS if fmt == "mp3" else {}


def encode(samples: np.ndarray, sample_rate: int, response_format: str | None = "wav") -> SpeechResult:
    """Encode a float waveform as ``response_format`` (see :func:`output_format`)."""
    fmt = output_format(response_format)
    if fmt == "wav":
        return wav_result(samples, sample_rate)
    import soundfile as sf

    container, subtype, mime = _ENCODINGS[fmt]
    buf = io.BytesIO()
    sf.write(buf, _mono(samples), int(sample_rate), format=container, subtype=subtype, **_options(fmt))
    return SpeechResult(audio=buf.getvalue(), content_type=mime, sample_rate=int(sample_rate))


def transcode(result: SpeechResult, response_format: str | None) -> SpeechResult:
    """Re-encode an engine's WAV :class:`SpeechResult` as ``response_format``."""
    if content_type(response_format) == result["content_type"]:
        return result
    import soundfile as sf

    samples, sample_rate = sf.read(io.BytesIO(result["audio"]), dtype="float32")
    return encode(samples, sample_rate, response_format)


class _Sink:
    """Write-only file for libsndfile that hands out what was appended since the last
    :meth:`take`. Rewrites of bytes already taken (a header patched on close) are dropped."""

    def __init__(self) -> None:
        self._pending = bytearray()
        self._taken = 0  # bytes handed out
        self._pos = 0
        self._size = 0

    def write(self, data) -> int:
        data = bytes(data)
        skip = max(0, self._taken - self._pos)
        if skip < len(data):
            start = self._pos + skip - self._taken
            self._pending[start:start + len(data) - skip] = data[skip:]
        self._pos += len(data)
        self._size = max(self._size, self._pos)
        return len(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self._pos, 2: self._size}[whence]
        self._pos = base + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        return b""

    def take(self) -> bytes:
        data = bytes(self._pending)
        self._taken += len(data)
        self._pending.clear()
        return data


def encoded_stream(chunks: Iterable[tuple[np.ndarray, int]], response_format: str | None) -> Iterator[bytes]:
    """Encode ``(float waveform, sample_rate)`` chunks as one streaming file of
    ``response_format`` (a :data:`STREAM_FORMATS` member, else WAV), sending the
    audio of every chunk as soon as the engine yields it."""
    fmt = output_format(response_format)
    if fmt not in STREAM_FORMATS:
        raise ValueError(f"{fmt} cannot be streamed")
    if fmt == "wav":
        yield from wav_stream(chunks)
        return
    import soundfile as sf

    container, subtype, _ = _ENCODINGS[fmt]
    sink = _Sink()
    out = None
    try:
        for samples, sample_rate in chunks:
            if out is None:
                out = sf.SoundFile(sink, "w", int(sample_rate), 1, format=container, subtype=subtype,
                                   **_options(fmt))
            out.write(_mono(samples))
            data = sink.take()
            if data:
                yield data
    finally:
        if out is not None:
            out.close()
    tail = sink.take()
    if tail:
        yield tail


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
