"""Options that change while the integration runs.

A change counts from the next request on and takes no reload of the config
entry, so the speech entities stay and a running request goes on. Only another
model takes one. A voice turn and a reply keep the values they started with.
"""

from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import patch

import pytest
from homeassistant.components import assist_pipeline
from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_VOICE,
    async_create_stream,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.soniox import pool as soniox_pool
from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    CONF_ENDPOINT_SENSITIVITY,
    CONF_MAX_ENDPOINT_DELAY_MS,
    CONF_REGION,
    CONF_STT_ASYNC_MODEL,
    CONF_STT_EXTRA_LANGUAGES,
    CONF_STT_HOME_CONTEXT,
    CONF_STT_LANGUAGE_IDENTIFICATION,
    CONF_STT_MAX_COMMAND_SECONDS,
    CONF_STT_MODEL,
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_MQTT_SATELLITES,
    CONF_STT_MQTT_TOPIC,
    CONF_STT_SONIOX_ENDS_TURN,
    CONF_STT_WAKE_WORD_GUARD,
    CONF_TTS_AUDIO_FORMAT,
    CONF_TTS_LANGUAGE,
    CONF_TTS_MODEL,
    CONF_TTS_MQTT_REPLY_TIMINGS,
    CONF_TTS_MQTT_REPLY_TOPIC,
    CONF_TTS_REDUCE_SILENCE,
    CONF_TTS_SAMPLE_RATE,
    CONF_TTS_SPEED,
    CONF_TTS_VOICE,
    REGION_US,
)

from .helpers import (
    CHUNK,
    audio,
    load_entry,
    metadata,
    mock_async_stt,
    pair_pipeline,
    posted,
    reference_models,
    setting_id,
    setups,
    speech_entities,
    stt_url,
    tts_url,
    until,
)

# Every option of the configuration screen, with a value that is not the
# default, and whether the entry is reloaded for it.
OPTIONS = {
    CONF_STT_MODEL: ("stt-rt-v7", True),
    CONF_STT_ASYNC_MODEL: ("stt-async-v7", True),
    CONF_STT_EXTRA_LANGUAGES: (["nl"], False),
    CONF_STT_LANGUAGE_IDENTIFICATION: (True, False),
    CONF_MAX_ENDPOINT_DELAY_MS: (1500, False),
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: (2, False),
    CONF_ENDPOINT_SENSITIVITY: (0.3, False),
    CONF_STT_SONIOX_ENDS_TURN: (False, False),
    CONF_STT_MAX_COMMAND_SECONDS: (20, False),
    CONF_STT_WAKE_WORD_GUARD: (False, False),
    CONF_STT_HOME_CONTEXT: (True, False),
    CONF_STT_MQTT_LIVE_WORDS: (True, False),
    CONF_STT_MQTT_SATELLITES: (["assist_satellite.kitchen"], False),
    CONF_STT_MQTT_TOPIC: ("kitchen/words", False),
    CONF_TTS_MODEL: ("tts-rt-v1", True),
    CONF_TTS_VOICE: ("Arthur", False),
    CONF_TTS_LANGUAGE: ("nl", False),
    CONF_TTS_AUDIO_FORMAT: ("wav", False),
    CONF_TTS_SAMPLE_RATE: (48000, False),
    CONF_TTS_SPEED: (1.1, False),
    CONF_TTS_REDUCE_SILENCE: (True, False),
    CONF_TTS_MQTT_REPLY_TIMINGS: (True, False),
    CONF_TTS_MQTT_REPLY_TOPIC: ("display/reply", False),
}


