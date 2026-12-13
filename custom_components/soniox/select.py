"""Soniox select platform: the voice."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SonioxConfigEntry
from .catalog import CatalogVoice
from .const import CONF_TTS_VOICE, DEFAULT_TTS_VOICE
from .entity import SonioxSettingEntity
from .options import selected_tts_model

ATTR_VOICES: Final = "voices"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SonioxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the voice for this config entry."""
    async_add_entities(
        [SonioxVoiceSelect(entry, SelectEntityDescription(key=CONF_TTS_VOICE))]
    )


def _voice_details(voice: CatalogVoice) -> dict[str, Any]:
    """Return what a person can choose a voice by."""
    accent, character = voice.traits
    summary = ", ".join(
        part
        for part in (
            voice.gender,
            f"{accent} accent" if accent else "",
            character,
            "custom" if voice.custom else "",
        )
        if part
    )
    return {
        "name": voice.name,
        "gender": voice.gender,
        "accent": accent,
        "character": character,
        "description": voice.accent,
        "label": f"{voice.name} — {summary}" if summary else voice.name,
        "available": True,
    }


def _missing_voice_details(voice_id: str) -> dict[str, Any]:
    """Return the details of a saved voice that the catalog does not hold."""
    return {
        "name": voice_id,
        "gender": "",
        "accent": "",
        "character": "",
        "description": "",
        "label": f"{voice_id} — not in Soniox's list",
        "available": False,
    }


class SonioxVoiceSelect(SonioxSettingEntity, SelectEntity):
    """The voice that speaks when a request does not name one.

    The state is the voice's id, the value that Soniox takes. The attribute
    ``voices`` says for each id what it sounds like.
    """

    _unrecorded_attributes = frozenset({ATTR_VOICES})

    @property
    def current_option(self) -> str:
        """Return the saved voice, also one that Soniox no longer lists."""
        return self._entry.options.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE)

    @property
    def options(self) -> list[str]:
        """Return the voices of the chosen model, and the saved one."""
        return list(self._voices())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Describe each voice."""
        return {ATTR_VOICES: self._voices()}

    async def async_select_option(self, option: str) -> None:
        """Speak with another voice from the next request on."""
        self._async_set_option(option)

    def _voices(self) -> dict[str, dict[str, Any]]:
        """Return the details of every voice, in Soniox's order.

        A saved voice that is missing stays in the list, marked, so the entity
        shows what is set instead of nothing.
        """
        model = selected_tts_model(self._entry)
        voices = {
            voice.voice_id: _voice_details(voice)
            for voice in (model.voices + model.custom_voices if model else ())
        }
        saved = self.current_option
        if saved not in voices:
            voices[saved] = _missing_voice_details(saved)
        return voices
