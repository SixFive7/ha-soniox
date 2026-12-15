"""Reply timings through the TTS entity and the pool, with a fake Soniox.

Soniox sends the times of the characters in frames with or without audio, and
in the frame with audio_end. A reply can take several streams: after a pause at
a sentence end, or when Soniox retires a stream. Without the option, without
MQTT, or for a format whose length cannot be counted, the requests stay exactly
as they were.
"""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import patch

import pytest
from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_PREFERRED_SAMPLE_RATE,
    TTSAudioRequest,
)
from homeassistant.exceptions import HomeAssistantError

from custom_components.soniox.const import (
    CONF_STT_MQTT_SATELLITES,
    CONF_TTS_MODEL,
    CONF_TTS_MQTT_REPLY_TIMINGS,
    CONF_TTS_MQTT_REPLY_TOPIC,
)
from custom_components.soniox.reply_timings import TIMED_FORMATS, Mp3Length

from .helpers import load_entry, speech_entities, tts_url, until
from .reply_frames import (
    ENDS,
    FRAME_SECONDS,
    ID3_TAG,
    STARTS,
    TEXT,
    b64,
    joined,
    mp3_frames,
    mqtt_messages,
    of_type,
    probe_audio,
    probe_frames,
    times,
    wav_header,
)

ON = {CONF_TTS_MQTT_REPLY_TIMINGS: True}


@pytest.fixture
def messages(hass):
    with mqtt_messages(hass) as messages:
        yield messages


class _Text:
    """The text of a reply, as a test hands it over."""

    def __init__(self, *chunks: str) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        for chunk in chunks:
            self._queue.put_nowait(chunk)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def add(self, chunk: str) -> None:
        self._queue.put_nowait(chunk)

    def close(self) -> None:
        self._queue.put_nowait(None)


def _configs(ws) -> list[dict]:
    return [m for m in ws.sent if isinstance(m, dict) and "model" in m]


def _texts(ws) -> list[dict]:
    return [
        m
        for m in ws.sent
        if isinstance(m, dict) and m.get("text") and not m.get("text_end")
    ]


def _ended(ws, stream_id: str) -> bool:
    return any(
        isinstance(m, dict) and m.get("text_end") and m["stream_id"] == stream_id
        for m in ws.sent
    )


def _stream(ws, index: int) -> str:
    """The stream id of the index-th text that went out."""
    return _texts(ws)[index]["stream_id"]


def _speak(index: int, *frames: dict, after_end: bool = False):
    """Frames for the stream of the index-th text, once that text went out.

    after_end: once the stream was also told that its text is over, as Soniox
    sends audio_end and terminated only then.
    """

    def tagged(frame: dict, first: bool):
        async def item(ws):
            if first:
                await until(lambda: len(_texts(ws)) > index, timeout=10)
                if after_end:
                    await until(lambda: _ended(ws, _stream(ws, index)), timeout=10)
            return {**frame, "stream_id": _stream(ws, index)}

        return item

    return [tagged(frame, number == 0) for number, frame in enumerate(frames)]


async def _speech(tts, text, options) -> bytes:
    response = await tts.async_stream_tts_audio(
        TTSAudioRequest(language="nl", options=options, message_gen=text)
    )
    return b"".join([chunk async for chunk in response.data_gen])


async def _the_end(messages) -> dict:
    await until(lambda: of_type(messages, "end"))
    await asyncio.sleep(0)
    (end,) = of_type(messages, "end")
    return end


# -- one stream ----------------------------------------------------------------


