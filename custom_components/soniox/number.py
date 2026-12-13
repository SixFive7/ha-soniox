"""Soniox number platform: the speaking speed and the end of speech."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberEntityDescription
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SonioxConfigEntry
from .entity import SonioxSettingEntity
from .options import (
    ENDPOINT_LATENCY_LEVEL,
    ENDPOINT_SENSITIVITY,
    MAX_COMMAND_SECONDS,
    MAX_ENDPOINT_DELAY,
    TTS_SPEED,
    NumberOption,
    selected_tts_model,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SonioxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the numeric settings for this config entry."""
    async_add_entities(
        [
            SonioxSpeedNumber(entry, TTS_SPEED),
            SonioxNumber(entry, MAX_ENDPOINT_DELAY, UnitOfTime.MILLISECONDS),
            SonioxNumber(entry, ENDPOINT_LATENCY_LEVEL),
            SonioxNumber(entry, ENDPOINT_SENSITIVITY),
            SonioxNumber(entry, MAX_COMMAND_SECONDS, UnitOfTime.SECONDS),
        ]
    )


class SonioxNumber(SonioxSettingEntity, NumberEntity):
    """A numeric setting.

    A saved value outside the range is shown as it is; a request uses the
    nearest value inside it.
    """

    def __init__(
        self,
        entry: SonioxConfigEntry,
        option: NumberOption,
        unit: str | None = None,
    ) -> None:
        super().__init__(
            entry,
            NumberEntityDescription(
                key=option.key,
                native_min_value=option.minimum,
                native_max_value=option.maximum,
                native_step=option.step,
                native_unit_of_measurement=unit,
            ),
        )
        self._option = option

    @property
    def native_value(self) -> float:
        """Return the saved value."""
        return self._option.stored(self._entry.options)

    async def async_set_native_value(self, value: float) -> None:
        """Use another value from the next request on."""
        self._async_set_option(self._option.convert(value))


class SonioxSpeedNumber(SonioxNumber):
    """The speaking speed, within the range of the chosen model."""

    @property
    def available(self) -> bool:
        """Return False for a model that Soniox says has one fixed speed."""
        model = selected_tts_model(self._entry)
        return model is None or model.supports_speed_adjustment

    @property
    def native_min_value(self) -> float:
        """Return the slowest speed of the model."""
        model = selected_tts_model(self._entry)
        return model.speed_min if model else self._option.minimum

    @property
    def native_max_value(self) -> float:
        """Return the fastest speed of the model."""
        model = selected_tts_model(self._entry)
        return model.speed_max if model else self._option.maximum
