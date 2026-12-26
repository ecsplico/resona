"""Turn detection from voice activity: :mod:`resona_asr_core.turns`."""
import numpy as np
import pytest

from resona_asr_core.turns import (
    FRAME_SAMPLES, SpeechStarted, TurnDetector, TurnEnd, TurnOptions, UtteranceEnd,
)


def loud_vad(frame: np.ndarray) -> float:
    """Deterministic frame VAD: a loud frame is speech."""
    return 1.0 if np.abs(frame).max() > 0.05 else 0.0


def frames(n: int, *, speech: bool) -> np.ndarray:
    return np.full(n * FRAME_SAMPLES, 0.5 if speech else 0.0, dtype=np.float32)


def run(detector: TurnDetector, audio: np.ndarray, chunk: int) -> list:
    events = []
    for at in range(0, len(audio), chunk):
        piece = audio[at:at + chunk]
        for offset, event in detector.feed(piece):
            assert 0 < offset <= len(piece)
            events.append((at + offset, event))
    return events


def conversation() -> np.ndarray:
    # 1.6 s speech, 1.6 s silence, 0.32 s speech, 0.32 s silence
    return np.concatenate([
        frames(50, speech=True), frames(50, speech=False),
        frames(10, speech=True), frames(10, speech=False),
    ])


@pytest.mark.parametrize("chunk", [FRAME_SAMPLES, 300, 4096, 16000])
def test_speech_silence_speech_gives_turn_events_in_order(chunk):
    options = TurnOptions(endpointing_ms=700, utterance_end_ms=1200, vad_events=True)
    events = run(TurnDetector(options, loud_vad), conversation(), chunk)

    assert [e for _, e in events] == [
        SpeechStarted(0.0),
        TurnEnd(2.304),         # first frame with ≥ 700 ms silence after 1.6 s: 22 frames
        UtteranceEnd(1.6),      # 1216 ms of silence (38 frames); last speech ended at 1.6 s
        SpeechStarted(3.2),
    ]
    # Each event sits at the end of the frame that produced it.
    assert [at for at, _ in events] == [f * FRAME_SAMPLES for f in (1, 72, 88, 101)]


def test_without_vad_events_no_speech_started():
    events = run(TurnDetector(TurnOptions(endpointing_ms=700), loud_vad), conversation(), 4096)
    assert [type(e) for _, e in events] == [TurnEnd]


def test_endpointing_off_closes_turns_without_speech_final_at_utterance_end():
    options = TurnOptions(endpointing_ms=None, utterance_end_ms=1200, vad_events=True)
    events = run(TurnDetector(options, loud_vad), conversation(), 4096)
    assert [e for _, e in events] == [
        SpeechStarted(0.0), TurnEnd(2.816, speech_final=False), UtteranceEnd(1.6), SpeechStarted(3.2),
    ]


def test_default_endpointing_survives_a_dip_between_words():
    audio = np.concatenate([
        frames(20, speech=True), frames(2, speech=False), frames(20, speech=True),
        frames(10, speech=False),
    ])
    detector = TurnDetector(TurnOptions(vad_events=True), loud_vad)
    events = [e for _, e in run(detector, audio, 4096)]
    # 64 ms of silence stay inside the turn; 300 ms (10 frames) end it.
    assert events == [SpeechStarted(0.0), TurnEnd(1.664)]
    assert not detector.turn_open


def test_short_pause_inside_a_turn_ends_nothing():
    audio = np.concatenate([
        frames(20, speech=True), frames(10, speech=False), frames(20, speech=True),
    ])
    options = TurnOptions(endpointing_ms=700, utterance_end_ms=1200, vad_events=True)
    assert [e for _, e in run(TurnDetector(options, loud_vad), audio, 4096)] == [SpeechStarted(0.0)]


def test_hysteresis_keeps_speech_between_thresholds():
    probabilities = iter([0.9, 0.4, 0.4, 0.2, 0.4])  # 0.4 continues speech, never starts it
    detector = TurnDetector(TurnOptions(endpointing_ms=32, vad_events=True), lambda f: next(probabilities))
    events = [e for _, e in detector.feed(np.zeros(5 * FRAME_SAMPLES, dtype=np.float32))]
    # Speech over frames 1-3, silence from frame 4: the turn ends after it (32 ms).
    assert events == [SpeechStarted(0.0), TurnEnd(0.128)]


def test_silero_stream_matches_the_batch_model():
    pytest.importorskip("faster_whisper")
    pytest.importorskip("onnxruntime")
    from faster_whisper.vad import get_vad_model

    from resona_asr_core.vad import SileroStream

    rng = np.random.default_rng(7)
    t = np.arange(16000 * 2) / 16000
    audio = (0.3 * np.sin(2 * np.pi * 220 * t) * (t > 0.5) + 0.01 * rng.standard_normal(len(t)))
    audio = audio.astype(np.float32)
    n = len(audio) // FRAME_SAMPLES
    audio = audio[:n * FRAME_SAMPLES]

    batch = np.asarray(get_vad_model()(audio.copy().reshape(1, -1))).reshape(-1)
    stream = SileroStream()
    streamed = [stream(audio[i * FRAME_SAMPLES:(i + 1) * FRAME_SAMPLES]) for i in range(n)]
    # The batch call zeroes the tail of its last frame; every other frame must agree.
    np.testing.assert_allclose(streamed[:-1], batch[:-1], atol=1e-5)
