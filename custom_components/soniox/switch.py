"""Soniox switch platform: settings that are on or off."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SonioxConfigEntry
from .const import (
    CONF_STT_LANGUAGE_IDENTIFICATION,
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_WAKE_WORD_GUARD,
    CONF_TTS_MQTT_REPLY_TIMINGS,
    CONF_TTS_REDUCE_SILENCE,
    DEFAULT_STT_LANGUAGE_IDENTIFICATION,
    DEFAULT_STT_MQTT_LIVE_WORDS,
    DEFAULT_STT_WAKE_WORD_GUARD,
    DEFAULT_TTS_MQTT_REPLY_TIMINGS,
    DEFAULT_TTS_REDUCE_SILENCE,
)
from .entity import SonioxSettingEntity
from .options import can_reduce_silence


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SonioxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the on/off settings for this config entry."""
    async_add_entities(
        [
            SonioxReduceSilenceSwitch(
                entry, CONF_TTS_REDUCE_SILENCE, DEFAULT_TTS_REDUCE_SILENCE
            ),
            SonioxSwitch(
                entry,
                CONF_STT_LANGUAGE_IDENTIFICATION,
                DEFAULT_STT_LANGUAGE_IDENTIFICATION,
            ),
            SonioxSwitch(entry, CONF_STT_WAKE_WORD_GUARD, DEFAULT_STT_WAKE_WORD_GUARD),
            SonioxSwitch(entry, CONF_STT_MQTT_LIVE_WORDS, DEFAULT_STT_MQTT_LIVE_WORDS),
            SonioxSwitch(
                entry, CONF_TTS_MQTT_REPLY_TIMINGS, DEFAULT_TTS_MQTT_REPLY_TIMINGS
            ),
        ]
    )


class SonioxSwitch(SonioxSettingEntity, SwitchEntity):
    """An on/off setting."""

    def __init__(self, entry: SonioxConfigEntry, option: str, default: bool) -> None:
        super().__init__(entry, SwitchEntityDescription(key=option))
        self._default = default

    @property
    def is_on(self) -> bool:
        """Return the saved value."""
        return bool(self._entry.options.get(self.entity_description.key, self._default))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch the setting on from the next request on."""
        self._async_set_option(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the setting off from the next request on."""
        self._async_set_option(False)


class SonioxReduceSilenceSwitch(SonioxSwitch):
    """Shorter pauses between the words, for a model that can do it."""

    @property
    def available(self) -> bool:
        """Return False unless Soniox says that the model supports it."""
        return can_reduce_silence(self._entry)
