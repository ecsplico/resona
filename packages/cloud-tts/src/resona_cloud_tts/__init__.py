"""resona-cloud-tts — cloud text-to-speech provider wrappers for Resona."""
from .errors import CloudTTSError, MissingAPIKeyError, ProviderHTTPError
from .registry import (
    CONTENT_TYPES,
    DEFAULT_MODELS,
    DEFAULT_VOICES,
    PROVIDER_ENV_KEYS,
    PROVIDERS,
    STREAMING_PROVIDERS,
    get_provider,
    supports_streaming,
)
from .types import SpeechResult, SpeechStream

__all__ = [
    "SpeechResult",
    "SpeechStream",
    "CloudTTSError",
    "MissingAPIKeyError",
    "ProviderHTTPError",
    "PROVIDERS",
    "PROVIDER_ENV_KEYS",
    "DEFAULT_MODELS",
    "DEFAULT_VOICES",
    "CONTENT_TYPES",
    "STREAMING_PROVIDERS",
    "get_provider",
    "supports_streaming",
]
