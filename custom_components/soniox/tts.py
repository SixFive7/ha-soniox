"""Soniox text-to-speech platform."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp
from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_PREFERRED_SAMPLE_BYTES,
    ATTR_PREFERRED_SAMPLE_CHANNELS,
    ATTR_PREFERRED_SAMPLE_RATE,
    ATTR_VOICE,
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    Voice,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SonioxConfigEntry
from .catalog import DEFAULT_SPEED_MAX, DEFAULT_SPEED_MIN
from .const import (
    ATTR_PREFERRED_BITRATE,
    ATTR_REDUCE_SILENCE,
    ATTR_SPEED,
    CONF_STT_MQTT_SATELLITES,
    CONF_TTS_LANGUAGE,
    CONF_TTS_MODEL,
    CONF_TTS_MQTT_REPLY_TIMINGS,
    CONF_TTS_MQTT_REPLY_TOPIC,
    CONF_TTS_REDUCE_SILENCE,
    CONF_TTS_SAMPLE_RATE,
    CONF_TTS_SPEED,
    CONF_TTS_VOICE,
    DEFAULT_STT_MQTT_SATELLITES,
    DEFAULT_TTS_LANGUAGE,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_MQTT_REPLY_TIMINGS,
    DEFAULT_TTS_MQTT_REPLY_TOPIC,
    DEFAULT_TTS_REDUCE_SILENCE,
    DEFAULT_TTS_SAMPLE_RATE,
    DEFAULT_TTS_SPEED,
    DEFAULT_TTS_VOICE,
    SUPPORTED_LANGUAGES,
    tts_unique_id,
)
from .entity import soniox_device_info
from .live_words import mqtt_is_set_up
from .options import can_reduce_silence, selected_tts_model
from .origin import CLAIMED_RUNS, LooksDifferent, UnknownOrigin, replying_satellite
from .reply_timings import TIMED_FORMATS, TIMED_MODELS, ReplyTimings

_LOGGER = logging.getLogger(__name__)

# Map Soniox audio_format → file extension HA expects back.
_EXTENSION_BY_FORMAT = {
    "mp3": "mp3",
    "wav": "wav",
    "pcm_s16le": "pcm",
    "flac": "flac",
    "aac": "aac",
}

# _STREAMABLE_FORMATS revisits #6's wav-preferring bias (issue #7): wav
# guarantees an instant first PCM chunk (progressive playback), but it also
# guarantees an HA-side ffmpeg transcode whenever the consumer prefers
# flac/mp3/aac — HA converts whenever its requested extension differs from
# the engine's (extension != final_extension in tts/__init__.py). For the
# common case the consumer downloads the finished file (stream_response
# false) progressive first-chunk playback never happens and the transcode
# is pure added latency (subprocess spawn + untuned -probesize in HA core).
# So pass the consumer's preferred format straight through when Soniox can
# produce it, and keep wav only as the fallback for formats Soniox cannot
# stream (e.g. ogg/opus containers). The wav tradeoff still exists for
# playback-while-downloading consumers on constrained devices. Soniox emits
# all of those formats natively over the WebSocket.
_STREAMABLE_FORMATS = frozenset(_EXTENSION_BY_FORMAT)
_STREAM_DEFAULT_FORMAT = "wav"
# Soniox takes a bitrate only for the compressed formats (issue #13).
_BITRATE_FORMATS = frozenset({"mp3", "aac"})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SonioxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the Soniox TTS entity for this config entry."""
    async_add_entities([SonioxTTSEntity(entry)])


