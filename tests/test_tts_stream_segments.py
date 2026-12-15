"""Streaming TTS across Soniox stream retirements (issue #8 follow-up).

An LLM pipeline opens the TTS request before any speakable text exists and can
pause for seconds (a tool call). Soniox retires a stream left without text for
a few seconds (a 408 / request_timeout) and has no per-stream keepalive; that
retirement is the signal to open a fresh stream for the next text, every
segment's audio joined into the one byte stream HA asked for. A stream Soniox
retires under us must not fail the request: any text that never reached
synthesis is replayed on the next stream, and a later 400 for the retired
stream is ignored. Text that pauses at a sentence end is text_end'ed after
``SENTENCE_IDLE_TEXT_END`` so tts-rt-v2 speaks it without waiting for the
rest of the reply.

Frames are tagged with the ``stream_id`` of the config/text that precedes them
(a callable scripted item reads the fake's ``.sent``), so the demuxer routes
each frame to the segment the test means — the untagged legacy protocol is only
exercised by the older single-segment tests.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path

import pytest
from homeassistant.components.tts import ATTR_PREFERRED_FORMAT, TTSAudioRequest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.soniox import pool as pool_module
from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_REGION,
    DOMAIN,
    REGION_US,
    endpoints_for_region,
)

FIXTURES = Path(__file__).parent / "fixtures"
_TTS_URL = endpoints_for_region(REGION_US).tts_websocket_url


def _load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _mock_catalog(aioclient_mock):
    endpoints = endpoints_for_region(REGION_US)
    aioclient_mock.get(
        endpoints.tts_models_url,
        text=_load_fixture("models_payload.json"),
        headers={"Content-Type": "application/json"},
    )
    aioclient_mock.get(
        endpoints.voices_url,
        text=_load_fixture("voices_payload.json"),
        headers={"Content-Type": "application/json"},
    )
    aioclient_mock.get(
        endpoints.stt_models_url,
        text=_load_fixture("stt_models_payload.json"),
        headers={"Content-Type": "application/json"},
    )


async def _setup_entry(hass, aioclient_mock):
    """Set up one config entry (mocked catalog); return entry + TTS entity."""
    _mock_catalog(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_API_KEY: "test-api-key", CONF_REGION: REGION_US},
        options={},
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
    tts = next(e for e in entities if e.entity_id.endswith("_text_to_speech"))
    return entry, tts


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _configs(ws) -> list:
    """Per-stream config frames (they name the model)."""
    return [s for s in ws.sent if isinstance(s, dict) and "model" in s]


def _texts(ws) -> list:
    """Non-empty text frames."""
    return [
        s
        for s in ws.sent
        if isinstance(s, dict) and s.get("text") and not s.get("text_end")
    ]


def _text_ends(ws) -> list:
    """text_end frames (the end-of-message finalize or a replay)."""
    return [s for s in ws.sent if isinstance(s, dict) and s.get("text_end")]


def _told_the_end(ws, index: int) -> bool:
    """True once the stream of the index-th text was told that the text is over."""
    stream_id = _sid_for_text(ws, index)
    return any(end["stream_id"] == stream_id for end in _text_ends(ws))


def _tts_conns(factory) -> list:
    return [c for c in factory.connections if c.url.endswith("tts-websocket")]


async def _wait_for(predicate, *, timeout: float = 2.0) -> None:
    for _ in range(max(1, int(timeout / 0.005))):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


class _ScriptedGen:
    """An async text generator a test drives step by step."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def push(self, text: str) -> None:
        self._queue.put_nowait(text)

    def close(self) -> None:
        self._queue.put_nowait(None)


async def _stream_gen(entity, message_gen, options=None):
    """Start a streaming request; return its audio generator."""
    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(
            language="en", options=options or {}, message_gen=message_gen
        )
    )
    return response.data_gen


async def _collect(entity, message_gen, options=None) -> list[bytes]:
    gen = await _stream_gen(entity, message_gen, options)
    return [chunk async for chunk in gen]


async def _unload(hass, entry) -> None:
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id) is True


def _pcm() -> dict:
    # pcm_s16le is headerless, so the joiner passes audio straight through and
    # the tests observe the pool's segment ordering, not header handling.
    return {ATTR_PREFERRED_FORMAT: "pcm_s16le"}


