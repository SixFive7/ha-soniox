"""The options of a config entry at run time.

The entry's options are the only place where a setting is kept. The
configuration screen, the setting entities and the requests to Soniox all read
them there and take the ranges from here, so they agree.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .catalog import DEFAULT_SPEED_MAX, DEFAULT_SPEED_MIN, CatalogModel
from .const import (
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    CONF_ENDPOINT_SENSITIVITY,
    CONF_MAX_ENDPOINT_DELAY_MS,
    CONF_STT_ASYNC_MODEL,
    CONF_STT_MAX_COMMAND_SECONDS,
    CONF_STT_MODEL,
    CONF_TTS_MODEL,
    CONF_TTS_SPEED,
    CONF_TTS_VOICE,
    DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    DEFAULT_ENDPOINT_SENSITIVITY,
    DEFAULT_MAX_ENDPOINT_DELAY_MS,
    DEFAULT_STT_ASYNC_MODEL,
    DEFAULT_STT_MAX_COMMAND_SECONDS,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_SPEED,
    DEFAULT_TTS_VOICE,
    DOMAIN,
)

if TYPE_CHECKING:
    from . import SonioxConfigEntry


@dataclass(frozen=True)
class NumberOption:
    """A numeric option and its range.

    A whole-number default makes it a whole-number option; any other one is
    kept with two decimals.
    """

    key: str
    default: float
    minimum: float
    maximum: float
    step: float

    def convert(self, value: Any) -> float:
        """Return a value in the form in which it is stored."""
        if isinstance(self.default, int):
            return round(float(value))
        number = round(float(value), 2) + 0.0  # -0.0 becomes 0.0
        if not math.isfinite(number):
            raise ValueError(f"{value} is not a usable number")
        return number

    def stored(self, options: Mapping[str, Any]) -> float:
        """Return the stored value, also one outside the range.

        The default stands in for a value that is no number.
        """
        try:
            return self.convert(options.get(self.key, self.default))
        except (TypeError, ValueError, OverflowError):
            return self.default

    def limited(self, options: Mapping[str, Any]) -> float:
        """Return the value to work with: the stored one, kept in the range."""
        return min(max(self.stored(options), self.minimum), self.maximum)


# Soniox refuses a request with a value outside these three ranges
# (https://soniox.com/docs/stt/rt/endpoint-detection).
MAX_ENDPOINT_DELAY: Final = NumberOption(
    CONF_MAX_ENDPOINT_DELAY_MS, DEFAULT_MAX_ENDPOINT_DELAY_MS, 500, 3000, 100
)
ENDPOINT_LATENCY_LEVEL: Final = NumberOption(
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    0,
    3,
    1,
)
ENDPOINT_SENSITIVITY: Final = NumberOption(
    CONF_ENDPOINT_SENSITIVITY, DEFAULT_ENDPOINT_SENSITIVITY, -1.0, 1.0, 0.1
)
MAX_COMMAND_SECONDS: Final = NumberOption(
    CONF_STT_MAX_COMMAND_SECONDS, DEFAULT_STT_MAX_COMMAND_SECONDS, 5, 60, 1
)
# The range of a model that names none; the catalog gives each model's own.
TTS_SPEED: Final = NumberOption(
    CONF_TTS_SPEED, DEFAULT_TTS_SPEED, DEFAULT_SPEED_MIN, DEFAULT_SPEED_MAX, 0.05
)

# The options that only a reload applies, with their defaults: what a model can
# do is asked from Soniox when the entry is set up. Every other option is read
# again for each request.
RELOAD_OPTIONS: Final[Mapping[str, str]] = {
    CONF_STT_MODEL: DEFAULT_STT_MODEL,
    CONF_STT_ASYNC_MODEL: DEFAULT_STT_ASYNC_MODEL,
    CONF_TTS_MODEL: DEFAULT_TTS_MODEL,
}


def options_updated_signal(entry_id: str) -> str:
    """Return the dispatcher signal for options that changed without a reload."""
    return f"{DOMAIN}_{entry_id}_options_updated"


def selected_tts_model(entry: SonioxConfigEntry) -> CatalogModel | None:
    """Return what the catalog says about the chosen TTS model, if anything."""
    return entry.runtime_data.catalog.models.get(
        entry.options.get(CONF_TTS_MODEL, DEFAULT_TTS_MODEL)
    )


def can_reduce_silence(entry: SonioxConfigEntry) -> bool:
    """Return True when Soniox says that the chosen TTS model supports it.

    With any other model Soniox refuses a request that asks for it.
    """
    model = selected_tts_model(entry)
    return model is not None and model.supports_silence_reduction


def needs_reload(entry: SonioxConfigEntry) -> bool:
    """Return True when the options ask for something the loaded entry lacks.

    That is another model, or a voice that the loaded catalog does not know:
    the configuration screen asks Soniox for the list each time it opens, so it
    can offer a newer voice than the entry has seen.
    """
    loaded = entry.runtime_data.loaded_options
    if any(
        entry.options.get(key, default) != loaded.get(key, default)
        for key, default in RELOAD_OPTIONS.items()
    ):
        return True
    voice = entry.options.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE)
    if voice == loaded.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE):
        return False
    model = selected_tts_model(entry)
    return model is None or all(
        voice != known.voice_id for known in model.voices + model.custom_voices
    )
