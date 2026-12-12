"""Live words: the realtime session publishes what Soniox hears over MQTT.

A display can show the words while the user speaks, taken from the session
Home Assistant already runs, instead of opening a Soniox session of its own.
The option is off by default. When it is on, each realtime session publishes
a start, its current text (final and non-final tokens) at most every 100 ms
and an end with the transcript, through Home Assistant's own MQTT integration,
with QoS 0 and not retained. Without MQTT nothing is published, and a broker
that fails or hangs never delays or fails the voice turn.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechResultState,
    SpeechToTextEntity,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.soniox import stt as stt_module
from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_REGION,
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_MQTT_TOPIC,
    DEFAULT_STT_MQTT_TOPIC,
    DOMAIN,
    REGION_US,
    endpoints_for_region,
    is_valid_publish_topic,
)
from custom_components.soniox.live_words import LiveWords

LIVE = {CONF_STT_MQTT_LIVE_WORDS: True}
TOPIC = DEFAULT_STT_MQTT_TOPIC
API_KEY = "test-api-key"
# 0.1 s of the 16 kHz mono 16-bit PCM that Assist streams.
CHUNK = bytes(3200)
_END = {"text": "<end>", "is_final": True}
_START_KEYS = {"type", "id", "seq", "entity_id", "language"}
_TEXT_KEYS = {"type", "id", "seq", "text", "final", "lang"}
_END_KEYS = {"type", "id", "seq", "text", "reason"}


def _word(text: str, *, final: bool = True, lang: str | None = None) -> dict:
    """Return a Soniox token, with the language Soniox identified if given."""
    token: dict = {"text": text, "is_final": final}
    if lang is not None:
        token["language"] = lang
    return token


async def _setup_entry(hass, mock_catalog, options=None):
    """Set up one config entry; return its realtime and async STT entities."""
    mock_catalog()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_API_KEY: API_KEY, CONF_REGION: REGION_US},
        options=dict(options or {}),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    entities = [
        entity
        for platform in hass.data[DATA_ENTITY_PLATFORM][DOMAIN]
        for entity in platform.entities.values()
    ]
    stt_entities = [e for e in entities if isinstance(e, SpeechToTextEntity)]
    realtime = next(e for e in stt_entities if e._mode == "realtime")
    async_ = next(e for e in stt_entities if e._mode == "async")
    return realtime, async_


def _metadata(language: str = "nl") -> SpeechMetadata:
    return SpeechMetadata(
        language=language,
        format=AudioFormats.WAV,
        codec=AudioCodecs.PCM,
        bit_rate=AudioBitRates.BITRATE_16,
        sample_rate=AudioSampleRates.SAMPLERATE_16000,
        channel=AudioChannels.CHANNEL_MONO,
    )


async def _one_chunk_then_hold():
    """Send one chunk, then stay open like a satellite that keeps listening."""
    yield CHUNK
    await asyncio.Event().wait()


async def _speak(entity, timeout: float = 5):
    """Run one realtime turn; return its result."""
    return await asyncio.wait_for(
        entity.async_process_audio_stream(_metadata(), _one_chunk_then_hold()),
        timeout=timeout,
    )


def _check_payload(payload) -> dict:
    """Decode one payload: small JSON text, never audio or the API key."""
    assert isinstance(payload, str)
    assert len(payload.encode("utf-8")) < 1024
    assert API_KEY not in payload
    message = json.loads(payload)
    expected = {"start": _START_KEYS, "text": _TEXT_KEYS, "end": _END_KEYS}
    assert set(message) == expected[message["type"]]
    assert all(isinstance(value, (str, int)) for value in message.values())
    return message


def _published(mqtt_mock, topic: str = TOPIC) -> list[dict]:
    """Return the messages sent through the MQTT client on a topic.

    Every one must be QoS 0 and not retained.
    """
    messages = []
    for call in mqtt_mock.async_publish.call_args_list:
        sent_topic, payload, qos, retain = call.args[:4]
        if sent_topic != topic:
            continue
        assert qos == 0
        assert retain is False
        messages.append(_check_payload(payload))
    return messages


async def _until(condition, timeout: float = 3) -> None:
    """Wait until condition() is true; the publisher runs in the background."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def _ended(messages: list[dict]) -> bool:
    return any(message["type"] == "end" for message in messages)