async def test_the_probe_through_the_entity(
    hass, mock_catalog, mock_soniox_ws, messages
):
    """Times without audio first, times with the audio_end last: all of them."""
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    frames = probe_frames()
    ws = mock_soniox_ws(
        [*_speak(0, *frames[:-2]), *_speak(0, *frames[-2:], after_end=True)],
        url=tts_url(),
    )

    audio = await _speech(tts, _Text(TEXT, None), {ATTR_PREFERRED_FORMAT: "mp3"})
    end = await _the_end(messages)

    assert audio == probe_audio()
    (config,) = _configs(ws)
    assert config["return_timestamps"] is True
    assert list(config)[-2:] == ["return_timestamps", "stream_id"]
    (start,) = of_type(messages, "start")
    assert {
        key: start[key] for key in ("entity_id", "satellite", "language", "format")
    } == {
        "entity_id": tts.entity_id,
        "satellite": None,
        "language": "nl",
        "format": "mp3",
    }
    assert start["voice"] == config["voice"]
    assert joined(messages) == (TEXT, STARTS, ENDS)
    assert (end["complete"], end["audio"], end["streams"], end["chars"]) == (
        True,
        4.152,
        1,
        len(TEXT),
    )
    assert {message.topic for message in messages} == {"soniox/reply"}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_topic_of_its_own(hass, mock_catalog, mock_soniox_ws, messages):
    entry = await load_entry(
        hass, mock_catalog, {**ON, CONF_TTS_MQTT_REPLY_TOPIC: "display/reply"}
    )
    _, _, tts = speech_entities(hass)
    frames = probe_frames()
    mock_soniox_ws(
        [*_speak(0, *frames[:-2]), *_speak(0, *frames[-2:], after_end=True)],
        url=tts_url(),
    )

    await _speech(tts, _Text(TEXT, None), {ATTR_PREFERRED_FORMAT: "mp3"})
    await _the_end(messages)

    assert {message.topic for message in messages} == {"display/reply"}
    await hass.config_entries.async_unload(entry.entry_id)


# -- several streams -----------------------------------------------------------


def _audio(audio_format: str, seconds: float) -> bytes:
    """One stream's audio: 24 kHz, with the header of its format."""
    if audio_format == "mp3":
        return ID3_TAG + mp3_frames(round(seconds / FRAME_SECONDS))
    samples = bytes(round(seconds * 24000) * 2)
    return wav_header(24000) + samples if audio_format == "wav" else samples


@pytest.mark.parametrize("audio_format", ["mp3", "wav", "pcm_s16le"])
async def test_the_second_stream_starts_where_the_first_ends(
    hass, mock_catalog, mock_soniox_ws, messages, audio_format
):
    """A pause at a sentence end ends the first stream; the second speaks while
    the first still sends its audio, and its times wait for the first's end."""
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    first, second = _audio(audio_format, 1.2), _audio(audio_format, 0.72)
    # The first stream's audio in chunks that cut its header and its frames.
    cut = [first[:20], first[20:5000], first[5000:]]
    ws = mock_soniox_ws(
        [
            *_speak(0, {"timestamps": times("Hallo.", 0.1), "audio": b64(cut[0])}),
            *_speak(0, {"audio": b64(cut[1])}),
            *_speak(1, {"timestamps": times(" Tot ziens.", 0.05)}),
            *_speak(1, {"audio": b64(second[:333])}),
            *_speak(0, {"audio": b64(cut[2]), "audio_end": True}),
            *_speak(0, {"terminated": True}),
            *_speak(
                1,
                {"audio": b64(second[333:]), "audio_end": True},
                {"terminated": True},
                after_end=True,
            ),
        ],
        url=tts_url(),
    )
    text = _Text("Hallo.")
    options = {ATTR_PREFERRED_FORMAT: audio_format, ATTR_PREFERRED_SAMPLE_RATE: 24000}
    task = asyncio.create_task(_speech(tts, text, options))
    await until(lambda: _texts(ws) and _ended(ws, _stream(ws, 0)))
    text.add(" Tot ziens.")
    text.close()
    audio = await task
    end = await _the_end(messages)

    assert len(_configs(ws)) == 2
    assert all(config["return_timestamps"] is True for config in _configs(ws))
    chars, starts, _ = joined(messages)
    assert chars == "Hallo. Tot ziens."
    assert starts[6] == pytest.approx(1.25)
    assert (end["complete"], end["audio"], end["streams"], end["chars"]) == (
        True,
        1.92,
        2,
        17,
    )
    if audio_format == "mp3":
        # The clock and the joined audio agree: 50 + 30 frames, one tag.
        joined_length = Mp3Length()
        joined_length.feed(audio)
        joined_length.close()
        assert joined_length.frames == 80
        assert audio.count(b"ID3") == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_replay_after_a_retirement_speaks_once(
    hass, mock_catalog, mock_soniox_ws, messages
):
    """Soniox retires the stream before its audio (a 408): its times go, and
    the text that the pump sends again speaks once on the clock."""
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    retire = {
        "error_code": 408,
        "error_type": "request_timeout",
        "error_message": "request timeout",
    }
    ws = mock_soniox_ws(
        [
            *_speak(0, {"timestamps": times("Hallo daar.", 0.1)}, retire),
            *_speak(1, {"timestamps": times("Hallo daar.", 0.1)}),
            *_speak(
                1,
                {"audio": b64(ID3_TAG + mp3_frames(30)), "audio_end": True},
                {"terminated": True},
                after_end=True,
            ),
        ],
        url=tts_url(),
    )

    await _speech(tts, _Text("Hallo daar.", None), {ATTR_PREFERRED_FORMAT: "mp3"})
    end = await _the_end(messages)

    assert len(_configs(ws)) == 2
    assert joined(messages)[0] == "Hallo daar."
    assert joined(messages)[1][0] == 0.1
    assert (end["complete"], end["streams"], end["audio"]) == (True, 1, 0.72)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_retirement_after_audio_is_incomplete(
    hass, mock_catalog, mock_soniox_ws, messages
):
    """What sounded stays on the clock; the rest of that text never sounds."""
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    ws = mock_soniox_ws(
        _speak(
            0,
            {"timestamps": times("Hallo", 0.1), "audio": b64(ID3_TAG + mp3_frames(20))},
            {
                "error_code": 408,
                "error_type": "request_timeout",
                "error_message": "request timeout",
            },
        ),
        url=tts_url(),
    )

    await _speech(tts, _Text("Hallo daar.", None), {ATTR_PREFERRED_FORMAT: "mp3"})
    end = await _the_end(messages)

    assert len(_configs(ws)) == 1
    assert joined(messages)[0] == "Hallo"
    assert (end["complete"], end["reason"], end["audio"]) == (
        False,
        "part of the reply did not sound",
        0.48,
    )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_an_error_ends_the_reply_and_its_timings(
    hass, mock_catalog, mock_soniox_ws, messages
):
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    mock_soniox_ws(
        _speak(
            0,
            {"timestamps": times("Hallo", 0.1), "audio": b64(ID3_TAG + mp3_frames(20))},
            {"error_code": 500, "error_message": "internal error"},
        ),
        url=tts_url(),
    )

    with pytest.raises(HomeAssistantError, match="internal error"):
        await _speech(tts, _Text("Hallo daar.", None), {ATTR_PREFERRED_FORMAT: "mp3"})
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (False, "a stream failed")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_strange_frame_never_breaks_the_reply(
    hass, mock_catalog, mock_soniox_ws, messages
):
    """Times that cannot be read end the timings; the audio plays on."""
    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    audio = ID3_TAG + mp3_frames(20)
    mock_soniox_ws(
        [
            *_speak(0, {"timestamps": {"characters": "nonsense"}, "audio": b64(audio)}),
            *_speak(0, {"audio_end": True}, {"terminated": True}, after_end=True),
        ],
        url=tts_url(),
    )

    assert (
        await _speech(tts, _Text("Hallo.", None), {ATTR_PREFERRED_FORMAT: "mp3"})
        == audio
    )
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (
        False,
        "timestamps with lists of different lengths",
    )
    await hass.config_entries.async_unload(entry.entry_id)