def _change(hass, entry, options: dict) -> None:
    """Change options as a setting entity or the configuration screen does."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})


def _requests(ws) -> list[dict]:
    """Return what opened each text-to-speech stream that was given text.

    So without the stream that only keeps a connection warm; the stream ids,
    which are random, are left out.
    """
    spoken = {message["stream_id"] for message in ws.sent if "text" in message}
    return [
        {key: value for key, value in message.items() if key != "stream_id"}
        for message in ws.sent
        if "model" in message and message["stream_id"] in spoken
    ]


def _speaks(config: dict) -> tuple:
    """Return how a text-to-speech request wants to sound."""
    return config["voice"], config["speed"], config.get("reduce_silence", False)


async def _set(hass, entity_id: str, service: str, **data) -> None:
    """Set a setting entity through its own service."""
    await hass.services.async_call(
        entity_id.partition(".")[0],
        service,
        {"entity_id": entity_id, **data},
        blocking=True,
    )


# -- what takes a reload -------------------------------------------------------


async def test_the_table_holds_every_option(hass, mock_catalog):
    """A new option has to say here whether it takes a reload."""
    entry = await load_entry(hass, mock_catalog)

    flow = await hass.config_entries.options.async_init(entry.entry_id)

    assert {field.schema for field in flow["data_schema"].schema} == set(OPTIONS)


@pytest.mark.parametrize("option", OPTIONS)
async def test_only_another_model_reloads_the_entry(
    hass, mock_catalog, aioclient_mock, option
):
    """No entity becomes unavailable for any other option, not for a moment."""
    entry = await load_entry(hass, mock_catalog)
    before = speech_entities(hass)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    value, reloads = OPTIONS[option]

    _change(hass, entry, {option: value})
    await hass.async_block_till_done()

    gone = {
        change.data["entity_id"]
        for change in changes
        if (state := change.data["new_state"]) is None
        or state.state == STATE_UNAVAILABLE
    }
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.options) == {option: value}
    if reloads:
        assert setups(aioclient_mock) == 2
        assert {entity.entity_id for entity in before} <= gone
    else:
        assert setups(aioclient_mock) == 1
        assert gone == set()
        assert speech_entities(hass) == before


async def test_the_same_options_again_do_nothing(hass, mock_catalog, aioclient_mock):
    """Such as the configuration screen saved without a change."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_VOICE: "Arthur"})
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    _change(hass, entry, {CONF_TTS_VOICE: "Arthur"})
    # The default, saved for the first time, is no other model.
    _change(hass, entry, {CONF_TTS_MODEL: "tts-rt-v2"})
    await hass.async_block_till_done()

    assert setups(aioclient_mock) == 1
    assert changes == []


async def test_a_voice_the_entry_has_not_seen_reloads_it(
    hass, mock_catalog, aioclient_mock
):
    """The configuration screen reads Soniox's list anew; the entry follows."""
    entry = await load_entry(hass, mock_catalog)
    voice = setting_id(hass, entry, "select", CONF_TTS_VOICE)
    assert "Newcomer" not in hass.states.get(voice).attributes["options"]
    models = reference_models()
    models["models"][0]["voices"].append(
        {"id": "Newcomer", "gender": "female", "description": "A new voice"}
    )
    aioclient_mock.clear_requests()
    mock_catalog(models)

    _change(hass, entry, {CONF_TTS_VOICE: "Newcomer"})
    await hass.async_block_till_done()

    assert setups(aioclient_mock) == 1
    state = hass.states.get(voice)
    assert state.state == "Newcomer"
    assert state.attributes["voices"]["Newcomer"]["available"] is True


async def test_a_voice_that_soniox_does_not_know_reloads_once(
    hass, mock_catalog, aioclient_mock
):
    """No loop: the entry then runs with it, marked as not in the list."""
    entry = await load_entry(hass, mock_catalog)

    _change(hass, entry, {CONF_TTS_VOICE: "Nobody"})
    await hass.async_block_till_done()
    _change(hass, entry, {CONF_TTS_SPEED: 1.1})
    await hass.async_block_till_done()

    assert setups(aioclient_mock) == 2
    state = hass.states.get(setting_id(hass, entry, "select", CONF_TTS_VOICE))
    assert state.state == "Nobody"
    assert state.attributes["voices"]["Nobody"]["available"] is False


@pytest.mark.parametrize(
    ("change", "times"),
    [({CONF_TTS_VOICE: "Arthur"}, 1), ({CONF_TTS_MODEL: "tts-rt-v1"}, 2)],
    ids=["voice", "model"],
)
async def test_a_change_during_the_set_up_is_not_missed(
    hass, mock_catalog, aioclient_mock, monkeypatch, change, times
):
    """The first entities can be set before the last platform is ready."""
    forward = hass.config_entries.async_forward_entry_setups

    async def forward_and_change(entry, platforms):
        await forward(entry, platforms)
        _change(hass, entry, change)

    monkeypatch.setattr(
        hass.config_entries, "async_forward_entry_setups", forward_and_change
    )

    entry = await load_entry(hass, mock_catalog)

    voice = hass.states.get(setting_id(hass, entry, "select", CONF_TTS_VOICE))
    assert voice.state == change.get(CONF_TTS_VOICE, "Maya")
    assert len(voice.attributes["options"]) == (29 if times == 1 else 2)
    assert setups(aioclient_mock) == times


