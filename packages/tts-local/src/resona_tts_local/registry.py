"""Local TTS engine registry — names, metadata, lazy instantiation.

Mirrors ``resona_cloud_tts.registry`` but for in-process engines: each engine
is a stateful object (it caches a loaded model), so the registry memoizes one
instance per engine name.
"""
import importlib
import importlib.util
import sys
from threading import Lock

from .audio import STREAM_FORMATS, content_type, encoded_stream, output_format, transcode
from .errors import EngineUnavailableError, UnknownEngineError
from .protocol import LocalTTSEngine
from .types import SpeechResult, SpeechStream

# engine name -> (module, class)
_CLASSES: dict[str, tuple[str, str]] = {
    "kokoro": ("resona_tts_local.engines.kokoro", "KokoroEngine"),
    "chatterbox": ("resona_tts_local.engines.chatterbox", "ChatterboxEngine"),
    "chatterbox-turbo": (
        "resona_tts_local.engines.chatterbox_turbo",
        "ChatterboxTurboEngine",
    ),
    "qwen": ("resona_tts_local.engines.qwen", "QwenTTSEngine"),
    "qwen-custom-voice": (
        "resona_tts_local.engines.qwen_custom_voice",
        "QwenCustomVoiceEngine",
    ),
    "piper": ("resona_tts_local.engines.piper", "PiperEngine"),
}

ENGINES: set[str] = set(_CLASSES)


def _qwen_library() -> str:
    from .engines.qwen import _is_apple_silicon

    return "mlx_audio" if _is_apple_silicon() else "qwen_tts"


# engine name -> the native library its model loads from (see each engine's lazy_import)
_LIBRARIES = {
    "kokoro": lambda: "kokoro",
    "chatterbox": lambda: "chatterbox",
    "chatterbox-turbo": lambda: "chatterbox",
    "qwen": _qwen_library,
    "qwen-custom-voice": lambda: "qwen_tts",
    "piper": lambda: "piper",
}

# Human-facing capability metadata (languages, cloning support, preset voices).
ENGINE_INFO: dict[str, dict] = {
    "kokoro": {
        "display_name": "Kokoro-82M",
        "languages": ["en", "es", "fr", "hi", "it", "pt", "ja", "zh"],
        "cloning": False,
        "presets": True,
        "instruct": False,
        "sample_rate": 24000,
        "extra": "kokoro",
    },
    "chatterbox": {
        "display_name": "Chatterbox Multilingual",
        "languages": [
            "ar", "da", "de", "el", "en", "es", "fi", "fr", "he", "hi", "it",
            "ja", "ko", "ms", "nl", "no", "pl", "pt", "ru", "sv", "sw", "tr", "zh",
        ],
        "cloning": True,
        "presets": False,
        "instruct": False,
        "sample_rate": 24000,
        "extra": "chatterbox",
    },
    "chatterbox-turbo": {
        "display_name": "Chatterbox Turbo",
        "languages": ["en"],
        "cloning": True,
        "presets": False,
        "instruct": False,
        "paralinguistic": True,  # [laugh], [sigh], [cough] tags in text
        "sample_rate": 24000,
        "extra": "chatterbox",
    },
    "qwen": {
        "display_name": "Qwen3-TTS",
        "languages": ["zh", "en", "ja", "ko", "de", "fr", "ru", "pt", "es", "it"],
        "cloning": True,
        "presets": False,
        "instruct": True,
        "sample_rate": 24000,
        "extra": "qwen",
    },
    "qwen-custom-voice": {
        "display_name": "Qwen CustomVoice",
        "languages": ["zh", "en", "ja", "ko", "de", "fr", "ru", "pt", "es", "it"],
        "cloning": False,
        "presets": True,
        "instruct": True,
        "voices": [
            "Vivian", "Serena", "Uncle_Fu", "Dylan", "Eric",
            "Ryan", "Aiden", "Ono_Anna", "Sohee",
        ],
        "sample_rate": 24000,
        "extra": "qwen",
    },
    "piper": {
        "display_name": "Piper",
        "languages": ["de", "en", "es", "fr", "it", "nl", "ru"],
        "cloning": False,
        "presets": True,
        "instruct": False,
        "torch_free": True,
        "sample_rate": 22050,
        "extra": "piper",
    },
}

_instances: dict[str, LocalTTSEngine] = {}
_lock = Lock()


def _present(module: str) -> bool:
    """Whether ``module`` can be imported, without importing it (no torch load)."""
    if module in sys.modules:
        return sys.modules[module] is not None
    return importlib.util.find_spec(module) is not None


def installed_engines() -> list[str]:
    """Registered engines whose native library is installed (see :data:`ENGINES` for all)."""
    return sorted(name for name in ENGINES if _present(_LIBRARIES[name]()))


def recommended_engine() -> str:
    """Best cross-platform default — Kokoro (tiny, CPU-realtime, Apache-2.0)."""
    return "kokoro"


def recommended_offline_engine() -> str:
    """Best **torch-free** default — Piper (ONNX, ships with resona-cli).

    Used by the CLI ``speech`` fallback so offline TTS works without torch.
    """
    return "piper"


def get_engine(name: str) -> LocalTTSEngine:
    """Return the singleton engine instance for ``name`` (lazy-instantiated).

    Raises:
        UnknownEngineError: ``name`` is not a registered engine.
        EngineUnavailableError: the engine's native library is not installed.
    """
    if name not in _CLASSES:
        raise UnknownEngineError(
            f"Unknown local TTS engine '{name}'. Known: {sorted(ENGINES)}"
        )
    if name not in _instances:
        with _lock:
            if name not in _instances:
                module, cls_name = _CLASSES[name]
                try:
                    cls = getattr(importlib.import_module(module), cls_name)
                except ImportError as exc:  # pragma: no cover - import wiring
                    raise EngineUnavailableError(str(exc)) from exc
                _instances[name] = cls()
    return _instances[name]


def synthesize(name: str, text: str, *, response_format: str | None = "wav", **kwargs) -> SpeechResult:
    """Synthesize with engine ``name`` and encode the audio as ``response_format``
    (wav, mp3 or flac; any other format is answered as WAV)."""
    return transcode(get_engine(name).synthesize(text, **kwargs), response_format)


def synthesize_stream(name: str, text: str, *, response_format: str | None = "wav",
                      **kwargs) -> SpeechStream | None:
    """Stream engine ``name``'s audio as ``response_format``, or None when the engine
    cannot stream or the format cannot be streamed (then use :func:`synthesize`).

    Synthesis starts with the first ``next(chunks)``, so engine errors raise there.
    """
    engine = get_engine(name)
    fmt = output_format(response_format)
    if fmt == "wav":
        stream = getattr(engine, "synthesize_stream", None)
        return None if stream is None else stream(text, **kwargs)
    chunks = getattr(engine, "synthesize_chunks", None)
    if chunks is None or fmt not in STREAM_FORMATS:
        return None
    return SpeechStream(content_type=content_type(fmt), chunks=encoded_stream(chunks(text, **kwargs), fmt))


def reset() -> None:
    """Drop cached engine instances (frees loaded models; tests)."""
    _instances.clear()