async def test_an_unload_mid_reply_holds_up_nothing(hass, mock_catalog, mock_soniox_ws):
    """The end still goes out, as far as MQTT works, from a task that nobody
    waits for: a broker that hangs holds up neither the unload nor the reply."""
    published: list[dict] = []
    broker_hangs = asyncio.Event()

    async def publish(hass, topic, payload, *args, **kwargs) -> None:
        published.append(json.loads(payload))
        if published[-1]["type"] == "end":
            await broker_hangs.wait()

    entry = await load_entry(hass, mock_catalog, ON)
    _, _, tts = speech_entities(hass)
    soniox_waits = asyncio.Event()  # Soniox goes quiet: the reply goes on
    mock_soniox_ws(
        [
            *_speak(
                0,
                {
                    "timestamps": times("Hallo", 0.1),
                    "audio": b64(ID3_TAG + mp3_frames(20)),
                },
            ),
            soniox_waits,
        ],
        url=tts_url(),
    )
    with patch("homeassistant.components.mqtt.async_publish", new=publish):
        hass.config.components.add("mqtt")
        reply = asyncio.create_task(
            _speech(tts, _Text("Hallo daar.", None), {ATTR_PREFERRED_FORMAT: "mp3"})
        )
        await until(lambda: [m for m in published if m["type"] == "times"])

        async with asyncio.timeout(5):
            assert await hass.config_entries.async_unload(entry.entry_id)
            with pytest.raises(HomeAssistantError):
                await reply
        await until(lambda: [m for m in published if m["type"] == "end"])
        broker_hangs.set()
        soniox_waits.set()
        await asyncio.sleep(0.05)

    (end,) = [m for m in published if m["type"] == "end"]
    assert end["complete"] is False
    assert end["reason"] in ("a stream failed", "unloaded")
    assert (end["audio"], end["chars"]) == (0.48, 5)