async def test_another_api_key_reloads_the_entry_once(
    hass, mock_catalog, aioclient_mock
):
    """The flow that changes the key or the region reloads the entry itself."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_VOICE: "Arthur"})
    flow = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_API_KEY: "another-key", CONF_REGION: REGION_US}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_API_KEY] == "another-key"
    assert dict(entry.options) == {CONF_TTS_VOICE: "Arthur"}
    assert entry.state is ConfigEntryState.LOADED
    assert setups(aioclient_mock) == 2


# -- a running voice turn ------------------------------------------------------

TURN_BEFORE = {
    CONF_STT_EXTRA_LANGUAGES: ["de"],
    CONF_STT_LANGUAGE_IDENTIFICATION: True,
    CONF_MAX_ENDPOINT_DELAY_MS: 1000,
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: 1,
    CONF_ENDPOINT_SENSITIVITY: 0.2,
    CONF_STT_MAX_COMMAND_SECONDS: 5,
    CONF_STT_WAKE_WORD_GUARD: True,
    CONF_STT_MQTT_LIVE_WORDS: True,
    CONF_STT_MQTT_TOPIC: "words/before",
}
TURN_AFTER = {
    CONF_STT_EXTRA_LANGUAGES: [],
    CONF_STT_LANGUAGE_IDENTIFICATION: False,
    CONF_MAX_ENDPOINT_DELAY_MS: 2500,
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: 3,
    CONF_ENDPOINT_SENSITIVITY: 0.0,
    CONF_STT_MAX_COMMAND_SECONDS: 9,
    CONF_STT_WAKE_WORD_GUARD: False,
    CONF_STT_MQTT_LIVE_WORDS: False,
    CONF_STT_MQTT_TOPIC: "words/after",
}


@pytest.fixture
def published(hass):
    """Make MQTT look set up; return what the live words publish."""
    messages: list[tuple[str, str]] = []

    async def publish(hass, topic, payload, *args, **kwargs):
        messages.append((topic, json.loads(payload)["type"]))

    with patch("homeassistant.components.mqtt.async_publish", new=publish):
        hass.config.components.add("mqtt")
        yield messages


async def _long_audio():
    """Yield 20 s of audio and let Soniox's side run in between."""
    for _ in range(200):
        yield CHUNK
        await asyncio.sleep(0)


def _seconds(ws) -> float:
    """Return how much audio a session has sent to Soniox."""
    return sum(len(item) for item in ws.sent if isinstance(item, bytes)) / 32000


def _after_the_audio(frame: dict):
    """Script a frame for when the session has ended the audio."""

    async def script(ws):
        await until(lambda: "" in ws.sent)
        return frame

    return script


async def test_a_running_turn_keeps_its_settings(
    hass, mock_catalog, mock_soniox_ws, published
):
    """Everything changes while the connection is made; the next turn has it."""
    entry = await load_entry(hass, mock_catalog, TURN_BEFORE)
    realtime, _, _ = speech_entities(hass)
    heard = {"tokens": [{"text": "hello", "is_final": True}], "finished": True}
    connected = asyncio.Event()
    first = mock_soniox_ws([_after_the_audio(heard)], connect_gate=connected)

    stream = _long_audio()
    turn = asyncio.create_task(realtime.async_process_audio_stream(metadata(), stream))
    await until(lambda: first.url is not None)
    _change(hass, entry, TURN_AFTER)
    connected.set()
    result = await turn
    await stream.aclose()

    assert result.text == "hello"
    assert first.sent[0] == {
        "model": "stt-rt-v6",
        "audio_format": "pcm_s16le",
        "sample_rate": 16000,
        "num_channels": 1,
        "enable_endpoint_detection": True,
        "max_endpoint_delay_ms": 1000,
        "endpoint_latency_adjustment_level": 1,
        "endpoint_sensitivity": 0.2,
        "language_hints": ["en", "de"],
        "enable_language_identification": True,
    }
    assert _seconds(first) == 5
    await until(lambda: ("words/before", "end") in published)
    assert {topic for topic, _ in published} == {"words/before"}

    published.clear()
    second = mock_soniox_ws([_after_the_audio(heard)])
    stream = _long_audio()
    await realtime.async_process_audio_stream(metadata(), stream)
    await stream.aclose()

    assert second.sent[0] == {
        "model": "stt-rt-v6",
        "audio_format": "pcm_s16le",
        "sample_rate": 16000,
        "num_channels": 1,
        "enable_endpoint_detection": True,
        "max_endpoint_delay_ms": 2500,
        "endpoint_latency_adjustment_level": 3,
        "language_hints": ["en"],
    }
    assert _seconds(second) == 9
    await hass.async_block_till_done()
    assert published == []


