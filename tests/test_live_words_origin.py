"""Live words only from chosen voice devices.

With Assist satellites chosen in the options, the words of their pipeline runs
alone are published. Another satellite, a browser, a phone and a request whose
origin cannot be told publish nothing at all, not even that somebody speaks.
The satellites, the browser's connection and the pipeline in these tests are
Home Assistant's own.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components.assist_pipeline import PipelineEventType, PipelineStage
from homeassistant.components.assist_pipeline import pipeline as assist_pipeline
from homeassistant.components.assist_satellite import (
    DOMAIN as SATELLITE_DOMAIN,
)
from homeassistant.components.assist_satellite import (
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import chat_session
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    setup_test_component_platform,
)

from custom_components.soniox import stt as stt_module
from custom_components.soniox.const import (
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_MQTT_SATELLITES,
)
from custom_components.soniox.live_words import LiveWords
from custom_components.soniox.origin import speaking_satellite

from .helpers import (
    CHUNK,
    audio,
    load_entry,
    metadata,
    pair_pipeline,
    speech_entities,
    stt_url,
    until,
)

MIRROR = "assist_satellite.mirror"
KITCHEN = "assist_satellite.kitchen"
EVERYBODY = {CONF_STT_MQTT_LIVE_WORDS: True}
ONLY_THE_MIRROR = {**EVERYBODY, CONF_STT_MQTT_SATELLITES: [MIRROR]}


class _Satellite(AssistSatelliteEntity):
    """An Assist satellite that gives one command and wants no reply."""

    def __init__(self, name: str) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self.heard: str | None = None

    @callback
    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        return AssistSatelliteConfiguration([], [], 1)

    async def async_set_configuration(self, config) -> None:
        raise NotImplementedError

    def on_pipeline_event(self, event) -> None:
        if event.type is PipelineEventType.STT_END:
            self.heard = event.data["stt_output"]["text"]

    async def command(self) -> str | None:
        """Give a command; return what Home Assistant understood."""
        self.heard = None
        async with asyncio.timeout(10):
            await self.async_accept_pipeline_from_satellite(
                _talk(), end_stage=PipelineStage.STT
            )
        return self.heard


class _Browser:
    """A browser or a phone app, over Home Assistant's websocket."""

    def __init__(self, client) -> None:
        self._client = client

    async def command(self, conversation_id: str | None = None) -> str | None:
        """Give a command; return what Home Assistant understood."""
        conversation = {"conversation_id": conversation_id} if conversation_id else {}
        async with asyncio.timeout(10):
            await self._client.send_json_auto_id(
                {
                    "type": "assist_pipeline/run",
                    "start_stage": "stt",
                    "end_stage": "stt",
                    "input": {"sample_rate": 16000},
                    **conversation,
                }
            )
            assert (await self._client.receive_json())["success"]
            heard = None
            while (event := (await self._client.receive_json())["event"])[
                "type"
            ] != "run-end":
                if event["type"] == "run-start":
                    handler = event["data"]["runner_data"]["stt_binary_handler_id"]
                elif event["type"] == "stt-start":
                    await self._client.send_bytes(bytes([handler]) + CHUNK)
                elif event["type"] == "stt-end":
                    heard = event["data"]["stt_output"]["text"]
            return heard


async def _talk():
    """Send some audio, then stay open like a satellite that keeps listening."""
    yield CHUNK
    await asyncio.Event().wait()


@pytest.fixture
async def satellites(hass):
    """Two Assist satellites of some other integration."""
    entities = [_Satellite("Mirror"), _Satellite("Kitchen")]
    mock_integration(hass, MockModule("test"))
    setup_test_component_platform(
        hass, SATELLITE_DOMAIN, entities, from_config_entry=True
    )
    for component in ("homeassistant", SATELLITE_DOMAIN, "test"):
        assert await async_setup_component(hass, component, {}) is True
    entry = MockConfigEntry(domain="test", state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    await hass.config_entries.async_forward_entry_setups(entry, [SATELLITE_DOMAIN])
    await hass.async_block_till_done()
    assert [entity.entity_id for entity in entities] == [MIRROR, KITCHEN]
    return entities


@pytest.fixture
async def browser(hass, hass_ws_client, satellites):
    """A browser that is connected to Home Assistant."""
    return _Browser(await hass_ws_client(hass))


@pytest.fixture
def sent(hass):
    """Every message that the live words publish."""
    messages: list[dict] = []

    async def publish(hass, topic, payload, *args, **kwargs) -> None:
        messages.append(json.loads(payload))

    with (
        patch("homeassistant.components.mqtt.async_publish", new=publish),
        patch.object(stt_module, "LiveWords", wraps=LiveWords) as live_words,
    ):
        hass.config.components.add("mqtt")
        # Every session that publishes anything, which a late message cannot hide.
        yield SimpleNamespace(messages=messages, sessions=live_words)


async def _load(hass, mock_catalog, options):
    """Set up the entry and let the pipeline use it."""
    entry = await load_entry(hass, mock_catalog, options)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id)
    return entry, realtime


