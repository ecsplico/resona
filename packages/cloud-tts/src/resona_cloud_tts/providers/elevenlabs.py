"""ElevenLabs provider — JSON POST to /v1/text-to-speech/{voice_id}[/stream]."""
import logging
from collections.abc import Iterator

import httpx

from ..errors import CloudTTSError, ProviderHTTPError
from ..registry import CONTENT_TYPES, DEFAULT_MODELS, DEFAULT_VOICES
from ..types import SpeechResult, SpeechStream

log = logging.getLogger(__name__)

_BASE = "https://api.elevenlabs.io/v1/text-to-speech"
_TIMEOUT = 600.0
_OPTION_KEYS = {"stability", "similarity_boost", "style"}

# ElevenLabs only supports a subset of formats; map to its output_format ids.
_OUTPUT_FORMATS = {
    "mp3": "mp3_44100_128",
    "opus": "opus_48000_128",
}


def _filter_options(options: dict | None) -> dict:
    """Keep only whitelisted voice_settings keys; warn and drop the rest."""
    if not options:
        return {}
    kept: dict = {}
    for key, value in options.items():
        if key in _OPTION_KEYS:
            kept[key] = value
        else:
            log.warning("elevenlabs: dropping unknown option '%s'", key)
    return kept


def _request(
    text: str,
    *,
    api_key: str,
    model: str | None,
    voice: str | None,
    response_format: str,
    options: dict | None,
) -> dict:
    """Keyword arguments of the ElevenLabs request (path without ``/stream``)."""
    if response_format not in _OUTPUT_FORMATS:
        raise CloudTTSError(
            f"elevenlabs: unsupported response_format '{response_format}' "
            f"(supported: {sorted(_OUTPUT_FORMATS)})"
        )

    voice_id = voice or DEFAULT_VOICES["elevenlabs"]
    body: dict = {
        "text": text,
        "model_id": model or DEFAULT_MODELS["elevenlabs"],
    }
    voice_settings = _filter_options(options)
    if voice_settings:
        body["voice_settings"] = voice_settings
    return {
        "url": f"{_BASE}/{voice_id}",
        "headers": {"xi-api-key": api_key},
        "params": {"output_format": _OUTPUT_FORMATS[response_format]},
        "json": body,
        "timeout": _TIMEOUT,
    }


def synthesize(
    text: str,
    *,
    api_key: str,
    model: str | None = None,
    voice: str | None = None,
    response_format: str = "mp3",
    options: dict | None = None,
) -> SpeechResult:
    """Synthesize ``text`` to speech via the ElevenLabs text-to-speech API."""
    resp = httpx.post(**_request(
        text, api_key=api_key, model=model, voice=voice,
        response_format=response_format, options=options,
    ))
    if resp.status_code >= 300:
        raise ProviderHTTPError("elevenlabs", resp.status_code, resp.text)

    return SpeechResult(
        audio=resp.content,
        content_type=CONTENT_TYPES[response_format],
    )


def synthesize_stream(
    text: str,
    *,
    api_key: str,
    model: str | None = None,
    voice: str | None = None,
    response_format: str = "mp3",
    options: dict | None = None,
) -> SpeechStream:
    """Stream ``text`` as speech from the ElevenLabs streaming endpoint.

    Argument errors raise here; the request opens with the first chunk, so a
    provider error (``ProviderHTTPError``) raises from the first ``next()``.
    """
    request = _request(
        text, api_key=api_key, model=model, voice=voice,
        response_format=response_format, options=options,
    )
    request["url"] += "/stream"
    return SpeechStream(
        content_type=CONTENT_TYPES[response_format],
        chunks=_stream_chunks(request),
    )


def _stream_chunks(request: dict) -> Iterator[bytes]:
    with httpx.stream("POST", **request) as resp:
        if resp.status_code >= 300:
            resp.read()
            raise ProviderHTTPError("elevenlabs", resp.status_code, resp.text)
        yield from resp.iter_bytes()