async def test_a_running_turn_keeps_its_wake_word_guard(
    hass, mock_catalog, mock_soniox_ws
):
    """Switched off in the middle, it still holds this turn, for as long.

    "Ja." right at the start may be the tail of the wake word: with the guard
    on, the session listens on for the longest wait after speech.
    """
    entry = await load_entry(
        hass,
        mock_catalog,
        {CONF_STT_WAKE_WORD_GUARD: True, CONF_MAX_ENDPOINT_DELAY_MS: 1000},
    )
    realtime, _, _ = speech_entities(hass)

    async def leftover(ws):
        """Hear the endpoint after one second of audio."""
        while _seconds(ws) < 1:
            await asyncio.sleep(0)
        return {
            "tokens": [
                {"text": "Ja.", "is_final": True, "end_ms": 300},
                {"text": "<end>", "is_final": True},
            ]
        }

    async def turn(change: dict) -> float:
        """Run one turn with a change at its start; return the audio it took."""
        connected = asyncio.Event()
        ws = mock_soniox_ws(
            [leftover, _after_the_audio({"finished": True})], connect_gate=connected
        )
        stream = _long_audio()
        task = asyncio.create_task(
            realtime.async_process_audio_stream(metadata(), stream)
        )
        await until(lambda: ws.url is not None)
        _change(hass, entry, change)
        connected.set()
        assert (await task).text == "Ja."
        await stream.aclose()
        return _seconds(ws)

    # One second more than the endpoint, and not the three of the new setting.
    assert 1.9 <= await turn({CONF_MAX_ENDPOINT_DELAY_MS: 3000}) <= 2.5
    assert 3.9 <= await turn({CONF_STT_WAKE_WORD_GUARD: False}) <= 4.5
    assert await turn({}) <= 1.5


async def test_a_running_upload_keeps_its_settings(hass, mock_catalog, aioclient_mock):
    """The async API is asked for a transcript only after the upload."""
    entry = await load_entry(
        hass, mock_catalog, {**TURN_BEFORE, CONF_STT_EXTRA_LANGUAGES: ["es"]}
    )
    _, async_, _ = speech_entities(hass)
    address = mock_async_stt(
        aioclient_mock, during_upload=lambda: _change(hass, entry, TURN_AFTER)
    )

    await async_.async_process_audio_stream(metadata(), audio())
    await async_.async_process_audio_stream(metadata(), audio())

    during, after = posted(aioclient_mock, address)
    assert during["language_hints"] == ["en", "es"]
    assert during["enable_language_identification"] is True
    assert after["language_hints"] == ["en"]
    assert "enable_language_identification" not in after


# -- a running reply -----------------------------------------------------------


def _stream(hass, tts, **options):
    """Create a reply as an Assist pipeline does, in a format Soniox makes."""
    return async_create_stream(
        hass,
        engine=tts.entity_id,
        language="en",
        options={ATTR_PREFERRED_FORMAT: "flac", **options},
    )


def _texts_ended(ws) -> int:
    """Return how many streams on a websocket got all of their text."""
    return sum(1 for message in ws.sent if message.get("text_end"))


async def _one_reply(hass, mock_soniox_ws, stream) -> dict:
    """Speak one sentence; return the request to Soniox."""

    async def terminated(ws):
        await until(lambda: _texts_ended(ws))
        return {"terminated": True}

    ws = mock_soniox_ws([terminated], url=tts_url())
    stream.async_set_message("Good morning.")
    await until(lambda: _texts_ended(ws))
    await hass.async_block_till_done()
    (request,) = _requests(ws)
    return request


