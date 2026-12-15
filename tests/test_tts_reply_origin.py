"""Reply timings for the voice device that a reply answers.

Home Assistant does not tell a text-to-speech engine for which device it
speaks. The reply belongs to the pipeline run that speaks through the engine in
its conversation at the moment Home Assistant starts the reply, and only the
run's first request is its own reply: what a tool of the agent says meanwhile
is not (origin.replying_satellite). With voice devices chosen (the same choice
as for the live words), only their replies are published; a reply whose device
cannot be told then publishes nothing. The satellites, the browser's
connection, the conversation agent and the pipeline in these tests are Home
Assistant's own; Soniox is a fake.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
from collections import deque
from contextvars import ContextVar
from types import MethodType, SimpleNamespace

import pytest
from homeassistant.components import assist_pipeline as assist_pipelines
from homeassistant.components import conversation
from homeassistant.components import tts as tts_component
from homeassistant.components.assist_pipeline import PipelineEventType, PipelineStage
from homeassistant.components.assist_pipeline import pipeline as assist_pipeline
from homeassistant.components.assist_satellite import (
    DOMAIN as SATELLITE_DOMAIN,
)
from homeassistant.components.assist_satellite import (
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
)
from homeassistant.components.tts import ATTR_PREFERRED_FORMAT, TTSAudioRequest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MATCH_ALL
from homeassistant.core import callback
from homeassistant.helpers import chat_session
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
    setup_test_component_platform,
)

from custom_components.soniox.const import (
    CONF_STT_MQTT_SATELLITES,
    CONF_TTS_MQTT_REPLY_TIMINGS,
)
from custom_components.soniox.origin import (
    CLAIMED_RUNS,
    LooksDifferent,
    UnknownOrigin,
    replying_satellite,
)

from .helpers import (
    CHUNK,
    load_entry,
    pair_pipeline,
    setting_id,
    speech_entities,
    stt_url,
    tts_url,
    until,
)
from .reply_frames import (
    ID3_TAG,
    b64,
    mp3_frames,
    mqtt_messages,
    of_type,
    times,
    wav_header,
)

EXAMPLE = "assist_satellite.example"
OTHER = "assist_satellite.other"
ON = {CONF_TTS_MQTT_REPLY_TIMINGS: True}
ONLY_EXAMPLE = {**ON, CONF_STT_MQTT_SATELLITES: [EXAMPLE]}
# Over 60 characters: Home Assistant streams this reply while the agent writes.
STREAMED = (
    "It is seven degrees outside, ",
    "so take a coat with you ",
    "when you go out today.",
)


class _Satellite(AssistSatelliteEntity):
    """An Assist satellite that asks something and hears the reply."""

    def __init__(self, name: str) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self.events: list[tuple[str, dict | None]] = []

    @callback
    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        return AssistSatelliteConfiguration([], [], 1)

    async def async_set_configuration(self, config) -> None:
        raise NotImplementedError

    def on_pipeline_event(self, event) -> None:
        self.events.append((event.type, event.data))

    async def ask(self) -> None:
        """Ask; return when the run ends, while the reply is still being made."""
        self.events = []
        async with asyncio.timeout(20):
            await self.async_accept_pipeline_from_satellite(
                _talk(), end_stage=PipelineStage.TTS
            )
        assert PipelineEventType.TTS_END in [kind for kind, _ in self.events]

    def output(self) -> dict:
        """What the run gave the satellite to play."""
        return next(
            data["tts_output"] for kind, data in self.events if kind == "tts-end"
        )


class _Agent(conversation.ConversationEntity):
    """A conversation agent that writes its reply in parts, as an LLM does."""

    _attr_supports_streaming = True

    def __init__(self) -> None:
        self._attr_name = "Agent"
        self._attr_unique_id = "agent"
        self.reply: tuple[str, ...] = ("It is seven degrees.",)

    @property
    def supported_languages(self):
        return MATCH_ALL

    async def _async_handle_message(self, user_input, chat_log):
        async def deltas():
            yield {"role": "assistant"}
            for part in self.reply:
                yield {"content": part}

        async for _ in chat_log.async_add_delta_content_stream(
            self.entity_id, deltas()
        ):
            pass
        return conversation.async_get_result_from_chat_log(user_input, chat_log)


async def _talk():
    """Send some audio, then stay open like a satellite that keeps listening."""
    yield CHUNK
    await asyncio.Event().wait()


@pytest.fixture
async def devices(hass):
    """Two Assist satellites and a conversation agent of another integration."""
    satellites = [_Satellite("Example"), _Satellite("Other")]
    agent = _Agent()
    mock_integration(hass, MockModule("test"))
    setup_test_component_platform(
        hass, SATELLITE_DOMAIN, satellites, from_config_entry=True
    )
    setup_test_component_platform(
        hass, conversation.DOMAIN, [agent], from_config_entry=True
    )
    for component in ("homeassistant", SATELLITE_DOMAIN, conversation.DOMAIN, "test"):
        assert await async_setup_component(hass, component, {}) is True
    entry = MockConfigEntry(domain="test", state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    await hass.config_entries.async_forward_entry_setups(
        entry, [SATELLITE_DOMAIN, conversation.DOMAIN]
    )
    await hass.async_block_till_done()
    assert [satellite.entity_id for satellite in satellites] == [EXAMPLE, OTHER]
    return SimpleNamespace(example=satellites[0], other=satellites[1], agent=agent)


@pytest.fixture
def messages(hass):
    with mqtt_messages(hass) as messages:
        yield messages


async def _load(hass, mock_catalog, devices, options):
    entry = await load_entry(hass, mock_catalog, options)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(
        hass,
        realtime.entity_id,
        tts.entity_id,
        conversation_engine=devices.agent.entity_id,
    )
    return entry


def _soniox_hears(mock_soniox_ws) -> None:
    words = {"tokens": [{"text": "what is the weather", "is_final": True}]}
    end = {"tokens": [{"text": "<end>", "is_final": True}]}
    mock_soniox_ws([words, end], url=stt_url())


def _texts(ws) -> list[dict]:
    return [
        m
        for m in ws.sent
        if isinstance(m, dict) and m.get("text") and not m.get("text_end")
    ]


def _config(ws) -> dict:
    """The configuration of the reply's stream (not of a warm-up stream)."""
    stream_id = _texts(ws)[0]["stream_id"]
    return next(
        m
        for m in ws.sent
        if isinstance(m, dict) and "model" in m and m["stream_id"] == stream_id
    )