def _soniox_hears(mock_soniox_ws, text: str, hold: asyncio.Event | None = None):
    """Script the next session: the words, and the end of them after hold."""
    words = {"tokens": [{"text": text, "is_final": True}]}
    end = {"tokens": [{"text": "<end>", "is_final": True}]}
    return mock_soniox_ws([words, *([hold] if hold else []), end], url=stt_url())


async def _the_words_of(sent, text: str) -> None:
    """Assert that one session is published, whole, and that it is this one."""
    await until(lambda: any(message["type"] == "end" for message in sent.messages))
    assert [message["type"] for message in sent.messages] == ["start", "text", "end"]
    assert len({message["id"] for message in sent.messages}) == 1
    assert sent.messages[1]["text"] == sent.messages[2]["text"] == text
    assert sent.sessions.call_count == 1


def _warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.soniox")
        and record.levelno >= logging.WARNING
    ]


# -- who is published ----------------------------------------------------------


async def test_the_chosen_satellite_is_published(
    hass, mock_catalog, mock_soniox_ws, satellites, sent, caplog
):
    """The mirror alone."""
    mirror, _ = satellites
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    _soniox_hears(mock_soniox_ws, "turn on the light")

    assert await mirror.command() == "turn on the light"

    await _the_words_of(sent, "turn on the light")
    assert _warnings(caplog) == []


async def test_a_browser_is_not_published(
    hass, mock_catalog, mock_soniox_ws, browser, sent, caplog
):
    """A browser alone, also again in the same conversation."""
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)

    for _ in range(2):
        _soniox_hears(mock_soniox_ws, "read me my secrets")
        assert await browser.command("my-conversation") == "read me my secrets"

    sent.sessions.assert_not_called()
    assert _warnings(caplog) == []


@pytest.mark.parametrize("first", ["mirror", "browser"])
async def test_both_at_the_same_time(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent, caplog, first
):
    """Whoever starts first: the mirror's words, and nothing of the browser."""
    mirror, _ = satellites
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    done = asyncio.Event()
    speakers = [(mirror, "turn on the light"), (browser, "read me my secrets")]
    if first == "browser":
        speakers.reverse()

    turns = []
    for speaker, text in speakers:
        session = _soniox_hears(mock_soniox_ws, text, done)
        turns.append(asyncio.create_task(speaker.command()))
        await until(lambda session=session: session.sent)
    assert hass.states.get(MIRROR).state == "listening"
    done.set()

    assert await asyncio.gather(*turns) == [text for _, text in speakers]
    await _the_words_of(sent, "turn on the light")
    assert "secrets" not in json.dumps(sent.messages)
    assert _warnings(caplog) == []


async def test_another_satellite_is_not_published(
    hass, mock_catalog, mock_soniox_ws, satellites, sent, caplog
):
    """Also not while the chosen one is listening."""
    mirror, kitchen = satellites
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    _soniox_hears(mock_soniox_ws, "read me my secrets")
    assert await kitchen.command() == "read me my secrets"
    sent.sessions.assert_not_called()

    done = asyncio.Event()
    session = _soniox_hears(mock_soniox_ws, "turn on the light", done)
    turn = asyncio.create_task(mirror.command())
    await until(lambda: session.sent)
    _soniox_hears(mock_soniox_ws, "read me my secrets")
    assert await kitchen.command() == "read me my secrets"
    done.set()

    assert await turn == "turn on the light"
    await _the_words_of(sent, "turn on the light")
    assert _warnings(caplog) == []


async def test_more_than_one_satellite_can_be_chosen(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent
):
    """The words of each of them go out."""
    both = {**EVERYBODY, CONF_STT_MQTT_SATELLITES: [KITCHEN, MIRROR]}
    await _load(hass, mock_catalog, both)

    for speaker in (*satellites, browser):
        _soniox_hears(mock_soniox_ws, "turn on the light")
        assert await speaker.command() == "turn on the light"

    assert sent.sessions.call_count == 2


