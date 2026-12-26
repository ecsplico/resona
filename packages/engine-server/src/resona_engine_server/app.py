"""
resona-engine-server: Stateless FastAPI transcription service.

Endpoints:
  GET  /health
  POST /transcribe
  WS   /ws/transcribe
  WS   /ws/live

`RESONA_ENGINE_UNLOAD_AFTER` (see idle.py) frees the model after idle time.
"""
import asyncio
import logging
import math
import contextlib
import threading
from contextlib import asynccontextmanager
from typing import Optional

from decouple import config
from fastapi import FastAPI, File, Form, UploadFile, WebSocket, Depends
from fastapi.middleware.cors import CORSMiddleware

from .auth import verify_api_key
from resona_asr_core.registry import get_transcriber, recommended_engine
from .idle import IdleUnloader, parse_unload_after
from resona_asr_core.audio import load_audio, load_audio_path, SAMPLE_RATE
from resona_asr_core.vad import frame_vad_available
from .ws_transcribe import transcribe_websocket
from .ws_live import live_transcribe_websocket

log = logging.getLogger(__name__)

_model_lock = threading.Lock()

unloader = IdleUnloader(
    parse_unload_after(config("RESONA_ENGINE_UNLOAD_AFTER", default="never"))
)


def _sanitize_nan(obj):
    """Recursively replace non-finite floats (nan/inf) with None.

    Whisper backends can emit nan for stats like avg_logprob on
    silent/degenerate audio; the stock JSON encoder rejects nan/inf outright.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_nan(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_nan(v) for v in obj]
    return obj


def _run_asr(file, task: str = "transcribe", language: str = "de", **asr_options) -> dict:
    """Load audio and run transcription using the registered backend."""
    if isinstance(file, str):
        audio = load_audio_path(file, sr=SAMPLE_RATE)
    else:
        audio = load_audio(file, sr=SAMPLE_RATE)

    options = {"task": task, "language": language, **asr_options}

    with _model_lock:
        transcriber = get_transcriber()
        result = transcriber.transcribe(audio, **options)

    return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Pre-load the ASR model before accepting requests; run the idle unloader."""
    if unloader.unload_after == 0:
        log.info("RESONA_ENGINE_UNLOAD_AFTER=immediately: model loads per request.")
    else:
        log.info("Pre-loading ASR model at startup...")
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, get_transcriber)
            log.info("ASR model loaded and ready.")
        except Exception as e:
            log.warning(f"Model pre-load failed ({e}) — will load on first request.")
    idle_task = asyncio.create_task(unloader.run())
    try:
        yield
    finally:
        idle_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle_task


app = FastAPI(
    title="resona-engine",
    description="Stateless transcription engine",
    lifespan=lifespan,
)

CORS_ORIGINS = config("CORS_ORIGINS", default="*")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS.split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_MODEL_ENV = {
    "faster-whisper": ("DEFAULT_FASTWHISPER_MODEL", "large-v3"),
    "whisper": ("DEFAULT_WHISPER_MODEL", "large-v3"),
    "voxtral": ("DEFAULT_VOXTRAL_MODEL", "openai/whisper-large-v3"),
    "mlx-whisper": ("DEFAULT_MLX_WHISPER_MODEL", "mlx-community/whisper-large-v3-mlx"),
    "whisper-cpp": ("DEFAULT_WHISPERCPP_MODEL", "large-v3"),
    "lightning-mlx": ("DEFAULT_LIGHTNING_MLX_MODEL", "large-v3"),
}


@app.get("/health")
async def health():
    """Report liveness plus which engine and model this process serves."""
    # Match the resolution in registry._load_from_entrypoint so /health reports
    # the engine that actually loads (env override, else environment default).
    engine_name = config("RESONA_ENGINE", default="") or recommended_engine()
    env_key, default_model = _MODEL_ENV.get(
        engine_name, ("DEFAULT_FASTWHISPER_MODEL", "large-v3")
    )
    model = config(env_key, default=default_model)
    return {
        "status": "ok",
        "engine": engine_name,
        "models": [model],
        "loaded": unloader.loaded(),
        # /ws/live answers {"type": "finalize"}; a hub forwards Finalize only then.
        "live_finalize": True,
        # /ws/live reports turns (endpointing, utterance_end_ms, vad_events) via Silero.
        "live_turn_events": frame_vad_available(),
    }


@app.post("/transcribe")
async def transcribe(
    audio_file: UploadFile = File(...),
    task: str = Form(default="transcribe"),
    language: str = Form(default="de"),
    initial_prompt: Optional[str] = Form(default=None),
    output: Optional[str] = Form(default=None),
    vad_filter: bool = Form(default=False),
    word_timestamps: bool = Form(default=False),
    api_key: Optional[str] = Depends(verify_api_key),
):
    """Transcribe an audio file. Returns raw text, language, and segments.
    No replacements — postprocessing is caller-side.
    """
    asr_options = {
        "vad_filter": vad_filter,
        "word_timestamps": word_timestamps,
    }
    if initial_prompt:
        asr_options["initial_prompt"] = initial_prompt

    with unloader.use():
        result = _run_asr(audio_file.file, task=task, language=language, **asr_options)

    raw_segments = result.get("segments", [])
    serializable_segments = []
    for seg in raw_segments:
        if isinstance(seg, dict):
            serializable_segments.append(seg)
        else:
            try:
                d = {"start": seg.start, "end": seg.end, "text": seg.text}
                if word_timestamps and hasattr(seg, "words") and seg.words:
                    d["words"] = [
                        {"word": w.word, "start": w.start, "end": w.end}
                        for w in seg.words
                    ]
                serializable_segments.append(d)
            except AttributeError:
                serializable_segments.append({"text": str(seg)})

    return _sanitize_nan({
        "text": result.get("text", ""),
        "language": result.get("language", language),
        "segments": serializable_segments,
    })


@app.websocket("/ws/transcribe")
async def websocket_transcribe_endpoint(websocket: WebSocket):
    try:
        with unloader.use():
            await transcribe_websocket(websocket)
    except Exception as e:
        log.error(f"WebSocket error: {e}", exc_info=True)
        raise


@app.websocket("/ws/live")
async def websocket_live_endpoint(websocket: WebSocket):
    try:
        with unloader.use():
            await live_transcribe_websocket(websocket)
    except Exception as e:
        log.error(f"Live WebSocket error: {e}", exc_info=True)
        raise