async def test_only_a_model_known_to_give_the_times_is_asked(
    hass, mock_catalog, mock_soniox_ws, messages, caplog
):
    """Another model might refuse the request: nothing is asked or published,
    and the log says so once."""
    entry = await load_entry(hass, mock_catalog, {**ON, CONF_TTS_MODEL: "tts-rt-v1"})
    _, _, tts = speech_entities(hass)

    for _ in range(2):
        sent = await _requests(hass, mock_soniox_ws, tts, "mp3")
        assert json.loads(sent[0])["model"] == "tts-rt-v1"
        assert "return_timestamps" not in sent[0]
    await asyncio.sleep(0.05)

    assert messages == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "reply timings" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "tts-rt-v1" in warnings[0]
    await hass.config_entries.async_unload(entry.entry_id)


# -- when nothing changes ------------------------------------------------------


def _as_text(sent: list) -> list[str]:
    """The messages to Soniox as JSON text, with numbered stream ids."""
    ids: dict[str, str] = {}
    out = []
    for message in sent:
        if isinstance(message, dict) and "stream_id" in message:
            number = ids.setdefault(message["stream_id"], f"stream-{len(ids) + 1}")
            message = {**message, "stream_id": number}
        out.append(json.dumps(message, ensure_ascii=False))
    return out


async def _requests(hass, mock_soniox_ws, tts, audio_format: str) -> list[str]:
    """Speak one sentence; return the messages that went to Soniox."""
    # Soniox's own flac or aac is not looked at: no times are asked for it.
    audio = _audio(audio_format, 0.48) if audio_format in TIMED_FORMATS else b"audio"
    ws = mock_soniox_ws(
        _speak(
            0,
            {"timestamps": times("Hallo.", 0.1), "audio": b64(audio)},
            {"audio_end": True},
            {"terminated": True},
            after_end=True,
        ),
        url=tts_url(),
    )
    await _speech(tts, _Text("Hallo.", None), {ATTR_PREFERRED_FORMAT: audio_format})
    await hass.async_block_till_done()
    return _as_text(ws.sent)


@pytest.mark.parametrize("audio_format", ["mp3", "wav", "pcm_s16le", "flac", "aac"])
async def test_requests_stay_as_they_were(
    hass, mock_catalog, mock_soniox_ws, audio_format
):
    """Off; on without MQTT; on for a device that is not chosen; on for a
    format without a countable length: the same messages to Soniox, and
    nothing published."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)
    before = await _requests(hass, mock_soniox_ws, tts, audio_format)
    assert "return_timestamps" not in before[0]

    hass.config_entries.async_update_entry(entry, options=ON)
    assert await _requests(hass, mock_soniox_ws, tts, audio_format) == before

    with mqtt_messages(hass) as published:
        hass.config_entries.async_update_entry(
            entry,
            options={**ON, CONF_STT_MQTT_SATELLITES: ["assist_satellite.example"]},
        )
        assert await _requests(hass, mock_soniox_ws, tts, audio_format) == before

        hass.config_entries.async_update_entry(entry, options=ON)
        with_times = await _requests(hass, mock_soniox_ws, tts, audio_format)
        await asyncio.sleep(0.05)

    if audio_format in ("flac", "aac"):
        assert with_times == before
        assert published == []
    else:
        config = json.loads(with_times[0])
        assert list(config)[-2:] == ["return_timestamps", "stream_id"]
        assert config.pop("return_timestamps") is True
        assert [json.dumps(config, ensure_ascii=False), *with_times[1:]] == before
        assert [m.payload["type"] for m in published] == ["start", "times", "end"]
        assert published[-1].payload["complete"] is True
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_switch_counts_from_the_next_reply(
    hass, mock_catalog, mock_soniox_ws, messages
):
    """Like every setting of the entry, without a reload."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)

    for on, replies in ((False, 0), (True, 1), (False, 1)):
        hass.config_entries.async_update_entry(
            entry, options={CONF_TTS_MQTT_REPLY_TIMINGS: on}
        )
        await _requests(hass, mock_soniox_ws, tts, "mp3")
        await asyncio.sleep(0.05)
        assert len(of_type(messages, "end")) == replies
    await hass.config_entries.async_unload(entry.entry_id)
