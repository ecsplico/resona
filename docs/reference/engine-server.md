# resona-engine-server

resona-engine-server is a stateless FastAPI service that wraps one ASR engine and exposes it over HTTP and WebSocket. It has no database, no persistent state, and applies no postprocessing. Every request is self-contained.

- Default port: **7001**
- Auth: optional `RESONA_ENGINE_KEY` env var
- Engine selection: `RESONA_ENGINE` env var (default: `faster-whisper`)

Each engine package (`resona-engine-faster-whisper`, `resona-engine-whisper`, `resona-engine-voxtral`) points its `[project.scripts]` entry at `resona_engine_server.run:main` — the same FastAPI app, loaded with a different backend.

## Authentication

Set `RESONA_ENGINE_KEY` on the server to require an API key. When set, every request must include `X-API-Key: <key>`. Comparison uses `secrets.compare_digest` to prevent timing attacks. If the env var is unset, all requests are accepted.

!!! note "Engine vs API key"
    `RESONA_ENGINE_KEY` guards the engine directly. The hub (resona-api) is guarded by org-bound tokens issued with `resona-admin`. In a standard deployment only the hub talks to the engine, so the engine key is an optional defence-in-depth measure.

## Endpoints

### Health check

```
GET /health
```

Returns liveness status plus the active engine name and loaded model.

```json
{
  "status": "ok",
  "engine": "faster-whisper",
  "models": ["large-v3"],
  "loaded": true,
  "live_finalize": true,
  "live_turn_events": true
}
```

The model name is read from `DEFAULT_FASTWHISPER_MODEL` / `DEFAULT_WHISPER_MODEL` / `DEFAULT_VOXTRAL_MODEL` depending on the active engine. `loaded` is `false` before the first load and after an idle unload (`RESONA_ENGINE_UNLOAD_AFTER`, see [environment](../configuration/environment.md)); the next request loads the model again. `live_finalize` tells the hub that `/ws/live` answers `{"type": "finalize"}`; a hub answers a client `Finalize` itself for an engine-server that does not report it. `live_turn_events` tells the hub that `/ws/live` takes the turn params below; it is `true` where Silero VAD is installed (`faster-whisper` and `onnxruntime`, so the `faster-whisper` engine-server and those built with it), `false` otherwise, and a hub then reports the engine with `turn_events: false` and does not forward the params.

---

### Transcribe (HTTP)

```
POST /transcribe
Content-Type: multipart/form-data
```

Transcribe a complete audio file and return the raw result. No replacements, no postprocessing — those are the caller's responsibility.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `audio_file` | file | required | Audio in any ffmpeg-supported format |
| `task` | string | `"transcribe"` | `"transcribe"` or `"translate"` (translate → English) |
| `language` | string | `"de"` | BCP-47 source language hint |
| `initial_prompt` | string | — | Vocabulary hint prepended to the context |
| `vad_filter` | bool | `false` | Use voice-activity detection to skip silence |
| `word_timestamps` | bool | `false` | Include per-word timestamps in `segments` |

Response:

```json
{
  "text": "Das ist ein Test.",
  "language": "de",
  "segments": [
    {"start": 0.0, "end": 2.1, "text": "Das ist ein Test."}
  ]
}
```

When `word_timestamps=true` each segment contains a `words` array:

```json
{
  "start": 0.0, "end": 2.1, "text": "Das ist ein Test.",
  "words": [
    {"word": "Das", "start": 0.0, "end": 0.3},
    {"word": "ist", "start": 0.3, "end": 0.5}
  ]
}
```

!!! note "No md field"
    The engine response never contains `md` or postprocessed text. That is resona-api's responsibility.

---

### Streaming transcription (WebSocket)

```
WS /ws/transcribe
```

Chunk-based streaming transcription. The client sends audio in 2-second overlapping windows; the server returns partial transcripts as each window is processed.

#### Client → Server messages

| `type` | Additional fields | Description |
|--------|------------------|-------------|
| `"audio"` | `data` (base64 PCM int16), `sample_rate` | Append audio to the buffer |
| `"stop"` | — | Flush remaining audio and end the session |

Audio must be raw **PCM int16**, mono, at **16 kHz**. Encode it to base64 before sending.

```json
{"type": "audio", "data": "AAAA...", "sample_rate": 16000}
```

#### Server → Client messages

| `type` | Additional fields | Description |
|--------|------------------|-------------|
| `"transcript"` | `text`, `is_final` | Partial (`is_final: false`) or final (`is_final: true`) text |
| `"stopped"` | — | Session fully stopped; all audio flushed |
| `"error"` | `message` | Error during transcription |
| `"keepalive"` | — | Sent every 10 s of client silence |

