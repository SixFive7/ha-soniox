"""The Soniox integration — speech-to-text and text-to-speech via Soniox AI."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .catalog import (
    CatalogAuthError,
    CatalogFetchError,
    SonioxCatalog,
    SttLanguagesByModel,
    async_fetch_catalog,
    async_fetch_stt_languages,
)
from .const import (
    CONF_API_KEY,
    CONF_REGION,
    CONF_STT_ASYNC_MODEL,
    CONF_STT_MODEL,
    CONF_STT_MQTT_SATELLITES,
    CONF_TTS_MODEL,
    CONF_TTS_SAMPLE_RATE,
    DEFAULT_REGION,
    DEFAULT_STT_ASYNC_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_STT_MQTT_SATELLITES,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_SAMPLE_RATE,
    DOMAIN,
    SonioxEndpoints,
    endpoints_for_region,
)
from .options import needs_reload, options_updated_signal
from .pool import SonioxTTSPool

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.NUMBER,
    Platform.SELECT,
    Platform.STT,
    Platform.SWITCH,
    Platform.TTS,
]

_LEGACY_MODELS = {
    "stt-rt-v3": DEFAULT_STT_MODEL,
    "stt-rt-v4": DEFAULT_STT_MODEL,
    "stt-async-v3": DEFAULT_STT_ASYNC_MODEL,
    "stt-async-v4": DEFAULT_STT_ASYNC_MODEL,
    "tts-rt-v1": DEFAULT_TTS_MODEL,
    "tts-rt-v1-preview": DEFAULT_TTS_MODEL,
}

@dataclass(frozen=True)
class SonioxRuntimeData:
    """Per-config-entry runtime state.

    Holds the resolved regional endpoints and the single live catalog
    (models + custom voices) fetched once at config-entry setup.
    """

    endpoints: SonioxEndpoints
    catalog: SonioxCatalog
    # Issue #15: per-model STT languages from GET /v1/models, fetched once at
    # setup beside the TTS catalog so both STT entities filter their hints and
    # advertise their supported languages from the same live snapshot.
    stt_languages: SttLanguagesByModel
    # Issue #8: warm TTS WebSocket pool, opened from STT start, reused by
    # TTS requests, torn down on entry unload.
    tts_pool: SonioxTTSPool
    # The options as they were at setup; see options.needs_reload.
    loaded_options: Mapping[str, Any]


type SonioxConfigEntry = ConfigEntry[SonioxRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: SonioxConfigEntry) -> bool:
    """Set up Soniox from a config entry."""
    endpoints = endpoints_for_region(
        entry.data.get(CONF_REGION, DEFAULT_REGION)
    )
    session = async_get_clientsession(hass)
    try:
        catalog = await async_fetch_catalog(
            session,
            endpoints,
            entry.data[CONF_API_KEY],
        )
        stt_languages = await async_fetch_stt_languages(
            session,
            endpoints,
            entry.data[CONF_API_KEY],
        )
    except CatalogAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except CatalogFetchError as err:
        raise ConfigEntryNotReady(
            f"Could not fetch the Soniox catalog: {err}"
        ) from err
    entry.runtime_data = SonioxRuntimeData(
        endpoints=endpoints,
        catalog=catalog,
        stt_languages=stt_languages,
        # tts_ws_url is passed in (not read from runtime_data): the pool must
        # survive entry.runtime_data being deleted on unload (issue #8 AC6).
        tts_pool=SonioxTTSPool(hass, entry, endpoints.tts_websocket_url),
        loaded_options=entry.options,
    )
    # Before the platforms, so no change is missed while they are set up.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    @callback
    def _async_follow_rename(
        event: Event[er.EventEntityRegistryUpdatedData],
    ) -> None:
        """Keep a voice device chosen for the live words under its new entity id."""
        chosen = entry.options.get(
            CONF_STT_MQTT_SATELLITES, DEFAULT_STT_MQTT_SATELLITES
        )
        old = event.data.get("old_entity_id")
        if old not in chosen:
            return
        new = event.data["entity_id"]
        satellites = [new if satellite == old else satellite for satellite in chosen]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_STT_MQTT_SATELLITES: satellites}
        )

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _async_follow_rename)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Issue #8: unload must cancel every pool task and close every socket so
    # no keepalive/recv task or WebSocket leaks past config-entry teardown.
    entry.async_on_unload(entry.runtime_data.tts_pool.async_shutdown)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: SonioxConfigEntry) -> bool:
    """Migrate old config entries to the current version."""
    if entry.version > 3:
        return False

    data = dict(entry.data)
    options = dict(entry.options)

    if entry.version == 1:
        if (old := options.get(CONF_STT_MODEL)) in _LEGACY_MODELS:
            mapped = _LEGACY_MODELS[old]
            if "async" in old:
                options[CONF_STT_ASYNC_MODEL] = mapped
                options[CONF_STT_MODEL] = DEFAULT_STT_MODEL
            else:
                options[CONF_STT_MODEL] = mapped
        if (old := options.get(CONF_TTS_MODEL)) in _LEGACY_MODELS:
            options[CONF_TTS_MODEL] = _LEGACY_MODELS[old]
        if CONF_TTS_SAMPLE_RATE in options:
            try:
                options[CONF_TTS_SAMPLE_RATE] = int(options[CONF_TTS_SAMPLE_RATE])
            except (TypeError, ValueError):
                options[CONF_TTS_SAMPLE_RATE] = DEFAULT_TTS_SAMPLE_RATE

    if CONF_REGION not in data:
        data[CONF_REGION] = DEFAULT_REGION

    if entry.version < 3:
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, version=3
        )
        _LOGGER.debug("Migrated Soniox config entry %s to version 3", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SonioxConfigEntry) -> bool:
    """Unload a Soniox config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: SonioxConfigEntry) -> None:
    """Apply changed options, without a reload wherever that is possible.

    A reload takes the speech entities away for a moment and breaks off a reply
    that is being spoken. Every request reads the options anew, so for most of
    them the setting entities only have to show the new value. A new API key or
    region needs nothing here: the flow that changes it reloads the entry itself.
    """
    if needs_reload(entry):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    async_dispatcher_send(hass, options_updated_signal(entry.entry_id))