def _audio(config: dict, seconds: float) -> bytes:
    if config["audio_format"] == "mp3":
        return ID3_TAG + mp3_frames(round(seconds / 0.024))
    samples = bytes(round(seconds * config["sample_rate"]) * 2)
    if config["audio_format"] == "wav":
        return wav_header(config["sample_rate"]) + samples
    return samples


def _soniox_speaks(mock_soniox_ws) -> SimpleNamespace:
    """Script Soniox's next reply: times and audio in the format asked for."""
    done = asyncio.Event()

    async def speak(ws):
        await until(lambda: _texts(ws), timeout=20)
        config = _config(ws)
        return {
            "timestamps": times("Okay.", 0.05),
            "audio": b64(_audio(config, 0.48)),
            "stream_id": config["stream_id"],
        }

    async def end(ws):
        stream_id = _config(ws)["stream_id"]
        await until(
            lambda: any(
                isinstance(m, dict)
                and m.get("text_end")
                and m["stream_id"] == stream_id
                for m in ws.sent
            ),
            timeout=20,
        )
        return {"audio_end": True, "stream_id": stream_id}

    def terminated(ws):
        done.set()
        return {"terminated": True, "stream_id": _config(ws)["stream_id"]}

    ws = mock_soniox_ws([speak, end, terminated], url=tts_url())
    return SimpleNamespace(ws=ws, done=done)


async def _replied(hass, reply) -> None:
    """Wait until Soniox has sent the whole reply, and what follows from it."""
    await asyncio.wait_for(reply.done.wait(), timeout=20)
    await hass.async_block_till_done()
    await asyncio.sleep(0.15)


async def _browser_asks(client) -> None:
    """A browser or a phone app asks in text, and hears the reply."""
    async with asyncio.timeout(20):
        await client.send_json_auto_id(
            {
                "type": "assist_pipeline/run",
                "start_stage": "intent",
                "end_stage": "tts",
                "input": {"text": "what is the weather"},
            }
        )
        assert (await client.receive_json())["success"]
        while (await client.receive_json())["event"]["type"] != "run-end":
            pass