class SonioxTTSEntity(TextToSpeechEntity):
    """Soniox TTS: streaming WebSocket synthesis only."""

    _attr_has_entity_name = True
    _attr_name = "Text-to-Speech"

    def __init__(self, entry: SonioxConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = tts_unique_id(entry.entry_id)
        self._attr_device_info = soniox_device_info(entry)
        # The pipeline runs that asked for their own reply (origin.py).
        self._claimed_runs: deque[tuple[str, str]] = deque(maxlen=CLAIMED_RUNS)
        # Why reply timings are not published as asked, each reason told once.
        self._warned: set[str] = set()

    @property
    def default_language(self) -> str:
        return self._entry.options.get(CONF_TTS_LANGUAGE, DEFAULT_TTS_LANGUAGE)

    @property
    def supported_languages(self) -> list[str]:
        return SUPPORTED_LANGUAGES

    @property
    def supported_options(self) -> list[str]:
        # HA skips its ffmpeg conversion only when every preferred audio
        # option the client asks for is listed here. Soniox output is mono
        # 16-bit, so a stereo request still gets mono (accepted tradeoff).
        return [
            ATTR_VOICE,
            ATTR_SPEED,
            ATTR_REDUCE_SILENCE,
            ATTR_PREFERRED_FORMAT,
            ATTR_PREFERRED_SAMPLE_RATE,
            ATTR_PREFERRED_SAMPLE_CHANNELS,
            ATTR_PREFERRED_SAMPLE_BYTES,
            ATTR_PREFERRED_BITRATE,
        ]

    @property
    def default_options(self) -> dict[str, Any]:
        # Home Assistant merges these into a request when the request starts,
        # and caches the audio under the result. So a running reply keeps its
        # voice and speed, and a changed setting never plays old audio.
        options = {
            ATTR_VOICE: self._entry.options.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE),
            ATTR_SPEED: self._entry.options.get(CONF_TTS_SPEED, DEFAULT_TTS_SPEED),
        }
        # Only when it changes the audio: without it the key stays the same.
        if can_reduce_silence(self._entry) and self._entry.options.get(
            CONF_TTS_REDUCE_SILENCE, DEFAULT_TTS_REDUCE_SILENCE
        ):
            options[ATTR_REDUCE_SILENCE] = True
        return options

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice]:
        # Soniox voices speak every supported language, so the same list applies.
        # Pull from the pre-parsed live catalog; a miss on the selected model
        # degrades to an empty picker rather than a stale hardcoded list.
        model = selected_tts_model(self._entry)
        voices = model.voices + model.custom_voices if model else ()
        return [Voice(voice_id=v.voice_id, name=v.label) for v in voices]

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Streaming synthesis via the Soniox TTS WebSocket.

        Lets HA pipe text chunks (e.g. from an LLM) and get audio back with
        sub-sentence latency.
        """
        audio_format = self._resolve_stream_format(request.options)
        _LOGGER.debug(
            "Soniox TTS path: WebSocket stream (format=%s)", audio_format
        )
        extension = _EXTENSION_BY_FORMAT[audio_format]
        # Decided here and not in the generator: Home Assistant calls this in
        # the task it starts for the reply, at once, while the pipeline run is
        # still speaking (origin.py). Its ffmpeg conversion may run the
        # generator in another task, later.
        reply = self._plan_reply_timings(audio_format)
        data_gen = self._stream_audio(request, audio_format, reply)
        return TTSAudioResponse(extension=extension, data_gen=data_gen)

    def _plan_reply_timings(self, audio_format: str) -> tuple[str, str | None] | None:
        """Return the topic and the satellite when this reply publishes timings.

        Skipped silently without a set-up MQTT integration, for a format whose
        length cannot be counted, and for a reply that is not surely for one of
        the chosen voice devices; with a warning, once, for a model that is not
        known to give the times, and for pipeline runs that look different. A
        failure here must never fail the reply.
        """
        options = self._entry.options
        if not options.get(CONF_TTS_MQTT_REPLY_TIMINGS, DEFAULT_TTS_MQTT_REPLY_TIMINGS):
            return None
        if not mqtt_is_set_up(self.hass):
            return None
        try:
            model = options.get(CONF_TTS_MODEL, DEFAULT_TTS_MODEL)
            if model not in TIMED_MODELS:
                self._warn_once(
                    "Soniox reply timings are not published: Soniox's model %s is "
                    "not known to give the times of the characters",
                    str(model),
                )
                return None
            satellites = options.get(
                CONF_STT_MQTT_SATELLITES, DEFAULT_STT_MQTT_SATELLITES
            )
            # Also for a reply that publishes nothing, such as one in a format
            # that cannot be counted: the run's own reply claims the run, so that
            # what a tool says meanwhile is not taken for it (origin.py).
            try:
                satellite = replying_satellite(
                    self.hass, self.entity_id, self._claimed_runs
                )
            except UnknownOrigin as err:
                if isinstance(err, LooksDifferent):
                    self._warn_once(
                        "Soniox reply timings are not published for the chosen "
                        "voice devices, and name no voice device otherwise: Home "
                        "Assistant does not show for which device a reply is: %s",
                        str(err),
                    )
                else:
                    _LOGGER.debug(
                        "Soniox reply timings: Home Assistant does not show for "
                        "which voice device this reply is: %s",
                        err,
                    )
                if satellites:
                    return None
                satellite = None
            if audio_format not in TIMED_FORMATS:
                return None
            if satellites and satellite not in satellites:
                return None
            topic = (
                options.get(CONF_TTS_MQTT_REPLY_TOPIC) or DEFAULT_TTS_MQTT_REPLY_TOPIC
            )
            return topic, satellite
        except Exception as err:  # noqa: BLE001 — the timings must never break TTS
            _LOGGER.debug("Soniox reply timings could not be started: %s", err)
            return None

    def _warn_once(self, message: str, reason: str) -> None:
        """Log why reply timings are not published as asked, each reason once."""
        if reason not in self._warned:
            self._warned.add(reason)
            _LOGGER.warning(message, reason)

    def _start_reply_timings(
        self, plan: tuple[str, str | None], options: dict[str, Any]
    ) -> ReplyTimings | None:
        """Start publishing the reply's timings; None when that fails."""
        topic, satellite = plan
        try:
            return ReplyTimings(
                self.hass, self._entry, topic, self.entity_id, satellite, options
            )
        except Exception as err:  # noqa: BLE001 — the timings must never break TTS
            _LOGGER.debug("Soniox reply timings could not be started: %s", err)
            return None

    def _resolve_stream_format(self, options: dict[str, Any]) -> str:
        """Request the consumer's preferred format when Soniox makes it natively.

        HA's tts manager skips its ffmpeg conversion exactly when the format we
        stream back matches the consumer's requested extension, so a native
        match (flac satellite, mp3 tts.speak) avoids the transcode entirely.
        Only formats Soniox cannot produce over the WebSocket fall back to wav
        (see _STREAMABLE_FORMATS for the progressive-playback tradeoff).
        """
        preferred = options.get(ATTR_PREFERRED_FORMAT)
        if preferred == "pcm":
            preferred = "pcm_s16le"
        if isinstance(preferred, str) and preferred in _STREAMABLE_FORMATS:
            return preferred
        return _STREAM_DEFAULT_FORMAT

    def _resolve_sample_rate(self, options: dict[str, Any]) -> int:
        preferred = options.get(ATTR_PREFERRED_SAMPLE_RATE)
        if preferred:
            try:
                return int(preferred)
            except (TypeError, ValueError):
                pass
        return int(
            self._entry.options.get(CONF_TTS_SAMPLE_RATE, DEFAULT_TTS_SAMPLE_RATE)
        )

    def _resolve_bitrate(self, options: dict[str, Any]) -> int | None:
        """Resolve the preferred bitrate in bps.

        HA and ESPHome give the bitrate in kbit/s while Soniox takes bps.
        """
        preferred = options.get(ATTR_PREFERRED_BITRATE)
        if preferred is None:
            return None
        try:
            return int(preferred) * 1000
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Soniox TTS invalid bitrate value: %r",
                preferred,
            )
            return None

    def _resolve_speed(self, options: dict[str, Any]) -> float | None:
        """Resolve the effective Soniox speed.

        Returns None when the selected model lacks speed adjustment (speed not
        sent). Clamps the per-request ATTR_SPEED value, else the CONF_TTS_SPEED
        option default, to the model's speed_min/speed_max. Missing catalog model
        entry ⇒ fall back to the payload default bounds (catalog defaults
        0.7/1.3 surface through CatalogModel when the payload omits bounds).
        """
        model = selected_tts_model(self._entry)
        if model is not None and not model.supports_speed_adjustment:
            return None

        try:
            speed = float(
                options.get(
                    ATTR_SPEED,
                    self._entry.options.get(CONF_TTS_SPEED, DEFAULT_TTS_SPEED),
                )
            )
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Soniox TTS invalid speed value: %r", options.get(ATTR_SPEED)
            )
            return None

        speed_min = model.speed_min if model is not None else DEFAULT_SPEED_MIN
        speed_max = model.speed_max if model is not None else DEFAULT_SPEED_MAX
        return max(speed_min, min(speed_max, speed))

    def _resolve_reduce_silence(self, options: dict[str, Any]) -> bool:
        """Return True when the request is to have shorter pauses.

        Only the request itself counts, not the saved setting: that is already
        in `default_options`, and a setting that changed since would put this
        audio in Home Assistant's cache under the wrong key.
        """
        wanted = options.get(ATTR_REDUCE_SILENCE)
        if isinstance(wanted, str):  # from the address of a media source
            wanted = wanted.strip().lower() in ("true", "yes", "on", "1")
        return bool(wanted) and can_reduce_silence(self._entry)

    async def _stream_audio(
        self,
        request: TTSAudioRequest,
        audio_format: str,
        reply: tuple[str, str | None] | None = None,
    ) -> AsyncGenerator[bytes]:
        """Stream through the entry's warm TTS pool (issue #8).

        All WebSocket protocol work (dial, per-stream config, text pump, frame
        demux, keepalive) now lives in ``pool.SonioxTTSPool``; this entity only
        resolves the per-stream options. Connection failures keep today's
        wording so assist pipelines surface the same error as before. With
        ``reply`` (the topic and the satellite), Soniox is asked for the times
        of the characters, and they are published; the timings start here, so
        that whatever ends the reply ends them too.
        """
        options = self._stream_options(request, audio_format)
        timings = None
        # The model is checked again, as it goes to Soniox: another model may
        # refuse the request for the times.
        if reply is not None and options.get("model") in TIMED_MODELS:
            timings = self._start_reply_timings(reply, options)
            if timings is not None:
                options["return_timestamps"] = True
        reason: str | None = "failed"
        try:
            async for chunk in self._entry.runtime_data.tts_pool.stream(
                options=options,
                message_gen=request.message_gen,
                timings=timings,
            ):
                yield chunk
            reason = None
        except (asyncio.CancelledError, GeneratorExit):
            reason = "cancelled"
            raise
        except aiohttp.ClientError as err:
            raise HomeAssistantError(
                f"Soniox TTS streaming connection failed: {err}"
            ) from err
        finally:
            if timings is not None:
                timings.end(reason)

    def _stream_options(
        self, request: TTSAudioRequest, audio_format: str
    ) -> dict[str, Any]:
        """Resolve the per-stream config for a streaming request."""
        model = self._entry.options.get(CONF_TTS_MODEL, DEFAULT_TTS_MODEL)
        voice = request.options.get(
            ATTR_VOICE,
            self._entry.options.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE),
        )
        language = (request.language or self.default_language).split("-", 1)[0].lower()
        options: dict[str, Any] = {
            "model": model,
            "language": language,
            "voice": voice,
            "audio_format": audio_format,
            "sample_rate": self._resolve_sample_rate(request.options),
        }
        if audio_format in _BITRATE_FORMATS:
            if (bitrate := self._resolve_bitrate(request.options)) is not None:
                options["bitrate"] = bitrate
        if (speed := self._resolve_speed(request.options)) is not None:
            options["speed"] = speed
        if self._resolve_reduce_silence(request.options):
            options["reduce_silence"] = True
        return options