class _Publisher:
    """Stands in for Home Assistant's MQTT integration at its publish call."""

    def __init__(self) -> None:
        self.sent: list[tuple[float, str, dict]] = []
        self.behaviour = None
        self.calls = 0

    async def __call__(self, hass, topic, payload, qos=0, retain=False, **kwargs):
        self.calls += 1
        assert qos == 0
        assert retain is False
        if self.behaviour is not None:
            await self.behaviour()
        self.sent.append((time.monotonic(), topic, _check_payload(payload)))

    def messages(self, topic: str = TOPIC) -> list[dict]:
        return [message for _, sent_topic, message in self.sent if sent_topic == topic]


@pytest.fixture
def mqtt_publish(hass):
    """Make MQTT look set up and record what the session publishes."""
    publisher = _Publisher()
    with patch("homeassistant.components.mqtt.async_publish", new=publisher):
        hass.config.components.add("mqtt")
        yield publisher


# Home Assistant 2026.x's MQTT client polls paho once a second; the mocked
# client never closes its socket, so that timer outlives a short test.
mqtt_timer_lingers = pytest.mark.parametrize("expected_lingering_timers", [True])


@mqtt_timer_lingers
async def test_live_words_are_off_by_default(
    hass, mock_catalog, mock_soniox_ws, mqtt_mock
):
    """Without the option, a session with MQTT set up publishes nothing."""
    realtime, _ = await _setup_entry(hass, mock_catalog)
    mock_soniox_ws([{"tokens": [_word("Zet de lamp aan"), _END]}, asyncio.Event()])

    with patch.object(stt_module, "LiveWords", wraps=LiveWords) as live_words:
        result = await _speak(realtime)
    await asyncio.sleep(0.2)

    assert result.text == "Zet de lamp aan"
    live_words.assert_not_called()
    assert _published(mqtt_mock) == []


@mqtt_timer_lingers
async def test_live_words_follow_the_session(
    hass, mock_catalog, mock_soniox_ws, mqtt_mock
):
    """Start, the text with its non-final words, then the transcript, in order.

    Each Soniox response waits until the previous message is out, so every
    text is seen; the publish goes through Home Assistant's MQTT integration.
    """
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)

    def after(count: int, frame: dict):
        async def _frame(ws):
            await _until(lambda: len(_published(mqtt_mock)) >= count)
            return frame

        return _frame

    mock_soniox_ws(
        [
            after(1, {"tokens": [_word("Zet", final=False, lang="nl")]}),
            after(
                2,
                {
                    "tokens": [
                        _word("Zet", lang="nl"),
                        _word(" de", lang="nl"),
                        _word(" lamp", final=False, lang="nl"),
                    ]
                },
            ),
            after(
                3,
                {
                    "tokens": [
                        _word(" lamp", lang="nl"),
                        _word(" aan", lang="nl"),
                        _word(".", lang="nl"),
                        _END,
                    ]
                },
            ),
            asyncio.Event(),
        ]
    )

    result = await _speak(realtime)
    await _until(lambda: _ended(_published(mqtt_mock)))
    messages = _published(mqtt_mock)

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Zet de lamp aan."
    session = messages[0]["id"]
    assert len(session) == 8
    assert [m["id"] for m in messages] == [session] * len(messages)
    assert [m["seq"] for m in messages] == list(range(len(messages)))
    assert messages[0] == {
        "type": "start",
        "id": session,
        "seq": 0,
        "entity_id": realtime.entity_id,
        "language": "nl",
    }
    texts = [m for m in messages if m["type"] == "text"]
    assert [m["type"] for m in messages] == ["start", *["text"] * len(texts), "end"]
    assert (texts[0]["text"], texts[0]["final"], texts[0]["lang"]) == ("Zet", "", "nl")
    # The words Soniox may still change come with the ones it will not.
    assert (texts[1]["text"], texts[1]["final"]) == ("Zet de lamp", "Zet de")
    assert messages[-1] == {
        "type": "end",
        "id": session,
        "seq": len(messages) - 1,
        "text": "Zet de lamp aan.",
        "reason": "endpoint detected",
    }


