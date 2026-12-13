"""Helpers shared by the tests of the setting entities and the live options."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from homeassistant.components.assist_pipeline.pipeline import (
    async_get_pipelines,
    async_update_pipeline,
)
from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechToTextEntity,
)
from homeassistant.components.tts import DATA_TTS_MANAGER, TextToSpeechEntity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_REGION,
    DOMAIN,
    REGION_US,
    endpoints_for_region,
)

# The example list of voices in Soniox's API reference, for a model that
# supports speed and silence reduction (tts-rt-v2) and one that supports
# neither (tts-rt-v1).
REFERENCE_MODELS = "models_reference_payload.json"

# 0.1 s of the 16 kHz mono 16-bit PCM that Assist streams.
CHUNK = bytes(3200)


def reference_models() -> dict[str, Any]:
    """Return the reference payload, for a test that changes it."""
    path = Path(__file__).parent / "fixtures" / REFERENCE_MODELS
    return json.loads(path.read_text(encoding="utf-8"))


async def load_entry(
    hass, mock_catalog, options=None, *, models=REFERENCE_MODELS
) -> MockConfigEntry:
    """Set up one config entry with its options and a mocked catalog."""
    mock_catalog(models)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_API_KEY: "test-api-key", CONF_REGION: REGION_US},
        options=dict(options or {}),
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    if DATA_TTS_MANAGER in hass.data:
        # The file cache lives in a shared directory that survives test runs.
        hass.data[DATA_TTS_MANAGER].use_file_cache = False
    return entry


def speech_entities(hass):
    """Return the realtime STT, async STT and TTS entity objects."""
    entities = [
        entity
        for platform in hass.data[DATA_ENTITY_PLATFORM][DOMAIN]
        for entity in platform.entities.values()
    ]
    stt = [e for e in entities if isinstance(e, SpeechToTextEntity)]
    return (
        next(e for e in stt if e._mode == "realtime"),
        next(e for e in stt if e._mode == "async"),
        next(e for e in entities if isinstance(e, TextToSpeechEntity)),
    )


def setting_id(hass, entry, domain: str, option: str) -> str:
    """Return the entity id of an option's entity, found by its unique id."""
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}-{option}"
    )
    assert entity_id is not None, f"no {domain} entity for {option}"
    return entity_id


async def pair_pipeline(hass, stt_id: str, tts_id: str, **changes) -> None:
    """Make the Assist pipeline use this entry's entities for both engines."""
    assert await async_setup_component(hass, "homeassistant", {}) is True
    assert await async_setup_component(hass, "assist_pipeline", {}) is True
    await hass.async_block_till_done()
    for pipeline in async_get_pipelines(hass):
        await async_update_pipeline(
            hass,
            pipeline,
            stt_engine=stt_id,
            stt_language="en",
            tts_engine=tts_id,
            tts_language="en",
            **changes,
        )


def metadata(language: str = "en") -> SpeechMetadata:
    """Return what Assist tells about the audio."""
    return SpeechMetadata(
        language=language,
        format=AudioFormats.WAV,
        codec=AudioCodecs.PCM,
        bit_rate=AudioBitRates.BITRATE_16,
        sample_rate=AudioSampleRates.SAMPLERATE_16000,
        channel=AudioChannels.CHANNEL_MONO,
    )


async def audio(*chunks: bytes):
    """Yield chunks as a satellite does."""
    for chunk in chunks or (CHUNK,):
        yield chunk


async def until(condition, timeout: float = 3) -> None:
    """Wait until condition() is true."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


def tts_url() -> str:
    """Return the address of Soniox's TTS websocket."""
    return endpoints_for_region(REGION_US).tts_websocket_url


def stt_url() -> str:
    """Return the address of Soniox's realtime STT websocket."""
    return endpoints_for_region(REGION_US).stt_websocket_url


def mock_async_stt(aioclient_mock, during_upload=None) -> str:
    """Mock Soniox's file API; return the address that takes the request."""
    endpoints = endpoints_for_region(REGION_US)

    async def upload(method, url, data):
        if during_upload is not None:
            during_upload()
        return AiohttpClientMockResponse(method, url, json={"id": "file-1"})

    aioclient_mock.post(endpoints.stt_files_url, side_effect=upload)
    aioclient_mock.post(endpoints.stt_transcriptions_url, json={"id": "tr-1"})
    job = f"{endpoints.stt_transcriptions_url}/tr-1"
    aioclient_mock.get(job, json={"status": "completed"})
    aioclient_mock.get(f"{job}/transcript", json={"text": "hi"})
    aioclient_mock.delete(job)
    aioclient_mock.delete(f"{endpoints.stt_files_url}/file-1")
    return endpoints.stt_transcriptions_url


def posted(aioclient_mock, url: str) -> list[dict[str, Any]]:
    """Return the bodies posted to an address."""
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if call[0].lower() == "post" and str(call[1]) == url
    ]


def setups(aioclient_mock) -> int:
    """Return how often the entry was set up.

    Only a set-up asks Soniox for the speech-to-text models.
    """
    url = endpoints_for_region(REGION_US).stt_models_url
    return sum(
        1
        for call in aioclient_mock.mock_calls
        if call[0].lower() == "get" and str(call[1]) == url
    )