async def test_a_reply_keeps_the_voice_it_was_made_with(
    hass, mock_catalog, mock_soniox_ws
):
    """An Assist pipeline makes its reply before it listens."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)
    changed = {
        CONF_TTS_VOICE: "Arthur",
        CONF_TTS_SPEED: 1.2,
        CONF_TTS_REDUCE_SILENCE: True,
    }

    reply = _stream(hass, tts)
    _change(hass, entry, changed)
    running = await _one_reply(hass, mock_soniox_ws, reply)
    after = await _one_reply(hass, mock_soniox_ws, _stream(hass, tts))

    assert _speaks(running) == ("Maya", 1.0, False)
    assert _speaks(after) == ("Arthur", 1.2, True)


async def test_a_running_reply_keeps_its_voice_in_every_part(
    hass, mock_catalog, mock_soniox_ws, monkeypatch
):
    """A pause in the text opens another stream at Soniox for the rest."""
    monkeypatch.setattr(soniox_pool, "SENTENCE_IDLE_TEXT_END", 0.01)
    entry = await load_entry(
        hass,
        mock_catalog,
        {CONF_TTS_VOICE: "Nina", CONF_TTS_SPEED: 0.9, CONF_TTS_REDUCE_SILENCE: True},
    )
    _, _, tts = speech_entities(hass)
    goes_on = asyncio.Event()

    async def text():
        yield "One moment."
        await goes_on.wait()
        yield "It is twelve degrees."

    async def terminated(ws):
        await until(lambda: _texts_ended(ws) == 2)
        return {"terminated": True}

    ws = mock_soniox_ws([terminated], url=tts_url())
    _stream(hass, tts).async_set_message_stream(text())
    await until(lambda: _texts_ended(ws) == 1)
    _change(
        hass,
        entry,
        {CONF_TTS_VOICE: "Owen", CONF_TTS_SPEED: 1.3, CONF_TTS_REDUCE_SILENCE: False},
    )
    goes_on.set()
    await until(lambda: _texts_ended(ws) == 2)
    await hass.async_block_till_done()

    first, second = _requests(ws)
    assert first == second
    assert _speaks(first) == ("Nina", 0.9, True)


async def test_a_warm_connection_speaks_with_the_new_settings(
    hass, mock_catalog, mock_soniox_ws
):
    """It was opened with the old voice, but its first stream has no text."""
    entry = await load_entry(hass, mock_catalog)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id)

    async def terminated(ws):
        await until(lambda: _texts_ended(ws))
        return {"terminated": True}

    warm = mock_soniox_ws([terminated], url=tts_url())
    mock_soniox_ws([{"finished": True}], url=stt_url())
    await realtime.async_process_audio_stream(metadata(), audio())
    await until(lambda: warm.sent)
    await _set(
        hass,
        setting_id(hass, entry, "select", CONF_TTS_VOICE),
        "select_option",
        option="Arthur",
    )
    await _set(
        hass,
        setting_id(hass, entry, "number", CONF_TTS_SPEED),
        "set_value",
        value=1.2,
    )
    await _set(
        hass, setting_id(hass, entry, "switch", CONF_TTS_REDUCE_SILENCE), "turn_on"
    )
    _stream(hass, tts).async_set_message("Good morning.")
    await until(lambda: _texts_ended(warm))
    await hass.async_block_till_done()

    assert warm.sent[0]["voice"] == "Maya"
    (request,) = _requests(warm)
    assert _speaks(request) == ("Arthur", 1.2, True)


# -- Home Assistant's own part -------------------------------------------------


async def test_a_changed_voice_is_heard_at_once(hass, mock_catalog, mock_soniox_ws):
    """Home Assistant keeps the audio of a sentence per voice and speed."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)

    async def say(**options) -> tuple[str, bool]:
        """Return how the same sentence sounds, and whether Soniox was asked."""

        async def speech(ws):
            await until(lambda: _texts_ended(ws))
            sound = " ".join(str(part) for part in _speaks(_requests(ws)[0]))
            return {"audio": base64.b64encode(sound.encode()).decode()}

        ws = mock_soniox_ws([speech, {"terminated": True}], url=tts_url())
        stream = _stream(hass, tts, **options)
        stream.async_set_message("Good morning.")
        data = b"".join([chunk async for chunk in stream.async_stream_result()])
        await hass.async_block_till_done()
        return data.decode(), bool(ws.sent)

    assert await say() == ("Maya 1.0 False", True)
    assert await say() == ("Maya 1.0 False", False)
    _change(hass, entry, {CONF_TTS_VOICE: "Arthur"})
    assert await say() == ("Arthur 1.0 False", True)
    _change(hass, entry, {CONF_TTS_SPEED: 1.05})
    assert await say() == ("Arthur 1.05 False", True)
    _change(hass, entry, {CONF_TTS_REDUCE_SILENCE: True})
    assert await say() == ("Arthur 1.05 True", True)
    # A voice given with the request wins over the setting.
    assert await say(**{ATTR_VOICE: "Nina"}) == ("Nina 1.05 True", True)
    _change(
        hass,
        entry,
        {CONF_TTS_VOICE: "Maya", CONF_TTS_SPEED: 1.0, CONF_TTS_REDUCE_SILENCE: False},
    )
    assert await say() == ("Maya 1.0 False", False)