@pytest.mark.parametrize("choice", [{}, {CONF_STT_MQTT_SATELLITES: []}])
async def test_without_a_choice_everybody_is_published(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent, caplog, choice
):
    """As before this option: satellites, browsers and a request without a run."""
    _, realtime = await _load(hass, mock_catalog, {**EVERYBODY, **choice})

    for speaker in (*satellites, browser):
        _soniox_hears(mock_soniox_ws, "turn on the light")
        assert await speaker.command() == "turn on the light"
    _soniox_hears(mock_soniox_ws, "turn on the light")
    await realtime.async_process_audio_stream(metadata(), audio())

    assert sent.sessions.call_count == 4
    assert _warnings(caplog) == []


async def test_a_conversation_may_go_on_at_another_device(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent, caplog
):
    """The mirror goes on with what a browser began, and the other way round."""
    mirror, _ = satellites
    mirror._conversation_id = "ours"
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)

    for published, command in (
        (0, lambda: browser.command("ours")),
        (1, mirror.command),
        (1, lambda: browser.command("ours")),
    ):
        _soniox_hears(mock_soniox_ws, "turn on the light")
        assert await command() == "turn on the light"
        assert sent.sessions.call_count == published

    assert _warnings(caplog) == []


# The events so far of a run that does not listen.
SILENT_RUNS = {
    "waits for its wake word": ["wake_word-start"],
    "has heard enough": ["stt-start", "stt-end", "intent-start"],
    "broke off": ["stt-start", "error", "run-end"],
    "is over": ["stt-start", "stt-end", "run-end"],
}


@pytest.mark.parametrize("state", SILENT_RUNS)
async def test_only_a_run_that_listens_is_another_device(
    hass, mock_catalog, mock_soniox_ws, satellites, sent, caplog, state
):
    """Another run in the mirror's conversation, that does not listen now."""
    mirror, _ = satellites
    mirror._conversation_id = "ours"
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    events = [SimpleNamespace(type="run-start", data={"conversation_id": "ours"})]
    events += [SimpleNamespace(type=name, data=None) for name in SILENT_RUNS[state]]
    runs = hass.data[assist_pipeline.KEY_ASSIST_PIPELINE].pipeline_debug
    runs["another pipeline"] = {"a run": SimpleNamespace(events=events)}

    _soniox_hears(mock_soniox_ws, "turn on the light")
    assert await mirror.command() == "turn on the light"

    await _the_words_of(sent, "turn on the light")
    assert _warnings(caplog) == []


async def test_a_request_without_a_run_is_not_published(
    hass, mock_catalog, mock_soniox_ws, satellites, sent, caplog
):
    """Such as one to the speech-to-text address of Home Assistant's REST API."""
    _, kitchen = satellites
    _, realtime = await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    done = asyncio.Event()
    session = _soniox_hears(mock_soniox_ws, "turn on the light", done)
    turn = asyncio.create_task(kitchen.command())
    await until(lambda: session.sent)

    # While another device is listening, so that there is a run to compare with.
    _soniox_hears(mock_soniox_ws, "read me my secrets")
    result = await realtime.async_process_audio_stream(metadata(), audio())
    done.set()

    assert result.text == "read me my secrets"
    assert await turn == "turn on the light"
    sent.sessions.assert_not_called()
    assert _warnings(caplog) == []


async def test_the_choice_counts_from_the_next_turn(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent
):
    """Without a reload, like every option of the live words."""
    entry, _ = await _load(hass, mock_catalog, EVERYBODY)
    for times, options in enumerate((EVERYBODY, ONLY_THE_MIRROR, EVERYBODY)):
        hass.config_entries.async_update_entry(entry, options=options)
        _soniox_hears(mock_soniox_ws, "turn on the light")
        assert await browser.command() == "turn on the light"
        assert sent.sessions.call_count == (times + 2) // 2


# -- when the origin cannot be told --------------------------------------------