# -- whose reply ---------------------------------------------------------------

NEEDS_FFMPEG = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="Home Assistant converts with ffmpeg"
)


@pytest.mark.parametrize(
    ("tts_options", "made", "played"),
    [
        ({ATTR_PREFERRED_FORMAT: "mp3"}, "mp3", "audio/mpeg"),
        # As a satellite that names no format: Soniox makes wav, and Home
        # Assistant converts it, in a task of its own, while it plays.
        pytest.param(None, "wav", "audio/mpeg", marks=NEEDS_FFMPEG),
    ],
    ids=["mp3", "converted"],
)
async def test_the_reply_of_a_chosen_satellite(
    hass, mock_catalog, mock_soniox_ws, devices, messages, tts_options, made, played
):
    entry = await _load(hass, mock_catalog, devices, ONLY_EXAMPLE)
    devices.example._attr_tts_options = tts_options
    _soniox_hears(mock_soniox_ws)
    reply = _soniox_speaks(mock_soniox_ws)

    await devices.example.ask()
    await _replied(hass, reply)

    assert devices.example.output()["mime_type"] == played
    assert _config(reply.ws)["audio_format"] == made
    assert _config(reply.ws)["return_timestamps"] is True
    (start,) = of_type(messages, "start")
    assert (start["satellite"], start["format"]) == (EXAMPLE, made)
    (end,) = of_type(messages, "end")
    assert (end["complete"], end["audio"], end["chars"]) == (True, 0.48, 5)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_streamed_reply_of_a_chosen_satellite(
    hass, mock_catalog, mock_soniox_ws, devices, messages
):
    """Home Assistant starts it while the agent still writes: before tts-start."""
    entry = await _load(hass, mock_catalog, devices, ONLY_EXAMPLE)
    devices.agent.reply = STREAMED
    _soniox_hears(mock_soniox_ws)
    reply = _soniox_speaks(mock_soniox_ws)

    await devices.example.ask()
    await _replied(hass, reply)

    assert ("intent-progress", {"tts_start_streaming": True}) in devices.example.events
    assert "".join(text["text"] for text in _texts(reply.ws)) == "".join(STREAMED)
    (start,) = of_type(messages, "start")
    assert start["satellite"] == EXAMPLE
    assert of_type(messages, "end")[0]["complete"] is True
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_reply_of_another_device_is_not_published(
    hass, mock_catalog, mock_soniox_ws, devices, messages, hass_ws_client
):
    """Another satellite and a browser: Soniox is not asked for the times."""
    entry = await _load(hass, mock_catalog, devices, ONLY_EXAMPLE)
    browser = await hass_ws_client(hass)

    _soniox_hears(mock_soniox_ws)
    reply = _soniox_speaks(mock_soniox_ws)
    await devices.other.ask()
    await _replied(hass, reply)
    assert "return_timestamps" not in _config(reply.ws)

    devices.agent.reply = ("It is eight degrees.",)
    reply = _soniox_speaks(mock_soniox_ws)
    await _browser_asks(browser)
    await _replied(hass, reply)
    assert "return_timestamps" not in _config(reply.ws)

    assert messages == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_without_a_choice_every_reply_is_published(
    hass, mock_catalog, mock_soniox_ws, devices, messages, hass_ws_client
):
    """Each with its satellite; a browser's with none."""
    entry = await _load(hass, mock_catalog, devices, ON)
    browser = await hass_ws_client(hass)

    _soniox_hears(mock_soniox_ws)
    reply = _soniox_speaks(mock_soniox_ws)
    await devices.other.ask()
    await _replied(hass, reply)

    devices.agent.reply = ("It is eight degrees.",)
    reply = _soniox_speaks(mock_soniox_ws)
    await _browser_asks(browser)
    await _replied(hass, reply)

    assert [start["satellite"] for start in of_type(messages, "start")] == [OTHER, None]
    assert [end["complete"] for end in of_type(messages, "end")] == [True, True]
    await hass.config_entries.async_unload(entry.entry_id)


# -- what a tool says while the reply streams -----------------------------------

ANNOUNCED = "Dinner is ready."


def _stream_of(ws, tool: bool) -> str | None:
    """The stream of what the tool says, or of the reply."""
    return next(
        (m["stream_id"] for m in _texts(ws) if (ANNOUNCED in m["text"]) == tool),
        None,
    )