async def test_each_session_has_its_own_id(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish
):
    """A second turn publishes under a new id, counting from 0 again."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)

    for turns in (1, 2):
        mock_soniox_ws(
            [{"tokens": [_word("Ja"), _word(" graag"), _END]}, asyncio.Event()]
        )
        await _speak(realtime)
        await _until(
            lambda: sum(m["type"] == "end" for m in mqtt_publish.messages())
            == turns  # noqa: B023 — awaited within this iteration
        )

    messages = mqtt_publish.messages()
    first, second = dict.fromkeys(m["id"] for m in messages)
    assert first != second
    for session in (first, second):
        own = [m for m in messages if m["id"] == session]
        assert [m["seq"] for m in own] == list(range(len(own)))
        assert own[-1]["text"] == "Ja graag"


async def test_live_words_use_the_configured_topic(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish
):
    """The topic option decides where the words go."""
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {**LIVE, CONF_STT_MQTT_TOPIC: "home/hall/words"}
    )
    mock_soniox_ws([{"tokens": [_word("Hallo"), _END]}, asyncio.Event()])

    await _speak(realtime)
    await _until(lambda: _ended(mqtt_publish.messages("home/hall/words")))

    assert {topic for _, topic, _ in mqtt_publish.sent} == {"home/hall/words"}


async def test_live_words_publish_text_at_most_every_100_ms(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish
):
    """A response every 10 ms gives one text per 100 ms, the last one included.

    The change that arrives inside a window still goes out when it closes.
    """
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)
    words = [f" w{index}" for index in range(30)]

    def response(index: int):
        async def _frame(ws):
            await asyncio.sleep(0.01)
            return {"tokens": [_word("".join(words[: index + 1]), final=False)]}

        return _frame

    async def endpoint_after_a_pause(ws):
        await asyncio.sleep(0.3)
        return {"tokens": [_word("".join(words)), _END]}

    mock_soniox_ws(
        [*(response(index) for index in range(30)), endpoint_after_a_pause, asyncio.Event()]
    )

    started = time.monotonic()
    result = await _speak(realtime)
    elapsed = time.monotonic() - started
    await _until(lambda: _ended(mqtt_publish.messages()))

    texts = [(at, m) for at, _, m in mqtt_publish.sent if m["type"] == "text"]
    assert result.text == "".join(words).strip()
    assert 2 <= len(texts) <= elapsed / 0.1 + 2
    assert len(texts) < 30
    gaps = [later[0] - earlier[0] for earlier, later in itertools.pairwise(texts)]
    assert min(gaps) >= 0.09
    # The newest words of the burst went out once the window closed.
    assert texts[-1][1]["text"] == "".join(words).strip()


async def test_live_words_skip_silently_without_mqtt(
    hass, mock_catalog, mock_soniox_ws, caplog
):
    """With the option on but no MQTT integration, the turn is unchanged."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)
    mock_soniox_ws([{"tokens": [_word("Zet de lamp aan"), _END]}, asyncio.Event()])
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox")

    with patch.object(stt_module, "LiveWords", wraps=LiveWords) as live_words:
        result = await _speak(realtime)

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Zet de lamp aan"
    live_words.assert_not_called()
    assert not [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.soniox")
        and record.levelno >= logging.WARNING
    ]


async def test_a_failing_broker_leaves_the_turn_alone(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish, caplog
):
    """Publishes that raise are skipped with one debug line, nothing louder."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)

    async def refuse():
        raise HomeAssistantError("Error talking to MQTT: not connected")

    mqtt_publish.behaviour = refuse
    mock_soniox_ws(
        [
            {"tokens": [_word("Zet de", final=False)]},
            {"tokens": [_word("Zet de lamp aan"), _END]},
            asyncio.Event(),
        ]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox")

    result = await _speak(realtime)
    # The publisher still tries the start, a text and the end.
    await _until(lambda: mqtt_publish.calls >= 3)
    await asyncio.sleep(0.05)

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Zet de lamp aan"
    soniox_records = [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.soniox")
    ]
    assert not [r for r in soniox_records if r.levelno >= logging.WARNING]
    assert (
        sum("live words not published" in r.getMessage() for r in soniox_records)
        == 1
    )


async def test_a_hanging_broker_does_not_delay_the_turn(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish
):
    """The turn ends at the endpoint while the start still waits for the broker.

    Once the broker answers, the end follows with the transcript; the text
    that waited behind the start is superseded by it.
    """
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)
    broker_answers = asyncio.Event()
    mqtt_publish.behaviour = broker_answers.wait
    mock_soniox_ws([{"tokens": [_word("Zet de lamp aan"), _END]}, asyncio.Event()])

    started = time.monotonic()
    result = await _speak(realtime, timeout=1)

    assert time.monotonic() - started < 0.5
    assert result.text == "Zet de lamp aan"
    assert mqtt_publish.calls == 1
    assert mqtt_publish.sent == []

    broker_answers.set()
    await _until(lambda: _ended(mqtt_publish.messages()))
    messages = mqtt_publish.messages()
    assert [m["type"] for m in messages] == ["start", "end"]
    assert messages[-1]["text"] == "Zet de lamp aan"


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        (
            [{"error_code": 400, "error_message": "Invalid request."}],
            "Soniox error",
        ),
        ([{"tokens": [], "finished": True}], "empty transcript"),
    ],
    ids=["soniox-error", "empty-transcript"],
)
async def test_a_turn_without_a_transcript_still_ends(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish, script, reason
):
    """The end carries an empty text and the reason the session gives."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)
    mock_soniox_ws(script)

    result = await _speak(realtime)
    await _until(lambda: _ended(mqtt_publish.messages()))

    assert result.result == SpeechResultState.ERROR
    end = mqtt_publish.messages()[-1]
    assert (end["type"], end["text"], end["reason"]) == ("end", "", reason)


