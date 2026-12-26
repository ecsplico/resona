"""Turn detection for live streams from voice activity (Deepgram's turn events).

:class:`TurnDetector` reads a stream's audio in Silero-sized frames (512 samples at
16 kHz, 32 ms), asks a frame VAD for each frame's speech probability and reports
where turns start and end, in stream seconds:

- :class:`SpeechStarted` when speech begins and no turn is open (with ``vad_events``).
- :class:`TurnEnd` once silence after the last speech reached ``endpointing_ms``:
  the caller flushes the turn into a final with ``speech_final: true``. With
  endpointing off the turn still closes, after ``utterance_end_ms`` (else the default),
  with ``speech_final`` false: its words are flushed, but no turn end is reported.
- :class:`UtteranceEnd` once that silence reached ``utterance_end_ms``, carrying the
  end of the last speech (Deepgram's ``last_word_end``).

Speech uses Silero's hysteresis: a frame starts speech at ``SPEECH_THRESHOLD``, and
speech continues while frames stay at ``SILENCE_THRESHOLD`` or above. Numpy only: the
frame VAD is injected (:class:`resona_asr_core.vad.SileroStream` in the engine-server).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from .audio import SAMPLE_RATE

FRAME_SAMPLES = 512
SPEECH_THRESHOLD = 0.5
SILENCE_THRESHOLD = 0.35
# Endpointing when a client asks for turns without setting it, or with ``true``.
# Deepgram uses 10 ms on its own decoder; here a turn end cuts the audio Whisper decodes,
# so a 32 ms dip between words must not end a turn (10 ms split one sentence in four).
DEFAULT_ENDPOINTING_MS = 300

FrameVad = Callable[[np.ndarray], float]
"""Speech probability of one frame of :data:`FRAME_SAMPLES` float32 samples; stateful
across the frames of one stream."""


@dataclass(frozen=True)
class TurnOptions:
    """What a stream asked for. ``endpointing_ms`` None turns endpointing off (turns
    close without ``speech_final``); ``utterance_end_ms`` None sends no :class:`UtteranceEnd`."""

    endpointing_ms: int | None = DEFAULT_ENDPOINTING_MS
    utterance_end_ms: int | None = None
    vad_events: bool = False


class SpeechStarted(NamedTuple):
    timestamp: float


class TurnEnd(NamedTuple):
    timestamp: float
    speech_final: bool = True


class UtteranceEnd(NamedTuple):
    last_word_end: float


TurnEvent = SpeechStarted | TurnEnd | UtteranceEnd


class TurnDetector:
    """Turn events of one stream; feed it all of the stream's audio in order."""

    def __init__(self, options: TurnOptions, frame_vad: FrameVad) -> None:
        self.options = options
        self._vad = frame_vad
        self._pending = np.array([], dtype=np.float32)
        self._samples = 0           # stream samples consumed into frames
        self._speaking = False
        self._turn_open = False     # speech since the last TurnEnd (or silent close)
        self._utterance_open = False  # speech since the last UtteranceEnd
        self._speech_end = 0        # stream sample where the last speech ended
        # Silence that closes a turn: endpointing, else the utterance gap, else the default.
        if options.endpointing_ms is not None:
            self._close_ms = options.endpointing_ms
        else:
            self._close_ms = options.utterance_end_ms or DEFAULT_ENDPOINTING_MS

    def feed(self, audio: np.ndarray) -> list[tuple[int, TurnEvent]]:
        """Events the frames completed by ``audio`` produce, in order, each with the
        offset into ``audio`` where its frame ended (0 < offset ≤ ``len(audio)``)."""
        carried = len(self._pending)
        data = np.concatenate([self._pending, audio.astype(np.float32, copy=False)])
        whole = len(data) - len(data) % FRAME_SAMPLES
        events: list[tuple[int, TurnEvent]] = []
        for end in range(FRAME_SAMPLES, whole + 1, FRAME_SAMPLES):
            self._samples += FRAME_SAMPLES
            for event in self._frame(data[end - FRAME_SAMPLES:end]):
                events.append((end - carried, event))
        self._pending = data[whole:].copy()
        return events

    @property
    def turn_open(self) -> bool:
        """Speech came since the last :class:`TurnEnd` (or since the stream began)."""
        return self._turn_open

    def _frame(self, frame: np.ndarray) -> list[TurnEvent]:
        probability = self._vad(frame)
        threshold = SILENCE_THRESHOLD if self._speaking else SPEECH_THRESHOLD
        self._speaking = probability >= threshold
        events: list[TurnEvent] = []
        if self._speaking:
            if not self._turn_open:
                self._turn_open = True
                if self.options.vad_events:
                    events.append(SpeechStarted(_seconds(self._samples - FRAME_SAMPLES)))
            self._utterance_open = True
            self._speech_end = self._samples
            return events
        silence_ms = (self._samples - self._speech_end) * 1000 / SAMPLE_RATE
        if self._turn_open and silence_ms >= self._close_ms:
            self._turn_open = False
            events.append(TurnEnd(_seconds(self._samples), self.options.endpointing_ms is not None))
        utterance_end = self.options.utterance_end_ms
        if self._utterance_open and utterance_end is not None and silence_ms >= utterance_end:
            self._utterance_open = False
            events.append(UtteranceEnd(_seconds(self._speech_end)))
        return events


def _seconds(samples: int) -> float:
    return round(samples / SAMPLE_RATE, 3)


__all__ = [
    "DEFAULT_ENDPOINTING_MS", "FRAME_SAMPLES", "FrameVad", "SpeechStarted", "TurnDetector",
    "TurnEnd", "TurnEvent", "TurnOptions", "UtteranceEnd",
]