def _text_ended(ws, stream_id: str | None) -> bool:
    return any(
        isinstance(m, dict) and m.get("text_end") and m["stream_id"] == stream_id
        for m in ws.sent
    )


def _soniox_speaks_tool_and_reply(
    mock_soniox_ws, reply_audio: bytes
) -> SimpleNamespace:
    """Script Soniox: first what the tool says, then the rest of the reply."""
    done = asyncio.Event()

    async def tool_speaks(ws):
        await until(lambda: _stream_of(ws, tool=True), timeout=20)
        return {
            "timestamps": times(ANNOUNCED, 0.05),
            "audio": b64(ID3_TAG + mp3_frames(40)),
            "stream_id": _stream_of(ws, tool=True),
        }

    async def tool_ends(ws):
        stream_id = _stream_of(ws, tool=True)
        await until(lambda: _text_ended(ws, stream_id), timeout=20)
        return {"audio_end": True, "stream_id": stream_id}

    def tool_terminated(ws):
        return {"terminated": True, "stream_id": _stream_of(ws, tool=True)}

    async def reply_speaks(ws):
        stream_id = _stream_of(ws, tool=False)
        await until(lambda: _text_ended(ws, stream_id), timeout=20)
        return {
            "timestamps": times("It is", 0.05),
            "audio": b64(reply_audio),
            "audio_end": True,
            "stream_id": stream_id,
        }

    def reply_terminated(ws):
        done.set()
        return {"terminated": True, "stream_id": _stream_of(ws, tool=False)}

    ws = mock_soniox_ws(
        [tool_speaks, tool_ends, tool_terminated, reply_speaks, reply_terminated],
        url=tts_url(),
    )
    return SimpleNamespace(ws=ws, done=done)


@pytest.mark.parametrize(
    ("reply_format", "options", "published"),
    [
        ("mp3", ON, {"It is": EXAMPLE, ANNOUNCED: None}),
        ("mp3", ONLY_EXAMPLE, {"It is": EXAMPLE}),
        # A reply in a format without timings claims its run all the same.
        ("flac", ON, {ANNOUNCED: None}),
        ("flac", ONLY_EXAMPLE, {}),
    ],
    ids=["mp3", "mp3 for a chosen device", "flac", "flac for a chosen device"],
)
async def test_what_a_tool_says_while_the_reply_streams_is_not_the_reply(
    hass,
    mock_catalog,
    mock_soniox_ws,
    devices,
    messages,
    reply_format,
    options,
    published,
):
    """Such as tts.speak or an announcement on another device: in the same
    conversation, while the run speaks. It names no device."""
    entry = await _load(hass, mock_catalog, devices, options)
    soniox = speech_entities(hass)[2]
    devices.example._attr_tts_options = {ATTR_PREFERRED_FORMAT: reply_format}

    async def handle(self, user_input, chat_log):
        async def deltas():
            yield {"role": "assistant"}
            for part in STREAMED:  # the reply streams from here on
                yield {"content": part}
            # The agent's tool asks for speech, in this conversation.
            speech = tts_component.async_create_stream(
                hass,
                soniox.entity_id,
                language="en",
                options={ATTR_PREFERRED_FORMAT: "mp3"},
            )
            speech.async_set_message(ANNOUNCED)
            async for _ in speech.async_stream_result():
                pass

        async for _ in chat_log.async_add_delta_content_stream(
            self.entity_id, deltas()
        ):
            pass
        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    devices.agent._async_handle_message = MethodType(handle, devices.agent)
    _soniox_hears(mock_soniox_ws)
    reply_audio = (
        ID3_TAG + mp3_frames(20)
        if reply_format == "mp3"
        else b"fLaC\x80\x00\x00\x00" + bytes(100)
    )
    soniox_speaks = _soniox_speaks_tool_and_reply(mock_soniox_ws, reply_audio)

    await devices.example.ask()
    await _replied(hass, soniox_speaks)

    assert ("intent-progress", {"tts_start_streaming": True}) in devices.example.events
    chars: dict[str, str] = {}
    for payload in of_type(messages, "times"):
        chars[payload["id"]] = chars.get(payload["id"], "") + payload["chars"]
    said = {
        chars[start["id"]]: start["satellite"] for start in of_type(messages, "start")
    }
    assert said == published
    assert len(of_type(messages, "end")) == len(published)
    await hass.config_entries.async_unload(entry.entry_id)