async def _voice_turn(hass, mock_soniox_ws, while_listening=None) -> dict:
    """Run a whole voice turn; return the request that speaks the reply."""

    def heard(ws):
        if while_listening is not None:
            while_listening()
        return {"tokens": [{"text": "hello", "is_final": True}], "finished": True}

    async def terminated(ws):
        await until(lambda: _texts_ended(ws))
        return {"terminated": True}

    mock_soniox_ws([heard], url=stt_url())
    # One end for each connection: the reply has its own when the warm one is
    # not ready yet.
    ws = mock_soniox_ws([terminated, terminated], url=tts_url())
    events = []
    await assist_pipeline.async_pipeline_from_audio_stream(
        hass,
        context=Context(),
        event_callback=events.append,
        stt_metadata=metadata(""),
        stt_stream=audio(),
        audio_settings=assist_pipeline.AudioSettings(is_vad_enabled=False),
        tts_audio_output="flac",
    )
    await until(lambda: _texts_ended(ws))
    await hass.async_block_till_done()
    assert [event.data for event in events if event.type == "error"] == []
    (reply,) = _requests(ws)
    return reply


async def test_a_pipeline_without_a_voice_follows_the_setting(
    hass, mock_catalog, mock_soniox_ws
):
    """A change during the turn counts from the next turn on."""
    entry = await load_entry(hass, mock_catalog)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id, tts_voice=None)

    running = await _voice_turn(
        hass,
        mock_soniox_ws,
        lambda: _change(hass, entry, {CONF_TTS_VOICE: "Arthur", CONF_TTS_SPEED: 1.2}),
    )
    after = await _voice_turn(hass, mock_soniox_ws)

    assert _speaks(running) == ("Maya", 1.0, False)
    assert _speaks(after) == ("Arthur", 1.2, False)


async def test_a_pipeline_with_a_voice_keeps_it(hass, mock_catalog, mock_soniox_ws):
    """Its own voice wins over the setting; the speed still follows it."""
    entry = await load_entry(hass, mock_catalog)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id, tts_voice="Nina")

    _change(hass, entry, {CONF_TTS_VOICE: "Arthur", CONF_TTS_SPEED: 1.2})

    reply = await _voice_turn(hass, mock_soniox_ws)
    assert _speaks(reply) == ("Nina", 1.2, False)


# -- a finger on a stepper -----------------------------------------------------


async def test_quick_changes_are_all_kept_and_written_once(
    hass, mock_catalog, aioclient_mock, hass_storage, monkeypatch
):
    """Two people press as fast as they can, on every kind of setting."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_LANGUAGE: "nl"})
    before = speech_entities(hass)
    store = hass.config_entries._store
    write = store._async_write_data
    writes = []

    async def count(*args):
        writes.append(args)
        await write(*args)

    monkeypatch.setattr(store, "_async_write_data", count)
    speed = setting_id(hass, entry, "number", CONF_TTS_SPEED)
    delay = setting_id(hass, entry, "number", CONF_MAX_ENDPOINT_DELAY_MS)
    voice = setting_id(hass, entry, "select", CONF_TTS_VOICE)
    words = setting_id(hass, entry, "switch", CONF_STT_MQTT_LIVE_WORDS)
    voices = [item["id"] for item in reference_models()["models"][0]["voices"]]

    calls = []
    for step in range(24):
        calls += [
            _set(hass, speed, "set_value", value=0.7 + 0.05 * (step % 13)),
            _set(hass, delay, "set_value", value=500 + 100 * step),
            _set(hass, voice, "select_option", option=voices[step]),
            _set(hass, words, "toggle"),
        ]
    await asyncio.gather(*calls)

    expected = {
        CONF_TTS_LANGUAGE: "nl",
        CONF_TTS_SPEED: 1.2,
        CONF_MAX_ENDPOINT_DELAY_MS: 2800,
        CONF_TTS_VOICE: voices[23],
        CONF_STT_MQTT_LIVE_WORDS: False,
    }
    assert dict(entry.options) == expected
    assert hass.states.get(speed).state == "1.2"
    assert hass.states.get(delay).state == "2800"
    assert hass.states.get(voice).state == voices[23]
    assert hass.states.get(words).state == "off"
    assert writes == []

    await until(lambda: writes)
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert len(writes) == 1
    (stored,) = hass_storage["core.config_entries"]["data"]["entries"]
    assert stored["options"] == expected
    assert setups(aioclient_mock) == 1
    assert speech_entities(hass) == before
