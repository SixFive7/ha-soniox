"""An update from 0.3.1-mirror657.2 changes neither the options nor the requests.

The expected requests in fixtures/requests_mirror657_2.json were recorded by
running these same sessions on the code of 0.3.1-mirror657.2. They are compared
as text, so the order and the types of the fields count too. One thing differs:
.2 sent the API key in the first message of a WebSocket connection, and now it
goes with the connection itself.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_VOICE,
    async_create_stream,
)
from homeassistant.helpers import area_registry as ar

from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    CONF_MAX_ENDPOINT_DELAY_MS,
    CONF_REGION,
    CONF_STT_ASYNC_MODEL,
    CONF_STT_EXTRA_LANGUAGES,
    CONF_STT_HOME_CONTEXT,
    CONF_STT_LANGUAGE_IDENTIFICATION,
    CONF_STT_MAX_COMMAND_SECONDS,
    CONF_STT_MODEL,
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_MQTT_TOPIC,
    CONF_STT_SONIOX_ENDS_TURN,
    CONF_STT_WAKE_WORD_GUARD,
    CONF_TTS_AUDIO_FORMAT,
    CONF_TTS_LANGUAGE,
    CONF_TTS_MODEL,
    CONF_TTS_SAMPLE_RATE,
    CONF_TTS_SPEED,
    CONF_TTS_VOICE,
    REGION_US,
)

from .helpers import (
    audio,
    load_entry,
    metadata,
    mock_async_stt,
    pair_pipeline,
    posted,
    speech_entities,
    stt_url,
    tts_url,
    until,
)

RECORDED = Path(__file__).parent / "fixtures" / "requests_mirror657_2.json"
KEY_IN_THE_FIRST_MESSAGE = '"api_key": "test-api-key", '

# A full set of options as the configuration screen of 0.3.1-mirror657.2 saves
# them.
SAVED = {
    CONF_STT_MODEL: "stt-rt-v6",
    CONF_STT_ASYNC_MODEL: "stt-async-v6",
    CONF_STT_EXTRA_LANGUAGES: ["en"],
    CONF_STT_LANGUAGE_IDENTIFICATION: True,
    CONF_MAX_ENDPOINT_DELAY_MS: 1500,
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: 2,
    CONF_STT_SONIOX_ENDS_TURN: True,
    CONF_STT_MAX_COMMAND_SECONDS: 15,
    CONF_STT_WAKE_WORD_GUARD: True,
    CONF_STT_HOME_CONTEXT: True,
    CONF_STT_MQTT_LIVE_WORDS: True,
    CONF_STT_MQTT_TOPIC: "soniox/live",
    CONF_TTS_MODEL: "tts-rt-v2",
    CONF_TTS_VOICE: "Arthur",
    CONF_TTS_LANGUAGE: "nl",
    CONF_TTS_AUDIO_FORMAT: "wav",
    CONF_TTS_SAMPLE_RATE: 48000,
    CONF_TTS_SPEED: 1.0,
}


def _as_text(messages: list) -> list[str]:
    """Return messages as JSON text, with numbered instead of random ids."""
    ids: dict[str, str] = {}
    lines = []
    for message in messages:
        if isinstance(message, bytes):
            lines.append(f"<{len(message)} bytes of audio>")
            continue
        if isinstance(message, dict) and "stream_id" in message:
            number = ids.setdefault(message["stream_id"], f"stream-{len(ids) + 1}")
            message = {**message, "stream_id": number}
        lines.append(json.dumps(message, ensure_ascii=False))
    return lines


async def _synthesize(hass, mock_soniox_ws, tts, options: dict) -> list[str]:
    """Speak through Home Assistant's own text-to-speech path."""
    ws = mock_soniox_ws([{"terminated": True}], url=tts_url())
    stream = async_create_stream(
        hass, engine=tts.entity_id, language="nl", options=options
    )
    stream.async_set_message("Hallo.")
    await until(lambda: any(isinstance(m, dict) and m.get("text_end") for m in ws.sent))
    await hass.async_block_till_done()
    return _as_text(ws.sent)


async def record(
    hass, mock_catalog, aioclient_mock, mock_soniox_ws, options: dict
) -> dict[str, object]:
    """Run one session of every kind; return everything that went to Soniox."""
    entry = await load_entry(hass, mock_catalog, options)
    realtime, async_, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id)
    ar.async_get(hass).async_create("Kitchen")
    # An exposed entity, for the home context terms.
    hass.states.async_set("light.ceiling", "on", {"friendly_name": "Ceiling"})

    # A voice turn, which opens the warm connection for the reply.
    hold = asyncio.Event()
    warm = mock_soniox_ws([hold], url=tts_url())
    heard = {"tokens": [{"text": "hallo", "is_final": True}], "finished": True}
    turn = mock_soniox_ws([heard], url=stt_url())
    await realtime.async_process_audio_stream(metadata("nl"), audio())
    await until(lambda: warm.sent)
    recorded = {
        "realtime speech-to-text": _as_text(turn.sent),
        "warm connection": _as_text(warm.sent),
    }
    await entry.runtime_data.tts_pool.async_shutdown()

    address = mock_async_stt(aioclient_mock)
    await async_.async_process_audio_stream(metadata("nl"), audio())
    recorded["async speech-to-text"] = _as_text(posted(aioclient_mock, address))

    # A format that Soniox makes itself, so Home Assistant needs no ffmpeg.
    recorded["text-to-speech, voice from the options"] = await _synthesize(
        hass, mock_soniox_ws, tts, {ATTR_PREFERRED_FORMAT: "flac"}
    )
    recorded["text-to-speech, voice from the request"] = await _synthesize(
        hass,
        mock_soniox_ws,
        tts,
        {ATTR_VOICE: "Nina", ATTR_PREFERRED_FORMAT: "mp3"},
    )
    # These decide the key under which Home Assistant caches the audio.
    recorded["default options"] = json.dumps(tts.default_options)
    assert await hass.config_entries.async_unload(entry.entry_id) is True
    return recorded


@pytest.mark.parametrize(
    ("name", "options"),
    [("saved options", SAVED), ("no options", {})],
    ids=["saved", "none"],
)
async def test_requests_are_the_ones_of_mirror657_2(
    hass, mock_catalog, aioclient_mock, mock_soniox_ws, name, options
):
    """Without a change of an option, Soniox gets the same requests."""
    recorded = await record(hass, mock_catalog, aioclient_mock, mock_soniox_ws, options)

    expected = json.loads(RECORDED.read_text(encoding="utf-8"))[name]
    for session in (
        "realtime speech-to-text",
        "warm connection",
        "text-to-speech, voice from the options",
        "text-to-speech, voice from the request",
    ):
        first = expected[session][0]
        assert KEY_IN_THE_FIRST_MESSAGE in first
        expected[session][0] = first.replace(KEY_IN_THE_FIRST_MESSAGE, "")
    assert recorded == expected


@pytest.mark.parametrize("options", [SAVED, {}], ids=["saved", "none"])
async def test_an_update_changes_no_stored_value(hass, mock_catalog, options):
    """Loading and unloading the entry leaves its data and options alone."""
    before = json.dumps(options)

    entry = await load_entry(hass, mock_catalog, options)
    loaded = json.dumps(dict(entry.options))
    assert await hass.config_entries.async_unload(entry.entry_id) is True

    assert loaded == before
    assert json.dumps(dict(entry.options)) == before
    assert dict(entry.data) == {
        CONF_API_KEY: "test-api-key",
        CONF_REGION: REGION_US,
    }
    assert entry.version == 3
