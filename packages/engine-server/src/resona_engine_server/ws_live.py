"""
WebSocket endpoint for live audio transcription with VAD and local agreement.

Protocol:
  Client -> Server:
    {"type": "audio", "data": "<base64 PCM int16>", "sample_rate": 16000}
    {"type": "finalize"}
    {"type": "stop"}
    {"type": "config", "language": "de"}

  Server -> Client:
    {"type": "partial", "text": "unstable text...", "confirmed": "stable text", "delta": "newly confirmed"}
    {"type": "final", "text": "confirmed stable text", "delta": "newly confirmed"}
    {"type": "final", "text": "...", "delta": "...", "from_finalize": true}
    {"type": "stopped"}
    {"type": "error", "message": "..."}
    {"type": "keepalive"}
    Turn detection only (see below):
    {"type": "speech_started", "timestamp": 0.24}
    {"type": "utterance_end", "last_word_end": 2.08}

  ``delta`` carries only the words confirmed in this step (never the cumulative
  transcript) so proxies can forward incremental finals without re-deriving them.
  ``finalize`` flushes the audio buffered so far, answers exactly one ``final``
  with ``from_finalize: true`` (``delta`` empty when nothing was said) and keeps
  the session open: later audio is transcribed as a new segment. ``stop`` flushes
  and ends the session.

Query params: ?language=de selects the transcription language (``auto``: the engine
detects it); ?initial_prompt=... passes a vocabulary hint (e.g. key terms) to the
engine's ``initial_prompt``.

Turn detection (Deepgram's turn params, any of them switches it on):
?endpointing=<ms>|true|false (default and ``true``: 10 ms, ``false``: no turn ends),
?utterance_end_ms=<ms > 0>, ?vad_events=true. Silero reads every 32 ms frame of the
audio (:class:`resona_asr_core.turns.TurnDetector`): ``speech_started`` when speech
begins and no turn is open (``vad_events``); once silence after the last speech
reaches ``endpointing`` the audio so far is flushed into one ``final`` with
``speech_final: true`` (sent also with an empty ``delta``) and a new segment starts;
``utterance_end`` once that silence reaches ``utterance_end_ms``. Times are stream
seconds. Every other ``partial``/``final`` then carries ``speech_final: false``, the
``stop`` final ``speech_final: true`` when it has words. An invalid value, or turn
params on an engine-server without Silero (``faster-whisper`` + ``onnxruntime``),
answers ``error`` and closes with 1003.
"""
import asyncio
import base64
import json
import logging
import numpy as np
from fastapi import WebSocket, WebSocketDisconnect
from starlette.datastructures import QueryParams

from resona_asr_core.live_transcriber import LiveTranscriber, SAMPLE_RATE
from resona_asr_core.turns import (
    DEFAULT_ENDPOINTING_MS, SpeechStarted, TurnDetector, TurnEnd, TurnOptions,
)
from resona_asr_core.vad import SileroStream, frame_vad_available

logger = logging.getLogger(__name__)

TURN_PARAMS = ("endpointing", "utterance_end_ms", "vad_events")
# Audio kept while no turn is open, so the start of the next turn is not cut off.
PRE_ROLL_SECONDS = 1.0


def _frame_vad():
    """The frame VAD of one session (tests swap in a deterministic one)."""
    return SileroStream()


def _milliseconds(name: str, value: str, *, minimum: int) -> int:
    try:
        number = int(value)
    except ValueError:
        number = minimum - 1
    if number < minimum:
        raise ValueError(f"invalid {name} '{value}': expected whole milliseconds >= {minimum}")
    return number


def turn_options(qp: QueryParams) -> TurnOptions | None:
    """The turn detection a session asked for; None without a turn param. Raises
    ``ValueError`` naming the param for an invalid value."""
    if not any(qp.get(name) is not None for name in TURN_PARAMS):
        return None
    endpointing: int | None = DEFAULT_ENDPOINTING_MS
    raw = qp.get("endpointing")
    if raw is not None:
        flag = raw.strip().lower()
        if flag == "false":
            endpointing = None
        elif flag != "true":
            endpointing = _milliseconds("endpointing", raw, minimum=0)
    raw = qp.get("utterance_end_ms")
    utterance_end = None if raw is None else _milliseconds("utterance_end_ms", raw, minimum=1)
    vad_events = (qp.get("vad_events") or "").strip().lower() in ("1", "true", "yes", "on")
    return TurnOptions(endpointing_ms=endpointing, utterance_end_ms=utterance_end, vad_events=vad_events)