# -- the lookup, with the runs Home Assistant keeps ----------------------------


def _run(conversation_id: str | None, satellite_id: str | None, *events):
    """A run as Home Assistant keeps it: run-start, then these events."""
    start = {"pipeline": "a pipeline", "language": "en"}
    if conversation_id is not None:
        start["conversation_id"] = conversation_id
    if satellite_id is not None:  # as Home Assistant: only for a satellite
        start["satellite_id"] = satellite_id
    return SimpleNamespace(
        events=[
            SimpleNamespace(type="run-start", data=start),
            *(
                SimpleNamespace(type=kind, data=data)
                for kind, data in (
                    event if isinstance(event, tuple) else (event, None)
                    for event in events
                )
            ),
        ]
    )


HEARD = ("stt-start", "stt-end", "intent-start")
ENGINE = "tts.example"
SPEAKS = ("tts-start", {"engine": ENGINE, "tts_input": "It is seven degrees."})
SPEAKS_ELSEWHERE = ("tts-start", {"engine": "tts.other", "tts_input": "It is."})
STREAMS = ("intent-progress", {"tts_start_streaming": True})
WRITES = ("intent-progress", {"chat_log_delta": {"content": "It is"}})

KNOWN = {
    "a satellite whose reply starts": (
        [_run("ours", EXAMPLE, *HEARD, SPEAKS)],
        EXAMPLE,
    ),
    "a satellite whose streamed reply starts": (
        [_run("ours", EXAMPLE, *HEARD, WRITES, STREAMS, WRITES)],
        EXAMPLE,
    ),
    "a browser": ([_run("ours", None, "intent-start", SPEAKS)], None),
    "after another device's reply in the same conversation": (
        [
            _run("ours", OTHER, *HEARD, SPEAKS, "tts-end", "run-end"),
            _run("ours", EXAMPLE, *HEARD, SPEAKS),
        ],
        EXAMPLE,
    ),
    "while another conversation speaks": (
        [_run("theirs", OTHER, *HEARD, SPEAKS), _run("ours", EXAMPLE, *HEARD, SPEAKS)],
        EXAMPLE,
    ),
    "while another engine speaks in the conversation": (
        [
            _run("ours", OTHER, *HEARD, SPEAKS_ELSEWHERE),
            _run("ours", EXAMPLE, *HEARD, SPEAKS),
        ],
        EXAMPLE,
    ),
}

UNKNOWN = {
    "the reply was handed over": [_run("ours", EXAMPLE, *HEARD, SPEAKS, "tts-end")],
    "the run is over": [_run("ours", EXAMPLE, *HEARD, STREAMS, "run-end")],
    "the run broke off": [_run("ours", EXAMPLE, *HEARD, "error", "run-end")],
    "no run speaks yet": [_run("ours", EXAMPLE, *HEARD, WRITES)],
    "only another conversation speaks": [_run("theirs", OTHER, *HEARD, SPEAKS)],
    "the run speaks through another engine": [
        _run("ours", EXAMPLE, *HEARD, SPEAKS_ELSEWHERE)
    ],
    "two devices speak in the conversation": [
        _run("ours", EXAMPLE, *HEARD, SPEAKS),
        _run("ours", None, "intent-start", SPEAKS),
    ],
    "no runs are kept": [],
}


def _in_conversation(hass, conversation_id: str):
    """Enter a conversation as the pipeline of Home Assistant does."""
    get = chat_session.async_get_chat_session
    if "context" in inspect.signature(get).parameters:
        # Home Assistant 2026 asks whose conversation it is; None is nobody's.
        return get(hass, conversation_id, context=None)
    return get(hass, conversation_id)


@pytest.fixture
async def runs(hass, monkeypatch):
    """Let a test say which runs Home Assistant keeps, and the engine of their
    pipeline."""
    for component in ("homeassistant", "assist_pipeline"):
        assert await async_setup_component(hass, component, {}) is True
    data = hass.data[assist_pipeline.KEY_ASSIST_PIPELINE]
    pipelines = data.pipeline_store.data

    def keep(runs: list, engine: str = ENGINE) -> None:
        monkeypatch.setattr(
            data,
            "pipeline_debug",
            {"a pipeline": {f"run {index}": run for index, run in enumerate(runs)}},
        )
        pipelines["a pipeline"] = SimpleNamespace(tts_engine=engine)

    yield keep
    # Gone before Home Assistant stops and saves its pipelines.
    pipelines.pop("a pipeline", None)