async def test_a_failed_connection_still_ends(
    hass, mock_catalog, monkeypatch, mqtt_publish
):
    """Soniox unreachable: start and end, and the turn reports its error."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)

    def refuse(self, url, **kwargs):
        raise aiohttp.ClientConnectionError("connection refused")

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", refuse)

    result = await _speak(realtime)
    await _until(lambda: _ended(mqtt_publish.messages()))

    assert result.result == SpeechResultState.ERROR
    messages = mqtt_publish.messages()
    assert [m["type"] for m in messages] == ["start", "end"]
    assert (messages[-1]["text"], messages[-1]["reason"]) == ("", "connection failed")


async def test_a_cancelled_turn_still_ends(
    hass, mock_catalog, mock_soniox_ws, mqtt_publish
):
    """When Home Assistant cancels the turn, the end still goes out."""
    realtime, _ = await _setup_entry(hass, mock_catalog, LIVE)
    mock_soniox_ws([{"tokens": [_word("Zet de", final=False)]}, asyncio.Event()])

    turn = asyncio.create_task(
        realtime.async_process_audio_stream(_metadata(), _one_chunk_then_hold())
    )
    await _until(lambda: len(mqtt_publish.messages()) >= 2)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    await _until(lambda: _ended(mqtt_publish.messages()))

    end = mqtt_publish.messages()[-1]
    assert (end["text"], end["reason"]) == ("", "cancelled")


async def test_the_async_entity_publishes_no_live_words(
    hass, mock_catalog, aioclient_mock, mqtt_publish
):
    """The file API has no words before the end, so it publishes nothing."""
    _, async_ = await _setup_entry(hass, mock_catalog, LIVE)
    endpoints = endpoints_for_region(REGION_US)
    aioclient_mock.post(endpoints.stt_files_url, json={"id": "file-1"})
    aioclient_mock.post(endpoints.stt_transcriptions_url, json={"id": "tr-1"})
    aioclient_mock.get(
        f"{endpoints.stt_transcriptions_url}/tr-1", json={"status": "completed"}
    )
    aioclient_mock.get(
        f"{endpoints.stt_transcriptions_url}/tr-1/transcript",
        json={"text": "Zet de lamp aan"},
    )
    aioclient_mock.delete(f"{endpoints.stt_transcriptions_url}/tr-1")
    aioclient_mock.delete(f"{endpoints.stt_files_url}/file-1")

    async def audio():
        yield CHUNK

    with patch.object(stt_module, "LiveWords", wraps=LiveWords) as live_words:
        result = await async_.async_process_audio_stream(_metadata(), audio())

    assert result.text == "Zet de lamp aan"
    live_words.assert_not_called()
    assert mqtt_publish.calls == 0


@pytest.mark.parametrize(
    ("topic", "valid"),
    [
        ("soniox/live", True),
        ("mirror657/captions/live", True),
        ("woorden", True),
        ("", False),
        (" soniox/live", False),
        ("soniox/#", False),
        ("soniox/+/live", False),
        ("$SYS/soniox", False),
        ("soniox\0live", False),
        ("x" * 65_536, False),
    ],
)
def test_publish_topic_validation(topic, valid):
    assert is_valid_publish_topic(topic) is valid