The server accumulates audio in a rolling buffer. When the buffer reaches 2 seconds of audio, it transcribes that window (with 0.5 s overlap to avoid cutting words) and sends a `transcript` message. On `"stop"`, any remaining buffered audio is transcribed as a final message.

---

### Live transcription (WebSocket)

```
WS /ws/live
```

VAD-based live transcription with partial/confirmed output. Uses `LiveTranscriber` from `resona-asr-core`, which detects speech boundaries and builds stable confirmed text incrementally.

#### Client → Server messages

| `type` | Additional fields | Description |
|--------|------------------|-------------|
| `"audio"` | `data` (base64 PCM int16), `sample_rate` | Stream audio continuously |
| `"finalize"` | — | Flush the audio so far into one `"final"` with `from_finalize: true` and keep the session open; later audio starts a new segment |
| `"stop"` | — | Flush remaining audio and close |
| `"config"` | `language` | Change transcription language at runtime |

#### Server → Client messages

| `type` | Additional fields | Description |
|--------|------------------|-------------|
| `"partial"` | `text`, `confirmed`, `speech_final` (turn mode) | Current unstable hypothesis + stable confirmed portion |
| `"final"` | `text`, `delta`, `from_finalize` (finalize only), `speech_final` (turn mode) | Confirmed stable text for a completed utterance; the answer to `"finalize"` has `from_finalize: true` and is sent even when `delta` is empty |
| `"speech_started"` | `timestamp` | Turn mode with `vad_events=true`: speech began, no turn was open |
| `"utterance_end"` | `last_word_end` | Turn mode with `utterance_end_ms`: no speech for that long; `last_word_end` is where speech ended |
| `"stopped"` | — | Session stopped; final confirmed text already sent |
| `"error"` | `message` | Error during processing |
| `"keepalive"` | — | Sent every 30 s of client silence |

The `confirmed` field in `"partial"` messages grows monotonically — once text appears in `confirmed` it will not change. Only `text` (the unstable hypothesis) is subject to revision.

```json
// Partial update — "das ist" is stable, hypothesis continues
{"type": "partial", "text": "das ist ein Test", "confirmed": "das ist"}

// Utterance boundary detected — full confirmed text emitted
{"type": "final", "text": "das ist ein Test."}
```

#### Turn detection

Query params `endpointing` (`true`, `false` or milliseconds of silence ≥ 0; default and `true`: 300 ms; Deepgram's 10 ms would end a turn at every 32 ms dip between words and split sentences), `utterance_end_ms` (milliseconds > 0) and `vad_events` (`true`/`false`) switch on turn mode; any one of them is enough. Silero VAD reads every 32 ms frame of the audio (speech from probability 0.5, continuing down to 0.35). Times are seconds since the session started.

- `speech_started` when speech begins and no turn is open (`vad_events=true`).
- Once the silence after the last speech reaches `endpointing`, the audio up to that point is flushed into one `final` with `speech_final: true`, sent also when `delta` is empty, and a new segment starts. With `endpointing=false` the turn still closes once the silence reaches `utterance_end_ms` (else 300 ms): its audio is flushed the same way, into a `final` with `speech_final: false`.
- `utterance_end` once that silence reaches `utterance_end_ms`. When `endpointing` is longer than `utterance_end_ms`, the audio up to it is flushed first into a `final` with `speech_final: false`.
- Every other `partial` and `final` carries `speech_final: false`. `stop` ends an open turn with a `final` with `speech_final: true`, also when `delta` is empty; with no turn open it sends a `final` only for new words.
- While no turn is open, the engine keeps only the last second of audio (the start of the next turn) and decodes nothing.
- `finalize` works as without turn params and leaves the turn state alone.

An invalid value, or turn params on an engine-server without Silero (`live_turn_events: false`), answers `error` and closes with `1003`; when Silero fails to load, the engine-server answers `error` and closes with `1011`. Without turn params the messages are exactly those above.

```json
{"type": "speech_started", "timestamp": 0.0}
{"type": "partial", "text": "vier", "confirmed": "eins zwei drei", "delta": "eins zwei drei", "speech_final": false}
{"type": "final", "text": "eins zwei drei vier", "delta": "vier", "speech_final": true}
{"type": "utterance_end", "last_word_end": 3.712}
```

## CORS

The engine server sets `Access-Control-Allow-Origin` from the `CORS_ORIGINS` env var (default `*`). Restrict this in production if the engine is exposed beyond resona-api.

## Model pre-loading

On startup the engine server loads the ASR model before accepting requests (via FastAPI lifespan). If model loading fails (e.g. GPU out of memory), the server logs a warning and falls back to loading on the first request.