def _events_without(name: str):
    """Return a change that leaves a field out of every event."""

    def change(hass, patched) -> None:
        data = hass.data[assist_pipeline.KEY_ASSIST_PIPELINE]
        runs = {
            pipeline: {
                run_id: SimpleNamespace(
                    events=[
                        SimpleNamespace(
                            type=event.type,
                            data={
                                key: value
                                for key, value in (event.data or {}).items()
                                if key != name
                            },
                        )
                        for event in run.events
                    ]
                )
                for run_id, run in runs.items()
            }
            for pipeline, runs in data.pipeline_debug.items()
        }
        patched.setattr(data, "pipeline_debug", runs)

    return change


# What a release of Home Assistant could change in the parts that tell who
# speaks, as the integration then finds them.
CHANGES = {
    "the context holds no conversation": lambda hass, patched: patched.setattr(
        chat_session, "current_session", ContextVar("other", default=None)
    ),
    "the context has another name": lambda hass, patched: patched.delattr(
        chat_session, "current_session"
    ),
    "the runs have another key": lambda hass, patched: patched.delattr(
        assist_pipeline, "KEY_ASSIST_PIPELINE"
    ),
    "the runs are kept elsewhere": lambda hass, patched: patched.delattr(
        hass.data[assist_pipeline.KEY_ASSIST_PIPELINE], "pipeline_debug"
    ),
    "the runs are no longer kept": lambda hass, patched: patched.setattr(
        hass.data[assist_pipeline.KEY_ASSIST_PIPELINE], "pipeline_debug", {}
    ),
    "a run does not name its conversation": _events_without("conversation_id"),
    "a run does not name its satellite": _events_without("satellite_id"),
}


@pytest.mark.parametrize("change", CHANGES)
async def test_a_change_in_home_assistant_publishes_nothing(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent, caplog, change
):
    """Every command works; the log says once why the live words stay away."""
    mirror, _ = satellites
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)

    def changed(*args):
        with pytest.MonkeyPatch.context() as patched:
            CHANGES[change](hass, patched)
            return speaking_satellite(*args)

    with patch.object(stt_module, "speaking_satellite", changed):
        for speaker in (mirror, browser, mirror):
            _soniox_hears(mock_soniox_ws, "turn on the light")
            assert await speaker.command() == "turn on the light"

    sent.sessions.assert_not_called()
    (warning,) = _warnings(caplog)
    assert warning.startswith("Soniox live words are not published: ")


async def test_two_devices_in_one_conversation_are_not_published(
    hass, mock_catalog, mock_soniox_ws, satellites, browser, sent, caplog
):
    """A browser that goes on with the mirror's conversation, while it listens."""
    mirror, _ = satellites
    mirror._conversation_id = "ours"
    await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    done = asyncio.Event()
    session = _soniox_hears(mock_soniox_ws, "turn on the light", done)
    turn = asyncio.create_task(mirror.command())
    await until(lambda: session.sent)

    _soniox_hears(mock_soniox_ws, "read me my secrets")
    assert await browser.command("ours") == "read me my secrets"
    done.set()

    assert await turn == "turn on the light"
    await _the_words_of(sent, "turn on the light")
    (warning,) = _warnings(caplog)
    assert "several devices speak in the same conversation" in warning


# -- the choice itself ---------------------------------------------------------


async def test_a_renamed_satellite_stays_chosen(
    hass, mock_catalog, mock_soniox_ws, satellites, sent
):
    """Its entity id changes, for example when its room gets another name."""
    mirror, _ = satellites
    entry, _ = await _load(
        hass,
        mock_catalog,
        {**EVERYBODY, CONF_STT_MQTT_SATELLITES: [KITCHEN, MIRROR]},
    )

    er.async_get(hass).async_update_entity(
        MIRROR, new_entity_id="assist_satellite.office_mirror"
    )
    await hass.async_block_till_done()

    assert dict(entry.options) == {
        **EVERYBODY,
        CONF_STT_MQTT_SATELLITES: [KITCHEN, "assist_satellite.office_mirror"],
    }
    _soniox_hears(mock_soniox_ws, "turn on the light")
    assert await mirror.command() == "turn on the light"
    await _the_words_of(sent, "turn on the light")


async def test_another_renamed_entity_changes_no_option(hass, mock_catalog, satellites):
    """Nor does any other change of the chosen one."""
    entry, _ = await _load(hass, mock_catalog, ONLY_THE_MIRROR)
    options = entry.options

    registry = er.async_get(hass)
    registry.async_update_entity(KITCHEN, new_entity_id="assist_satellite.cellar")
    registry.async_update_entity(MIRROR, name="Looking glass")
    await hass.async_block_till_done()

    assert entry.options is options