def _resample_to_16k(audio: np.ndarray, src_rate: int) -> np.ndarray:
    """Linear-resample a mono float32 waveform to 16 kHz (fallback for non-16k clients)."""
    if src_rate == SAMPLE_RATE or len(audio) == 0:
        return audio
    n_target = int(round(len(audio) / src_rate * SAMPLE_RATE))
    if n_target <= 0:
        return np.array([], dtype=np.float32)
    src_idx = np.linspace(0, len(audio) - 1, n_target)
    return np.interp(src_idx, np.arange(len(audio)), audio).astype(np.float32)


async def _finalize(websocket: WebSocket, transcriber: LiveTranscriber, lock: asyncio.Lock,
                    fields: dict, then: dict | None = None) -> None:
    """Flush the buffered audio into one final carrying ``fields`` (``from_finalize`` for a
    client finalize, ``speech_final`` for turns), then send ``then`` if given, before any
    later partial; the session stays open."""
    async with lock:  # after any transcription step in flight, before the next one
        result = await transcriber.finalize()
        await websocket.send_json({
            "type": "final",
            "text": transcriber.get_full_transcript(),
            "delta": result.confirmed_delta if result else "",
            **fields,
        })
        if then is not None:
            await websocket.send_json(then)


async def _feed_turns(websocket: WebSocket, transcriber: LiveTranscriber, detector: TurnDetector,
                      audio: np.ndarray, lock: asyncio.Lock) -> None:
    """Add ``audio`` to the transcriber, sending the turn events it completes in order.
    The end of a turn flushes exactly the audio up to it: later audio starts the next.
    When ``endpointing`` is longer than ``utterance_end_ms``, an utterance end flushes the
    same way, so its words reach the client before it. While no turn is open the buffer
    keeps only :data:`PRE_ROLL_SECONDS` (and the process loop decodes nothing)."""
    options = detector.options
    flush_at_utterance_end = (
        options.utterance_end_ms is not None and options.endpointing_ms is not None
        and options.endpointing_ms > options.utterance_end_ms
    )
    taken = 0
    # The VAD runs in a thread: a Silero frame costs ~1 ms, a 10 s chunk a quarter second.
    for offset, event in await asyncio.to_thread(detector.feed, audio):
        if isinstance(event, SpeechStarted):
            await websocket.send_json({"type": "speech_started", "timestamp": event.timestamp})
            continue
        transcriber.add_audio(audio[taken:offset])
        taken = offset
        if isinstance(event, TurnEnd):
            await _finalize(websocket, transcriber, lock, {"speech_final": event.speech_final})
            continue
        message = {"type": "utterance_end", "last_word_end": event.last_word_end}
        if flush_at_utterance_end:
            await _finalize(websocket, transcriber, lock, {"speech_final": False}, then=message)
        else:  # the turn end already flushed this utterance's words
            await websocket.send_json(message)
    transcriber.add_audio(audio[taken:])
    if not detector.turn_open:
        async with lock:  # not under a decode of the buffer
            transcriber.keep_recent(PRE_ROLL_SECONDS)