def _sid_for_text(ws, index: int) -> str:
    return _texts(ws)[index]["stream_id"]


# -- pause, retirement, and reopen ---------------------------------------


async def test_pause_retires_segment_and_reopens_same_conn(
    hass, aioclient_mock, mock_soniox_ws
):
    """A pause after text retires stream A; the next text opens stream B."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    retired = asyncio.Event()

    async def _a_audio(ws):
        await _wait_for(lambda: _texts(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _a_retire(ws):
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "request timeout",
        }

    async def _a_term(ws):
        # Only reached after the 408 above was dispatched, so A is retired.
        retired.set()
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    async def _b_audio(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 2)
        return {"audio": _b64(b"BBB"), "stream_id": _sid_for_text(ws, 1)}

    async def _b_end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws(
        [_a_audio, _a_retire, _a_term, _b_audio, _b_end], url=_TTS_URL
    )

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    # The next text must arrive only after A retired, else it would go to A.
    await retired.wait()
    gen.push("World")
    gen.close()
    chunks = await task

    assert chunks == [b"AAA", b"BBB"]
    # One connection for both segments: B reused A's conn.
    assert len(_tts_conns(mock_soniox_ws)) == 1
    configs = _configs(ws)
    assert len(configs) == 2
    assert configs[0]["stream_id"] != configs[1]["stream_id"]
    # The second text went to the fresh stream B.
    assert _texts(ws)[1]["stream_id"] == configs[1]["stream_id"]
    await _unload(hass, entry)


async def test_segment_with_text_stays_open_through_pause(
    hass, aioclient_mock, mock_soniox_ws
):
    """A stream with text is not closed for lack of text before message_gen ends."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _end_after_text_end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _configs(ws)[0]["stream_id"]}

    ws = mock_soniox_ws([_end_after_text_end], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    await _wait_for(lambda: _texts(ws))
    await asyncio.sleep(0.2)  # a long pause with text on the open stream
    assert _text_ends(ws) == []

    gen.close()
    chunks = await task

    assert chunks == []
    # Only the end-of-message text_end, never a client-side close.
    assert len(_text_ends(ws)) == 1
    await _unload(hass, entry)


# -- Soniox retirement ---------------------------------------------------


async def test_retired_preemptive_segment_keeps_conn_and_opens_new(
    hass, aioclient_mock, mock_soniox_ws
):
    """A 408 on the text-less segment is benign; the next text opens a stream."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    delivered = asyncio.Event()

    async def _retire(ws):
        await _wait_for(lambda: _configs(ws))
        delivered.set()
        return {
            "stream_id": _configs(ws)[0]["stream_id"],
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "request timeout",
        }

    async def _b_audio(ws):
        await _wait_for(lambda: len(_configs(ws)) >= 2)
        return {"audio": _b64(b"BBB"), "stream_id": _configs(ws)[1]["stream_id"]}

    async def _b_end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _configs(ws)[1]["stream_id"]}

    ws = mock_soniox_ws([_retire, _b_audio, _b_end], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    await delivered.wait()
    gen.push("Hello")
    gen.close()
    chunks = await task

    assert chunks == [b"BBB"]
    configs = _configs(ws)
    assert len(configs) == 2
    assert configs[1]["stream_id"] != configs[0]["stream_id"]
    # The 408 did not drop the connection.
    assert len(_tts_conns(mock_soniox_ws)) == 1
    await _unload(hass, entry)


async def test_retired_text_is_replayed_and_stray_400_ignored(
    hass, aioclient_mock, mock_soniox_ws
):
    """Text that never reached synthesis is replayed; a late 400 is benign."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire_after_text(ws):
        await _wait_for(lambda: _texts(ws))
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "request timeout",
        }

    async def _stray_400(ws):
        await _wait_for(lambda: len(_configs(ws)) >= 2)
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 400,
            "error_type": "invalid_stream_state",
            "error_message": "invalid stream state",
        }

    async def _b_audio(ws):
        return {"audio": _b64(b"BBB"), "stream_id": _sid_for_text(ws, 1)}

    async def _b_end(ws):
        # A itself gets no text_end when it is retired just before the text ends.
        await _wait_for(lambda: _told_the_end(ws, 1))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws([_retire_after_text, _stray_400, _b_audio, _b_end], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    gen.close()
    chunks = await task

    assert chunks == [b"BBB"]
    texts = _texts(ws)
    # "Hello" went to A, then was replayed on the fresh stream B.
    assert texts[0]["stream_id"] != texts[1]["stream_id"]
    assert texts[1]["text"] == "Hello"
    assert len(_tts_conns(mock_soniox_ws)) == 1
    await _unload(hass, entry)


def _retired_first(ws) -> dict:
    """Return Soniox's frame that retires the stream of the first text."""
    return {
        "stream_id": _sid_for_text(ws, 0),
        "error_code": 408,
        "error_type": "request_timeout",
        "error_message": "request timeout",
    }


async def _spoken_once(hass, entry, ws, reply) -> None:
    """Assert that the text was replayed on a second stream, and spoken there."""
    assert await asyncio.wait_for(reply, timeout=10) == [b"BBB"]
    first, second = _texts(ws)
    assert (first["text"], second["text"]) == ("Hello", "Hello")
    assert first["stream_id"] != second["stream_id"]
    ends = [end["stream_id"] for end in _text_ends(ws)]
    assert ends.count(second["stream_id"]) == 1
    await _unload(hass, entry)


@pytest.mark.parametrize("steps", range(10))
async def test_retirement_right_after_the_text_is_replayed(
    hass, aioclient_mock, mock_soniox_ws, steps
):
    """Soniox retires the stream a few steps of the event loop after the text.

    In one of those steps the reply ended in silence: the stream was finished
    and the text was over, and why the stream finished was not looked at.
    """
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire(ws):
        await _wait_for(lambda: _texts(ws))
        gen.close()
        for _ in range(steps):
            await asyncio.sleep(0)
        return _retired_first(ws)

    async def _speak(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 2 and _told_the_end(ws, 1))
        return {
            "audio": _b64(b"BBB"),
            "terminated": True,
            "stream_id": _sid_for_text(ws, 1),
        }

    ws = mock_soniox_ws([_retire, _speak], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")

    await _spoken_once(hass, entry, ws, reply)


async def test_retirement_while_the_end_is_sent_is_replayed(
    hass, aioclient_mock, mock_soniox_ws
):
    """On a slow connection, the stream is retired while its text_end goes out."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    sending = asyncio.Event()
    retired = asyncio.Event()

    async def _retire(ws):
        await sending.wait()
        return _retired_first(ws)

    async def _speak(ws):
        # Asked for after the frame before it was dealt with.
        retired.set()
        await _wait_for(lambda: len(_texts(ws)) >= 2 and _told_the_end(ws, 1))
        return {
            "audio": _b64(b"BBB"),
            "terminated": True,
            "stream_id": _sid_for_text(ws, 1),
        }

    ws = mock_soniox_ws([_retire, _speak], url=_TTS_URL)
    send_json = ws.send_json

    async def _slow_send_json(data, **kwargs):
        await send_json(data, **kwargs)
        if data.get("text_end"):
            sending.set()
            await retired.wait()

    ws.send_json = _slow_send_json
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    gen.close()

    await _spoken_once(hass, entry, ws, reply)


async def test_retirement_before_the_text_is_over_leaves_the_new_stream_open(
    hass, aioclient_mock, mock_soniox_ws
):
    """The rest of the reply goes to the stream that got the text again."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire(ws):
        await _wait_for(lambda: _texts(ws))
        return _retired_first(ws)

    async def _speak(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 3 and _told_the_end(ws, 1))
        return {
            "audio": _b64(b"BBB"),
            "terminated": True,
            "stream_id": _sid_for_text(ws, 1),
        }

    ws = mock_soniox_ws([_retire, _speak], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Let me check")
    await _wait_for(lambda: len(_texts(ws)) >= 2)
    gen.push(" the garage.")
    gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == [b"BBB"]
    texts = _texts(ws)
    assert [text["text"] for text in texts] == [
        "Let me check",
        "Let me check",
        " the garage.",
    ]
    assert texts[0]["stream_id"] != texts[1]["stream_id"] == texts[2]["stream_id"]
    assert [end["stream_id"] for end in _text_ends(ws)] == [texts[1]["stream_id"]]
    await _unload(hass, entry)


async def test_retirement_after_the_text_was_spoken_ends_the_reply(
    hass, aioclient_mock, mock_soniox_ws
):
    """There is nothing to repeat then, and nothing to wait for."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _speak(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _retire(ws):
        return _retired_first(ws)

    ws = mock_soniox_ws([_speak, _retire, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == [b"AAA"]
    assert len(_texts(ws)) == 1
    await _unload(hass, entry)


# -- connection lifetime -------------------------------------------------


async def test_borrowed_conn_survives_segments_and_closes_at_end(
    hass, aioclient_mock, mock_soniox_ws
):
    """A borrowed conn spans both segments and closes only at request end."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    retired = asyncio.Event()

    async def _a_audio(ws):
        await _wait_for(lambda: _texts(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _a_retire(ws):
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "request timeout",
        }

    async def _a_term(ws):
        retired.set()
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    async def _b_audio(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 2)
        return {"audio": _b64(b"BBB"), "stream_id": _sid_for_text(ws, 1)}

    async def _b_end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws(
        [_a_audio, _a_retire, _a_term, _b_audio, _b_end], url=_TTS_URL
    )

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    await retired.wait()
    gen.push("World")
    await _wait_for(lambda: len(_configs(ws)) >= 2)  # B open on the same conn
    assert ws.closed is False  # not torn down between segments

    gen.close()
    chunks = await task

    assert chunks == [b"AAA", b"BBB"]
    assert len(_tts_conns(mock_soniox_ws)) == 1
    assert ws.closed is True  # closed once the whole request ended
    await _unload(hass, entry)


async def test_warm_conn_survives_segments(
    hass, aioclient_mock, mock_soniox_ws
):
    """A warm conn carries both segments and stays warm after the request."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    retired = asyncio.Event()

    async def _a_audio(ws):
        await _wait_for(lambda: _texts(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _a_retire(ws):
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "request timeout",
        }

    async def _a_term(ws):
        retired.set()
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    async def _b_audio(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 2)
        return {"audio": _b64(b"BBB"), "stream_id": _sid_for_text(ws, 1)}

    async def _b_end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    # The trailing never-set gate keeps the fake recv loop open after the last
    # frame, so the conn is only closed by the pool (unload), not by script EOF.
    hold = asyncio.Event()
    ws = mock_soniox_ws(
        [_a_audio, _a_retire, _a_term, _b_audio, _b_end, hold], url=_TTS_URL
    )

    entry.runtime_data.tts_pool.async_warm()
    await _wait_for(lambda: _configs(ws))  # the warm-up config
    assert len(_tts_conns(mock_soniox_ws)) == 1  # the warm conn

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    await retired.wait()
    gen.push("World")
    # configs = warm-up, A, B
    await _wait_for(lambda: len(_configs(ws)) >= 3)
    gen.close()
    chunks = await task

    assert chunks == [b"AAA", b"BBB"]
    assert len(_tts_conns(mock_soniox_ws)) == 1  # no extra dial for segment B
    assert ws.closed is False  # warm conn survived the request
    await _unload(hass, entry)
    assert ws.closed is True  # pool shutdown closed it


# -- replay loop guard ----------------------------------------------------


async def test_replayed_text_retired_again_fails_instead_of_looping(
    hass, aioclient_mock, mock_soniox_ws
):
    """A second retirement of already-replayed text fails, not replays forever."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire(ws, index):
        # Every text-carrying stream is retired with a 408 and produces no audio.
        await _wait_for(lambda: len(_texts(ws)) >= index + 1)
        return {
            "stream_id": _sid_for_text(ws, index),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "no text",
        }

    async def _a_retire(ws):
        return await _retire(ws, 0)

    async def _a_term(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    async def _b_retire(ws):
        return await _retire(ws, 1)

    async def _b_term(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws([_a_retire, _a_term, _b_retire, _b_term], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    with pytest.raises(HomeAssistantError):
        # Before the guard this loops (replay -> retire -> replay ...); bound it
        # so a regression fails the test instead of hanging the suite.
        await asyncio.wait_for(task, timeout=3)
    gen.close()
    assert len(_configs(ws)) == 2  # pre-emptive stream + exactly one replay
    await _unload(hass, entry)


# -- sentence-end idle text_end ---------------------------------------------


@pytest.fixture
def short_idle(monkeypatch):
    """Shrink the sentence-end idle so the tests pause past it quickly."""
    monkeypatch.setattr(pool_module, "SENTENCE_IDLE_TEXT_END", 0.05)


async def test_sentence_pause_text_ends_and_next_text_opens_new_stream(
    hass, aioclient_mock, mock_soniox_ws, short_idle
):
    """A paused sentence gets its own text_end; audio stays in segment order."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _a1(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"A1"), "stream_id": _sid_for_text(ws, 0)}

    async def _b1(ws):
        # B's audio lands while A is still streaming; it must play after A.
        await _wait_for(lambda: len(_texts(ws)) >= 2)
        return {"audio": _b64(b"B1"), "stream_id": _sid_for_text(ws, 1)}

    async def _a2(ws):
        return {"audio": _b64(b"A2"), "stream_id": _sid_for_text(ws, 0)}

    async def _a_term(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    async def _b_term(ws):
        await _wait_for(lambda: len(_text_ends(ws)) >= 2)
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws([_a1, _b1, _a2, _a_term, _b_term], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Let me check the garage sensor for you.")
    await _wait_for(lambda: _text_ends(ws))
    gen.push("The door is closed.")
    gen.close()
    chunks = await task

    assert chunks == [b"A1", b"A2", b"B1"]
    configs = _configs(ws)
    assert len(configs) == 2
    ends = _text_ends(ws)
    assert [e["stream_id"] for e in ends] == [
        configs[0]["stream_id"],
        configs[1]["stream_id"],
    ]
    assert _texts(ws)[1]["stream_id"] == configs[1]["stream_id"]
    await _unload(hass, entry)


async def test_fast_text_after_sentence_stays_on_one_stream(
    hass, aioclient_mock, mock_soniox_ws, monkeypatch
):
    """Text arriving inside the idle window keeps the stream; one text_end."""
    monkeypatch.setattr(pool_module, "SENTENCE_IDLE_TEXT_END", 0.5)
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    ws = mock_soniox_ws([_end], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello there.")
    await _wait_for(lambda: _texts(ws))
    await asyncio.sleep(0.05)
    gen.push(" How are you?")
    await _wait_for(lambda: len(_texts(ws)) >= 2)
    await asyncio.sleep(0.05)
    assert _text_ends(ws) == []
    gen.close()
    await task

    assert len(_configs(ws)) == 1
    assert {t["stream_id"] for t in _texts(ws)} == {_configs(ws)[0]["stream_id"]}
    assert len(_text_ends(ws)) == 1
    await _unload(hass, entry)


async def test_pause_mid_sentence_does_not_text_end(
    hass, aioclient_mock, mock_soniox_ws, short_idle
):
    """Without closing punctuation a pause past the idle keeps the stream open."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _end(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    ws = mock_soniox_ws([_end], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Let me check the")
    await _wait_for(lambda: _texts(ws))
    await asyncio.sleep(0.2)  # four idle windows
    assert _text_ends(ws) == []
    gen.push(" garage.")
    gen.close()
    await task

    assert len(_configs(ws)) == 1
    assert len(_text_ends(ws)) == 1
    await _unload(hass, entry)


async def test_end_of_message_after_sentence_text_end_sends_no_second(
    hass, aioclient_mock, mock_soniox_ws, short_idle
):
    """message_gen ending after an idle text_end adds no second text_end."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _audio(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _term(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    ws = mock_soniox_ws([_audio, _term], url=_TTS_URL)

    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Okay.")
    await _wait_for(lambda: _text_ends(ws))
    await asyncio.sleep(0.1)
    gen.close()
    chunks = await task

    assert chunks == [b"AAA"]
    assert len(_configs(ws)) == 1
    assert len(_text_ends(ws)) == 1
    await _unload(hass, entry)


# -- warnings when a reply may be cut short -----------------------------------
#
# Soniox ends a stream that spoke all its text with audio_end and then
# terminated (https://soniox.com/docs/tts/rt/termination). Every other end of a
# request stream may leave the end of the reply unspoken, and the satellite
# only notices that the audio stopped: these ends are warnings, so a reply
# that was cut short can be traced afterwards. The warnings carry sizes, never
# the text.


def _cut_warnings(caplog) -> list[str]:
    """Warnings of the pool."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == pool_module.__name__ and record.levelno >= logging.WARNING
    ]


def _no_text_in(warnings: list[str], *texts: str) -> bool:
    """True when no warning holds any of the texts of the reply."""
    return not any(text.strip() in warning for warning in warnings for text in texts)


async def test_a_reply_that_ends_with_audio_end_warns_nothing(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """The documented end: audio_end, then terminated."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _last_audio(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {
            "audio": _b64(b"AAA"),
            "audio_end": True,
            "stream_id": _sid_for_text(ws, 0),
        }

    async def _terminated(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    mock_soniox_ws([_last_audio, _terminated, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello there.")
    gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == [b"AAA"]
    assert _cut_warnings(caplog) == []
    await _unload(hass, entry)
    assert _cut_warnings(caplog) == []


async def test_a_stream_ended_without_audio_end_is_a_warning(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """terminated without audio_end, an error or a 408 before it."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    text = "Hello there, this is the whole reply."

    async def _audio(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _terminated(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 0)}

    ws = mock_soniox_ws([_audio, _terminated, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push(text)
    gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == [b"AAAA"]
    assert _cut_warnings(caplog) == [
        (
            f"Soniox TTS stream {_sid_for_text(ws, 0)} was ended by Soniox without "
            "audio_end, so the reply may be cut short (4 bytes of audio, "
            f"{len(text)} characters of text sent, text_end sent)"
        )
    ]
    await _unload(hass, entry)


async def test_an_empty_stream_ended_without_audio_end_warns_nothing(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """A reply without text ends its stream with text_end: nothing to lose."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _terminated(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"terminated": True, "stream_id": _text_ends(ws)[0]["stream_id"]}

    ws = mock_soniox_ws([_terminated, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == []
    assert _texts(ws) == []
    assert _cut_warnings(caplog) == []
    await _unload(hass, entry)


@pytest.mark.parametrize(
    ("text", "text_end"),
    [("Hello there.", "text_end sent"), ("Let me check", "no text_end sent")],
)
async def test_a_retirement_after_speech_is_a_warning(
    hass, aioclient_mock, mock_soniox_ws, caplog, text, text_end
):
    """A 408 after audio: what was not spoken yet is not sent again."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _audio(ws):
        await _wait_for(lambda: _texts(ws))
        if text.endswith("."):
            await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _retire(ws):
        return {**_retired_first(ws), "request_id": "req-408"}

    ws = mock_soniox_ws([_audio, _retire, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push(text)
    if text.endswith("."):
        gen.close()
    else:
        # The text pauses mid-sentence (a tool call) and Soniox retires the
        # stream meanwhile; the reply then ends.
        await _wait_for(lambda: any("retired" in w for w in _cut_warnings(caplog)))
        gen.close()

    assert await asyncio.wait_for(reply, timeout=10) == [b"AAA"]
    warnings = _cut_warnings(caplog)
    assert warnings == [
        (
            f"Soniox TTS stream {_sid_for_text(ws, 0)} was retired by Soniox "
            "(request timeout) after it had spoken; text sent to it may be "
            "unspoken and is not sent again, so the reply may be cut short (3 "
            f"bytes of audio, {len(text)} characters of text sent, {text_end}, "
            "request_id req-408)"
        )
    ]
    assert _no_text_in(warnings, text)
    assert len(_texts(ws)) == 1  # nothing was sent again
    await _unload(hass, entry)


async def test_a_retirement_before_speech_warns_nothing(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """A 408 on text that never spoke is replayed: nothing is lost."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire(ws):
        await _wait_for(lambda: _texts(ws))
        return _retired_first(ws)

    async def _speak(ws):
        await _wait_for(lambda: len(_texts(ws)) >= 2 and _told_the_end(ws, 1))
        return {
            "audio": _b64(b"BBB"),
            "audio_end": True,
            "stream_id": _sid_for_text(ws, 1),
        }

    async def _terminated(ws):
        return {"terminated": True, "stream_id": _sid_for_text(ws, 1)}

    ws = mock_soniox_ws([_retire, _speak, _terminated, asyncio.Event()], url=_TTS_URL)
    reply = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    gen.close()

    await _spoken_once(hass, entry, ws, reply)
    assert _cut_warnings(caplog) == []


async def test_an_error_after_speech_is_a_warning(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """An error frame ends the stream, after the audio that came before it."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    text = "Hello there."

    async def _audio(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    async def _error(ws):
        return {
            "stream_id": _sid_for_text(ws, 0),
            "error_code": 500,
            "error_type": "internal_error",
            "error_message": "Internal error",
            "request_id": "req-500",
        }

    ws = mock_soniox_ws([_audio, _error, asyncio.Event()], url=_TTS_URL)
    audio = await _stream_gen(tts, gen, _pcm())
    gen.push(text)
    gen.close()
    chunks = []
    with pytest.raises(HomeAssistantError):
        async with asyncio.timeout(10):
            async for chunk in audio:
                chunks.append(chunk)

    assert chunks == [b"AAA"]
    warnings = _cut_warnings(caplog)
    assert warnings == [
        (
            f"Soniox TTS stream {_sid_for_text(ws, 0)} ended with an error, so "
            "the reply may be cut short: Soniox TTS streaming error 500: Internal "
            f"error (3 bytes of audio, {len(text)} characters of text sent, "
            "text_end sent, request_id req-500)"
        )
    ]
    assert _no_text_in(warnings, text)
    await _unload(hass, entry)


async def test_a_lost_connection_is_a_warning(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """The connection closes after the first audio of the reply."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()
    text = "Hello there."

    async def _audio(ws):
        await _wait_for(lambda: _text_ends(ws))
        return {"audio": _b64(b"AAA"), "stream_id": _sid_for_text(ws, 0)}

    # The script ends after the audio: Soniox closed the connection.
    ws = mock_soniox_ws([_audio], url=_TTS_URL)
    audio = await _stream_gen(tts, gen, _pcm())
    gen.push(text)
    gen.close()
    chunks = []
    with pytest.raises(HomeAssistantError):
        async with asyncio.timeout(10):
            async for chunk in audio:
                chunks.append(chunk)

    assert chunks == [b"AAA"]
    assert _cut_warnings(caplog) == [
        (
            f"Soniox TTS stream {_sid_for_text(ws, 0)} ended with an error, so "
            "the reply may be cut short: Soniox TTS streaming connection failed: "
            f"peer closed connection (3 bytes of audio, {len(text)} characters "
            "of text sent, text_end sent)"
        )
    ]
    await _unload(hass, entry)


async def test_a_failed_request_is_a_warning(
    hass, aioclient_mock, mock_soniox_ws, caplog
):
    """Replayed text retired again ends the reply in silence: a warning."""
    entry, tts = await _setup_entry(hass, aioclient_mock)
    gen = _ScriptedGen()

    async def _retire(ws, index):
        await _wait_for(lambda: len(_texts(ws)) >= index + 1)
        return {
            "stream_id": _sid_for_text(ws, index),
            "error_code": 408,
            "error_type": "request_timeout",
            "error_message": "no text",
        }

    async def _a_retire(ws):
        return await _retire(ws, 0)

    async def _b_retire(ws):
        return await _retire(ws, 1)

    ws = mock_soniox_ws([_a_retire, _b_retire, asyncio.Event()], url=_TTS_URL)
    task = asyncio.create_task(_collect(tts, gen, _pcm()))
    gen.push("Hello")
    with pytest.raises(HomeAssistantError):
        await asyncio.wait_for(task, timeout=3)
    gen.close()

    warnings = _cut_warnings(caplog)
    assert warnings == [
        (
            "Soniox TTS request failed, so the reply may be cut short: Soniox "
            f"TTS stream {_sid_for_text(ws, 1)} retired twice before speaking"
        )
    ]
    assert _no_text_in(warnings, "Hello")
    await _unload(hass, entry)
