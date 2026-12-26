"""Live (WebSocket) streaming STT — normalized provider sessions.

Batch transcription POSTs a whole file (``providers/*.transcribe``); this module
adds the realtime path. :func:`open_stream` returns a provider session that:

* ``await session.send_audio(pcm_bytes)`` — push 16-bit little-endian PCM,
* ``await session.finish()`` — signal end-of-audio (flush/commit upstream),
* ``await session.finalize()`` — flush the audio sent so far into a final
  transcript marked ``from_finalize``; the stream stays open,
* ``await session.keep_alive()`` — keep the stream open through a pause
  without audio (the provider's idle timeout),
* ``async for t in session`` — yield :class:`StreamTranscript` updates and, for
  providers in :data:`TURN_EVENT_PROVIDERS`, :class:`StreamEvent` turn events,
* ``await session.close()`` — tear down the connection.

Providers normalize their wire shapes to ``StreamTranscript`` so callers (the
resona-api ``WS /v1/listen`` bridge) stay provider-agnostic. OpenAI's realtime
API is not wired, so only Deepgram and ElevenLabs are streaming-capable.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from .registry import get_provider

log = logging.getLogger(__name__)

STREAMING_PROVIDERS: set[str] = {"deepgram", "elevenlabs"}
# Providers whose stream reports turns: the provider's ``speech_final`` on finals and
# ``SpeechStarted`` / ``UtteranceEnd`` events (when opened with ``vad_events`` /
# ``utterance_end_ms`` in ``options``).
TURN_EVENT_PROVIDERS: set[str] = {"deepgram"}


@dataclass
class StreamTranscript:
    """One transcript update from a streaming provider.

    ``text`` is the provider's transcript for the current segment (cumulative
    within an utterance, not a delta); ``is_final`` marks a committed/finalized
    segment vs an in-progress (interim) hypothesis. ``speech_final`` is the
    provider's end-of-speech flag (Deepgram endpointing); None when the provider
    does not report one. ``from_finalize`` marks the final a ``finalize()`` call
    produced.
    """
    text: str
    is_final: bool
    speech_final: bool | None = None
    from_finalize: bool = False


@dataclass
class StreamEvent:
    """A provider turn event (Deepgram ``SpeechStarted`` / ``UtteranceEnd``).

    ``message`` is the provider's message as received, for callers that forward
    it unchanged.
    """
    type: str
    message: dict


def supports_streaming(provider: str) -> bool:
    """True when ``provider`` has a realtime WebSocket STT API wired here."""
    return provider in STREAMING_PROVIDERS


def supports_turn_events(provider: str) -> bool:
    """True when ``provider``'s stream reports ``speech_final`` and turn events."""
    return provider in TURN_EVENT_PROVIDERS


async def open_stream(
    provider: str,
    *,
    api_key: str,
    model: str | None = None,
    language: str | None = None,
    sample_rate: int = 16000,
    interim_results: bool = False,
    options: dict | None = None,
    keyterms: Sequence[str] = (),
):
    """Open a live STT session for ``provider``.

    Returns a session object (see module docstring). Raises ``ValueError`` for a
    provider without a streaming API. ``keyterms`` bias recognition towards those
    terms (normalized and capped per provider, see ``keyterms.normalize_keyterms``).
    ``options`` carries provider query options; Deepgram takes the turn-detection
    options ``endpointing``, ``utterance_end_ms``, ``vad_events`` and ``smart_format``.
    """
    if not supports_streaming(provider):
        raise ValueError(f"provider '{provider}' does not support live streaming")
    mod = get_provider(provider)
    return await mod.open_stream(
        api_key=api_key,
        model=model,
        language=language,
        sample_rate=sample_rate,
        interim_results=interim_results,
        options=options,
        keyterms=keyterms,
    )