def _claims() -> deque[tuple[str, str]]:
    return deque(maxlen=CLAIMED_RUNS)


@pytest.mark.parametrize("case", KNOWN)
async def test_the_run_that_speaks_names_the_device(hass, runs, case):
    kept, satellite = KNOWN[case]
    runs(kept)
    with _in_conversation(hass, "ours"):
        assert replying_satellite(hass, ENGINE, _claims()) == satellite


@pytest.mark.parametrize("case", UNKNOWN)
async def test_otherwise_the_device_is_unknown(hass, runs, case):
    """Nothing that looks different: no reason to warn."""
    runs(UNKNOWN[case])
    with _in_conversation(hass, "ours"), pytest.raises(UnknownOrigin) as raised:
        replying_satellite(hass, ENGINE, _claims())
    assert not isinstance(raised.value, LooksDifferent)


async def test_a_streamed_reply_of_a_pipeline_with_another_engine_is_unknown(
    hass, runs
):
    """Before tts-start, the run's engine is that of its pipeline."""
    runs([_run("ours", EXAMPLE, *HEARD, STREAMS)], engine="tts.other")
    with _in_conversation(hass, "ours"), pytest.raises(UnknownOrigin):
        replying_satellite(hass, ENGINE, _claims())


async def test_only_the_first_request_of_a_run_is_its_reply(hass, runs):
    """What a tool says while the reply streams is not taken for the reply;
    the next run is claimed by its own reply."""
    claims = _claims()
    runs([_run("ours", EXAMPLE, *HEARD, STREAMS)])
    with _in_conversation(hass, "ours"):
        assert replying_satellite(hass, ENGINE, claims) == EXAMPLE
        with pytest.raises(UnknownOrigin) as raised:
            replying_satellite(hass, ENGINE, claims)
        assert not isinstance(raised.value, LooksDifferent)

        runs(
            [
                _run("ours", EXAMPLE, *HEARD, STREAMS, SPEAKS, "tts-end"),
                _run("ours", EXAMPLE, *HEARD, SPEAKS),
            ]
        )
        assert replying_satellite(hass, ENGINE, claims) == EXAMPLE
    assert list(claims) == [("a pipeline", "run 0"), ("a pipeline", "run 1")]


async def test_a_reply_outside_a_conversation_is_unknown(hass, runs):
    """Such as one of the tts.speak action, while a satellite speaks."""
    runs([_run("ours", EXAMPLE, *HEARD, SPEAKS)])
    with pytest.raises(UnknownOrigin):
        replying_satellite(hass, ENGINE, _claims())


async def test_without_assist_pipelines_the_device_is_unknown(hass):
    """Home Assistant can run without them: nothing looks different then."""
    with pytest.raises(UnknownOrigin) as raised:
        replying_satellite(hass, ENGINE, _claims())
    assert not isinstance(raised.value, LooksDifferent)


# What a release of Home Assistant could change in the parts that tell whose
# reply it is, as the integration then finds them. All but the first look
# different; the first cannot be told from a reply outside a conversation.
CHANGES = {
    "the context holds no conversation": lambda patched, data: patched.setattr(
        chat_session, "current_session", ContextVar("other", default=None)
    ),
    "the context has another name": lambda patched, data: patched.delattr(
        chat_session, "current_session"
    ),
    "the runs have another key": lambda patched, data: patched.delattr(
        assist_pipeline, "KEY_ASSIST_PIPELINE"
    ),
    "the runs are kept elsewhere": lambda patched, data: patched.delattr(
        data, "pipeline_debug"
    ),
    "a run keeps its events elsewhere": lambda patched, data: patched.setattr(
        data,
        "pipeline_debug",
        {"a pipeline": {"run": SimpleNamespace(steps=[])}},
    ),
    "a run does not name its conversation": lambda patched, data: patched.setattr(
        data,
        "pipeline_debug",
        {"a pipeline": {"run": _run(None, EXAMPLE, *HEARD, STREAMS)}},
    ),
    "tts-start does not name the engine": lambda patched, data: patched.setattr(
        data,
        "pipeline_debug",
        {"a pipeline": {"run": _run("ours", EXAMPLE, *HEARD, "tts-start")}},
    ),
    "the pipelines are found elsewhere": lambda patched, data: patched.delattr(
        assist_pipelines, "async_get_pipeline"
    ),
}


