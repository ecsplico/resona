"""Normalized result types shared by every cloud TTS provider."""
from collections.abc import Iterator
from typing import TypedDict


class SpeechResult(TypedDict):
    """Return type for all cloud provider synthesize() functions.

    ``audio`` is the raw encoded audio; ``content_type`` is its MIME type.
    """
    audio: bytes
    content_type: str


class SpeechStream(TypedDict):
    """Return type of ``synthesize_stream()`` (providers in ``STREAMING_PROVIDERS``).

    ``chunks`` yields the encoded audio as the provider sends it; the request
    opens with the first ``next()``, so provider errors surface there.
    """
    content_type: str
    chunks: Iterator[bytes]
