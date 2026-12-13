"""What the entities of a Soniox config entry share."""

from __future__ import annotations

from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity, EntityDescription

from . import SonioxConfigEntry
from .const import CONF_REGION, DEFAULT_REGION, DOMAIN, REGION_LABELS
from .options import options_updated_signal


def soniox_device_info(entry: SonioxConfigEntry) -> DeviceInfo:
    """Return the one device that holds every entity of the entry."""
    region = entry.data.get(CONF_REGION, DEFAULT_REGION)
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=f"Soniox ({REGION_LABELS.get(region, REGION_LABELS[DEFAULT_REGION])})",
        manufacturer="Soniox",
        model="Speech AI",
        entry_type=DeviceEntryType.SERVICE,
    )


class SonioxSettingEntity(Entity):
    """One option of the config entry, for anyone who may control entities.

    The configuration screen is for administrators only. The entity keeps no
    value of its own: it shows the entry's option, whoever changed it, and
    writes a new value there. The description's key is the option's key.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, entry: SonioxConfigEntry, description: EntityDescription
    ) -> None:
        self.entity_description = description
        self._entry = entry
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry.entry_id}-{description.key}"
        self._attr_device_info = soniox_device_info(entry)

    async def async_added_to_hass(self) -> None:
        """Follow every change of the options."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                options_updated_signal(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    @callback
    def _async_set_option(self, value: Any) -> None:
        """Store a new value for the option.

        Nothing is awaited between reading and replacing the options, so of
        several changes in quick succession none undoes another one. Home
        Assistant tells the entities at once and writes its storage once, a
        second after the last change.
        """
        self.hass.config_entries.async_update_entry(
            self._entry,
            options={**self._entry.options, self.entity_description.key: value},
        )
