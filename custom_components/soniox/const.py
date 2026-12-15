"""Constants for the Soniox integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

DOMAIN: Final = "soniox"

# Config / options keys
CONF_API_KEY: Final = "api_key"
CONF_REGION: Final = "region"
CONF_STT_MODEL: Final = "stt_model"
CONF_STT_ASYNC_MODEL: Final = "stt_async_model"
CONF_STT_HOME_CONTEXT: Final = "stt_home_context"
DEFAULT_STT_HOME_CONTEXT: Final = False
CONF_STT_EXTRA_LANGUAGES: Final = "stt_extra_languages"
DEFAULT_STT_EXTRA_LANGUAGES: Final[tuple[str, ...]] = ()
CONF_STT_LANGUAGE_IDENTIFICATION: Final = "stt_language_identification"
DEFAULT_STT_LANGUAGE_IDENTIFICATION: Final = False
CONF_MAX_ENDPOINT_DELAY_MS: Final = "max_endpoint_delay_ms"
CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: Final = "endpoint_latency_adjustment_level"
# How easily Soniox takes a pause for the end of speech.
CONF_ENDPOINT_SENSITIVITY: Final = "endpoint_sensitivity"
# Soniox endpoint detection alone ends the turn: Home Assistant 2026.5+ then
# runs no silence detection of its own for the realtime STT entity.
CONF_STT_SONIOX_ENDS_TURN: Final = "stt_soniox_ends_turn"
DEFAULT_STT_SONIOX_ENDS_TURN: Final = True
# Without Home Assistant's VAD nothing else stops a turn that never reaches an
# endpoint. 15 s matches the timeout of Home Assistant's own VAD.
CONF_STT_MAX_COMMAND_SECONDS: Final = "stt_max_command_seconds"
DEFAULT_STT_MAX_COMMAND_SECONDS: Final = 15
# Ignore an endpoint right after a leftover of the wake word ("Ja.").
CONF_STT_WAKE_WORD_GUARD: Final = "stt_wake_word_guard"
DEFAULT_STT_WAKE_WORD_GUARD: Final = True
# Publish what the realtime session hears so far over Home Assistant's MQTT
# integration, so a display can show the words while the user speaks without
# a Soniox session of its own. Off by default: it sends speech text to the
# broker, where every client allowed to subscribe can read it.
CONF_STT_MQTT_LIVE_WORDS: Final = "stt_mqtt_live_words"
DEFAULT_STT_MQTT_LIVE_WORDS: Final = False
# The Assist satellites whose words, and the timings of the replies to them, may
# be published. Empty: everybody's. Once one is chosen, a request whose origin
# cannot be told publishes nothing either.
CONF_STT_MQTT_SATELLITES: Final = "stt_mqtt_satellites"
DEFAULT_STT_MQTT_SATELLITES: Final[tuple[str, ...]] = ()
CONF_STT_MQTT_TOPIC: Final = "stt_mqtt_topic"
DEFAULT_STT_MQTT_TOPIC: Final = "soniox/live"
# Publish when each character of a spoken reply sounds, over Home Assistant's
# MQTT integration, so a display can follow the reply while it plays. Off by
# default: it sends the reply's text to the broker. On its own topic.
CONF_TTS_MQTT_REPLY_TIMINGS: Final = "tts_mqtt_reply_timings"
DEFAULT_TTS_MQTT_REPLY_TIMINGS: Final = False
CONF_TTS_MQTT_REPLY_TOPIC: Final = "tts_mqtt_reply_topic"
DEFAULT_TTS_MQTT_REPLY_TOPIC: Final = "soniox/reply"
CONF_TTS_MODEL: Final = "tts_model"
CONF_TTS_VOICE: Final = "tts_voice"
CONF_TTS_LANGUAGE: Final = "tts_language"
CONF_TTS_AUDIO_FORMAT: Final = "tts_audio_format"
CONF_TTS_SAMPLE_RATE: Final = "tts_sample_rate"
CONF_TTS_SPEED: Final = "tts_speed"
DEFAULT_TTS_SPEED: Final = 1.0
ATTR_SPEED: Final = "speed"  # per-request option key (not an HA constant)
# Shorter pauses between the words; not every model supports it.
CONF_TTS_REDUCE_SILENCE: Final = "tts_reduce_silence"
DEFAULT_TTS_REDUCE_SILENCE: Final = False
ATTR_REDUCE_SILENCE: Final = "reduce_silence"  # per-request option key
# HA's own ATTR_PREFERRED_BITRATE exists only from 2026.9; the string is the
# public option key HA reads to decide whether to skip its ffmpeg conversion.
ATTR_PREFERRED_BITRATE: Final = "preferred_bitrate"

# Regional deployments (https://soniox.com/docs/data-residency)
REGION_US: Final = "us"
REGION_EU: Final = "eu"
REGION_JP: Final = "jp"
DEFAULT_REGION: Final = REGION_US

# host family → (api, stt-rt, tts-rt)
_REGION_HOSTS: Final = {
    REGION_US: ("api.soniox.com", "stt-rt.soniox.com", "tts-rt.soniox.com"),
    REGION_EU: ("api.eu.soniox.com", "stt-rt.eu.soniox.com", "tts-rt.eu.soniox.com"),
    REGION_JP: ("api.jp.soniox.com", "stt-rt.jp.soniox.com", "tts-rt.jp.soniox.com"),
}

REGION_LABELS: Final = {
    REGION_US: "United States",
    REGION_EU: "European Union",
    REGION_JP: "Japan",
}


@dataclass(frozen=True)
class SonioxEndpoints:
    """Resolved REST and WebSocket URLs for a Soniox region."""

    region: str
    stt_files_url: str
    stt_transcriptions_url: str
    stt_websocket_url: str
    stt_models_url: str
    tts_websocket_url: str
    tts_models_url: str
    voices_url: str


def endpoints_for_region(region: str) -> SonioxEndpoints:
    """Build service URLs for a regional Soniox deployment."""
    api, stt_rt, tts_rt = _REGION_HOSTS.get(region, _REGION_HOSTS[DEFAULT_REGION])
    return SonioxEndpoints(
        region=region if region in _REGION_HOSTS else DEFAULT_REGION,
        stt_files_url=f"https://{api}/v1/files",
        stt_transcriptions_url=f"https://{api}/v1/transcriptions",
        stt_websocket_url=f"wss://{stt_rt}/transcribe-websocket",
        stt_models_url=f"https://{api}/v1/models",
        tts_websocket_url=f"wss://{tts_rt}/tts-websocket",
        tts_models_url=f"https://{api}/v1/tts-models",
        voices_url=f"https://{api}/v1/voices",
    )

# Models (https://soniox.com/docs/stt/models, https://soniox.com/docs/tts/models)
STT_REALTIME_MODELS: Final = ["stt-rt-v6"]
STT_ASYNC_MODELS: Final = ["stt-async-v6"]
TTS_MODELS: Final = ["tts-rt-v2"]

# Defaults
DEFAULT_STT_MODEL: Final = "stt-rt-v6"
DEFAULT_STT_ASYNC_MODEL: Final = "stt-async-v6"
# Soniox endpoint detection defaults; options.py holds the ranges.
# https://soniox.com/docs/stt/rt/endpoint-detection
DEFAULT_MAX_ENDPOINT_DELAY_MS: Final = 2000
DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: Final = 0
DEFAULT_ENDPOINT_SENSITIVITY: Final = 0.0
DEFAULT_TTS_MODEL: Final = "tts-rt-v2"
DEFAULT_TTS_VOICE: Final = "Maya"
DEFAULT_TTS_LANGUAGE: Final = "en"
DEFAULT_TTS_AUDIO_FORMAT: Final = "mp3"
DEFAULT_TTS_SAMPLE_RATE: Final = 24000

# Curated subset of the 60+ languages Soniox advertises. Used as the TTS
# advertised supported_languages list, and as the STT fallback when the
# selected model is absent from the live /v1/models payload (a custom model).
# STT entities otherwise advertise the languages the API reports for their
# model; TTS keeps this list because Home Assistant prefers a concrete list
# it can match assist-pipeline languages against.
SUPPORTED_LANGUAGES: Final = [
    "af", "ar", "az", "be", "bg", "bn", "bs", "ca", "cs", "cy", "da", "de",
    "el", "en", "es", "et", "eu", "fa", "fi", "fr", "gl", "gu", "he", "hi",
    "hr", "hu", "hy", "id", "is", "it", "ja", "kk", "kn", "ko", "lt", "lv",
    "mi", "mk", "ml", "mn", "mr", "ms", "ne", "nl", "no", "pa", "pl", "ps",
    "pt", "ro", "ru", "sk", "sl", "sq", "sr", "sv", "sw", "ta", "te", "th",
    "tl", "tr", "uk", "ur", "uz", "vi", "zh",
]


def tts_unique_id(entry_id: str) -> str:
    """Return the unique id of the config entry's TTS entity.

    Assist pipelines store engines as entity ids, so STT resolves the sibling
    TTS entity from the registry through this unique id.
    """
    return f"{entry_id}-tts"


def is_async_stt_model(model: str) -> bool:
    """Return True if the model uses the async (file) STT API."""
    return "async" in model


def is_valid_publish_topic(topic: str) -> bool:
    """Return True if an MQTT client may publish to the topic.

    MQTT forbids the wildcards + and # and the NUL character in a published
    topic, and limits it to 65,535 UTF-8 bytes; a topic starting with $ is
    reserved for the broker. Leading or trailing blanks are a typo here.
    """
    if (
        not topic
        or topic != topic.strip()
        or topic.startswith("$")
        or any(char in topic for char in "+#\0")
    ):
        return False
    try:
        return len(topic.encode("utf-8")) <= 65_535
    except UnicodeEncodeError:
        return False