@pytest.mark.parametrize("change", CHANGES)
async def test_a_change_in_home_assistant_is_unknown(hass, runs, change):
    runs([_run("ours", EXAMPLE, *HEARD, STREAMS)])
    data = hass.data[assist_pipeline.KEY_ASSIST_PIPELINE]
    with _in_conversation(hass, "ours"):
        assert replying_satellite(hass, ENGINE, _claims()) == EXAMPLE
        with pytest.MonkeyPatch.context() as patched:
            CHANGES[change](patched, data)
            with pytest.raises(UnknownOrigin) as raised:
                replying_satellite(hass, ENGINE, _claims())
    looks_different = change != "the context holds no conversation"
    assert isinstance(raised.value, LooksDifferent) is looks_different


# -- a warning, once -------------------------------------------------------------


async def _words(text: str):
    yield text


@pytest.mark.parametrize(
    ("options", "satellites"),
    [(ONLY_EXAMPLE, []), (ON, [None, None])],
    ids=["devices chosen", "none chosen"],
)
async def test_runs_that_look_different_are_told_once(
    hass, mock_catalog, mock_soniox_ws, runs, messages, caplog, options, satellites
):
    """As for the live words: with voice devices chosen the timings then stop,
    else they name no device."""
    entry = await load_entry(hass, mock_catalog, options)
    _, _, soniox = speech_entities(hass)
    runs([SimpleNamespace(steps=[])])  # a run that keeps its events elsewhere

    for _ in range(2):
        reply = _soniox_speaks(mock_soniox_ws)
        with _in_conversation(hass, "ours"):
            response = await soniox.async_stream_tts_audio(
                TTSAudioRequest(
                    language="en",
                    options={ATTR_PREFERRED_FORMAT: "mp3"},
                    message_gen=_words("Okay."),
                )
            )
        assert b"".join([chunk async for chunk in response.data_gen])
        await _replied(hass, reply)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "reply timings" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "look different" in warnings[0]
    assert [start["satellite"] for start in of_type(messages, "start")] == satellites
    await hass.config_entries.async_unload(entry.entry_id)


# -- the claim outlives the entity ----------------------------------------------


@pytest.mark.parametrize("between", ["a reload", "the switch off and on"])
async def test_a_claimed_run_stays_claimed(
    hass, mock_catalog, mock_soniox_ws, runs, messages, between
):
    """Home Assistant keeps which run asked for its own reply, not the entity:
    a reload of the entry while the run speaks (another model, say) makes a
    new entity, and what a tool says next is still not the run's reply."""
    entry = await load_entry(hass, mock_catalog, ON)
    engine = speech_entities(hass)[2].entity_id
    runs([_run("ours", EXAMPLE, *HEARD, STREAMS)], engine=engine)

    async def speak() -> None:
        reply = _soniox_speaks(mock_soniox_ws)
        with _in_conversation(hass, "ours"):
            response = await speech_entities(hass)[2].async_stream_tts_audio(
                TTSAudioRequest(
                    language="en",
                    options={ATTR_PREFERRED_FORMAT: "mp3"},
                    message_gen=_words("Okay."),
                )
            )
        assert b"".join([chunk async for chunk in response.data_gen])
        await _replied(hass, reply)

    await speak()  # the run's own reply
    if between == "a reload":
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    else:
        switch = setting_id(hass, entry, "switch", CONF_TTS_MQTT_REPLY_TIMINGS)
        for service in ("turn_off", "turn_on"):
            await hass.services.async_call(
                "switch", service, {"entity_id": switch}, blocking=True
            )
    assert speech_entities(hass)[2].entity_id == engine
    await speak()  # what a tool says while the run still speaks

    assert [start["satellite"] for start in of_type(messages, "start")] == [
        EXAMPLE,
        None,
    ]
    await hass.config_entries.async_unload(entry.entry_id)
