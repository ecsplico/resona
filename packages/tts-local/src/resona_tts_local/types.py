"""Normalized result types shared by every local TTS engine."""
from collections.abc import Iterator
from typing import TypedDict


class SpeechResult(TypedDict):
    """Return type for every local engine's ``synthesize()``.

    ``audio`` is encoded audio bytes (WAV/PCM_16 by default); ``content_type``
    is its MIME type; ``sample_rate`` is the native rate of the audio so callers
    can resample if needed. Shape-compatible with
    ``resona_cloud_tts.types.SpeechResult`` (plus ``sample_rate``).
    """

    audio: bytes
    content_type: str
    sample_rate: int


class SpeechStream(TypedDict):
    """Return type of the optional ``synthesize_stream()``.

    ``chunks`` yields the encoded audio as the engine produces it (a streaming
    WAV, see :func:`resona_tts_local.audio.wav_stream`); synthesis starts with
    the first ``next()``. Shape-compatible with
    ``resona_cloud_tts.types.SpeechStream``.
    """

    content_type: str
    chunks: Iterator[bytes]