async def live_transcribe_websocket(websocket: WebSocket):
    """Handle a WebSocket connection for live transcription."""
    logger.info("Live WebSocket connection attempt")

    try:
        await websocket.accept()
        logger.info("Live WebSocket accepted")
    except Exception as e:
        logger.error(f"Failed to accept live WebSocket: {e}", exc_info=True)
        raise

    try:
        turns = turn_options(websocket.query_params)
        if turns is not None and not frame_vad_available():
            raise ValueError("turn detection needs Silero VAD (faster-whisper and onnxruntime)")
    except ValueError as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=1003)
        return
    detector = None
    if turns is not None:
        try:
            # Loading Silero (first session of the process) must not block the event loop.
            detector = TurnDetector(turns, await asyncio.to_thread(_frame_vad))
        except Exception as exc:
            logger.error(f"Silero VAD failed to load: {exc}", exc_info=True)
            await websocket.send_json({"type": "error", "message": f"turn detection unavailable: {exc}"})
            await websocket.close(code=1011)
            return
    # Inside a turn, finals do not end it.
    turn_fields = {"speech_final": False} if detector is not None else {}

    language = websocket.query_params.get("language") or "de"
    initial_prompt = (websocket.query_params.get("initial_prompt") or "").strip() or None
    transcriber = LiveTranscriber(
        language=None if language == "auto" else language, initial_prompt=initial_prompt,
    )
    processing = True
    # Serializes transcription steps of the process loop with finalize flushes.
    transcribe_lock = asyncio.Lock()

    async def process_loop():
        while processing:
            try:
                await asyncio.wait_for(
                    transcriber._audio_event.wait(),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                continue
            transcriber._audio_event.clear()

            if not transcriber.has_enough_audio():
                continue
            if detector is not None and not detector.turn_open:
                continue  # only the pre-roll is buffered: nobody speaks
            try:
                async with transcribe_lock:
                    result = await transcriber.process()
                    if result is None:
                        continue

                    if result.partial:
                        await websocket.send_json({
                            "type": "partial",
                            "text": result.partial,
                            "confirmed": result.confirmed,
                            "delta": result.confirmed_delta,
                            **turn_fields,
                        })
                    elif result.confirmed:
                        await websocket.send_json({
                            "type": "final",
                            "text": result.confirmed,
                            "delta": result.confirmed_delta,
                            **turn_fields,
                        })
            except WebSocketDisconnect:
                break
            except Exception as e:
                logger.error(f"Process loop error: {e}", exc_info=True)

    process_task = asyncio.create_task(process_loop())

    try:
        while True:
            try:
                message = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "keepalive"})
                continue

            try:
                data = json.loads(message)
                msg_type = data.get("type")

                if msg_type == "audio":
                    audio_b64 = data.get("data", "")
                    sample_rate = data.get("sample_rate", SAMPLE_RATE)

                    audio_bytes = base64.b64decode(audio_b64)
                    audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)
                    audio_float32 = audio_int16.astype(np.float32) / 32768.0

                    if sample_rate != SAMPLE_RATE:
                        audio_float32 = _resample_to_16k(audio_float32, sample_rate)

                    if detector is None:
                        transcriber.add_audio(audio_float32)
                    else:
                        await _feed_turns(websocket, transcriber, detector, audio_float32, transcribe_lock)

                elif msg_type == "finalize":
                    await _finalize(
                        websocket, transcriber, transcribe_lock, {"from_finalize": True, **turn_fields},
                    )

                elif msg_type == "stop":
                    processing = False
                    process_task.cancel()
                    try:
                        await process_task
                    except asyncio.CancelledError:
                        pass

                    result = await transcriber.flush()
                    delta = result.confirmed_delta if result else ""
                    if detector is not None:
                        # The end of the stream ends an open turn, also without new words.
                        if delta or detector.turn_open:
                            await websocket.send_json({
                                "type": "final",
                                "text": transcriber.get_full_transcript(),
                                "delta": delta,
                                "speech_final": True,
                            })
                    elif result and result.confirmed:
                        await websocket.send_json({
                            "type": "final",
                            "text": result.confirmed,
                            "delta": delta,
                        })

                    await websocket.send_json({"type": "stopped"})
                    logger.info("Live transcription stopped, buffer flushed")
                    break

                elif msg_type == "config":
                    language = data.get("language")
                    if language:
                        transcriber.language = language
                        logger.info(f"Language changed to: {language}")

                else:
                    logger.warning(f"Unknown live message type: {msg_type}")

            except json.JSONDecodeError:
                logger.error("Invalid JSON in live WebSocket")
                await websocket.send_json({
                    "type": "error",
                    "message": "Invalid JSON format",
                })
            except Exception as e:
                logger.error(f"Error processing live message: {e}", exc_info=True)
                await websocket.send_json({
                    "type": "error",
                    "message": str(e),
                })

    except WebSocketDisconnect:
        logger.info("Live WebSocket disconnected")
    except Exception as e:
        logger.error(f"Live WebSocket error: {e}", exc_info=True)
    finally:
        processing = False
        process_task.cancel()
        try:
            await process_task
        except asyncio.CancelledError:
            pass
        logger.info("Live WebSocket connection closed")
