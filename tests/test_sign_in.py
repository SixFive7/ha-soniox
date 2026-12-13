"""The API key goes with the WebSocket connection, and a refused key is reported.

From 15 January 2027 Soniox refuses a connection that only names the key in a
message (https://docs.soniox.com/authentication/websocket-authentication). It
takes the connection first, and gives the reason in an error frame after that.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from homeassistant.components.stt import SpeechResultState
from homeassistant.components.tts import TTSAudioRequest
from homeassistant.exceptions import HomeAssistantError

from custom_components.soniox.const import CONF_API_KEY, CONF_REGION, REGION_US

from .helpers import (
    audio,
    load_entry,
    metadata,
    pair_pipeline,
    speech_entities,
    stt_url,
    tts_url,
    until,
)

HEARD = {"tokens": [{"text": "hello", "is_final": True}], "finished": True}
REFUSED = {
    "error_code": 401,
    "error_type": "unauthenticated",
    "error_message": "Incorrect API key provided.",
}
LIMIT = "Concurrent WebSocket connections limit for text-to-speech has been exceeded."


@pytest.fixture
async def soniox(monkeypatch, socket_enabled):
    """A real WebSocket server in Soniox's place, so the real client connects.

    ``received`` holds the address, the Authorization header and the frames of
    every connection. Without the right key in the header, a connection gets
    the reason at its first message and is closed.
    """
    server = SimpleNamespace(api_key="test-api-key", received=[])

    async def accept(request: web.Request) -> web.WebSocketResponse:
        connection = web.WebSocketResponse()
        await connection.prepare(request)
        key = request.headers.get("Authorization")
        frames: list[str | bytes] = []
        server.received.append((request.path, key, frames))
        async for message in connection:
            frames.append(message.data)
            if key != f"Bearer {server.api_key}":
                await connection.send_json(REFUSED)
                break
            if message.data == "":
                await connection.send_json(HEARD)
            elif message.type is aiohttp.WSMsgType.TEXT:
                text = json.loads(message.data)
                if text.get("text_end"):
                    spoken = base64.b64encode(b"spoken").decode()
                    await connection.send_json(
                        {
                            "audio": spoken,
                            "terminated": True,
                            "stream_id": text["stream_id"],
                        }
                    )
        return connection

    app = web.Application()
    app.router.add_get("/{name}", accept)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    address = f"ws://127.0.0.1:{runner.addresses[0][1]}"
    session = aiohttp.ClientSession()
    connect = aiohttp.ClientSession.ws_connect

    def connect_here(self, url, *, heartbeat, **kwargs):
        # Without the heartbeat: aiohttp can start its timer again when a closed
        # connection still gets data, and no test may leave a timer behind.
        return connect(session, f"{address}/{url.rpartition('/')[2]}", **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", connect_here)
    yield server
    await session.close()
    await runner.cleanup()


async def _say(tts) -> bytes:
    """Speak one sentence; return the audio."""

    async def message():
        yield "Hello."

    response = await tts.async_stream_tts_audio(
        TTSAudioRequest(language="en", options={}, message_gen=message())
    )
    return b"".join([chunk async for chunk in response.data_gen])


# -- where the key goes --------------------------------------------------------


async def test_the_key_is_in_the_header_and_nowhere_else(hass, mock_catalog, soniox):
    """On the three kinds of connection: to hear, warmed for a reply, for a reply."""
    entry = await load_entry(hass, mock_catalog)
    realtime, _, tts = speech_entities(hass)
    await pair_pipeline(hass, realtime.entity_id, tts.entity_id)

    result = await realtime.async_process_audio_stream(metadata(), audio())
    await until(lambda: len(soniox.received) == 2 and soniox.received[1][2])
    await entry.runtime_data.tts_pool.async_shutdown()
    spoken = await _say(tts)

    assert result.text == "hello"
    assert spoken == b"spoken"
    key = "Bearer test-api-key"
    assert [connection[:2] for connection in soniox.received] == [
        ("/transcribe-websocket", key),
        ("/tts-websocket", key),
        ("/tts-websocket", key),
    ]
    for _, _, frames in soniox.received:
        assert json.loads(frames[0])["model"]
        for frame in frames:
            text = frame if isinstance(frame, str) else frame.decode("latin-1")
            assert "api_key" not in text
            assert "test-api-key" not in text


async def test_a_new_key_goes_with_the_next_connections(hass, mock_catalog, soniox):
    """After the key was changed, Soniox no longer sees the old one."""
    entry = await load_entry(hass, mock_catalog)
    soniox.api_key = "another-key"
    flow = await entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_API_KEY: "another-key", CONF_REGION: REGION_US}
    )
    await hass.async_block_till_done()
    realtime, _, tts = speech_entities(hass)

    result = await realtime.async_process_audio_stream(metadata(), audio())

    assert result.text == "hello"
    assert await _say(tts) == b"spoken"


@pytest.mark.parametrize(
    ("headers", "code"),
    [
        (None, 401),
        ({"Authorization": "test-api-key"}, 400),
        ({"Authorization": "Bearer another-key"}, 401),
        ({"Authorization": "Bearer test-api-key"}, None),
    ],
    ids=["no key", "no Bearer", "another key", "the key"],
)
async def test_the_fake_server_looks_at_the_key(mock_soniox_ws, headers, code):
    """The other tests notice a wrong sign-in only if their server does."""
    mock_soniox_ws([HEARD])
    async with (
        aiohttp.ClientSession() as session,
        session.ws_connect(stt_url(), headers=headers) as connection,
    ):
        await connection.send_json({"model": "stt-rt-v6"})
        frames = [json.loads(message.data) async for message in connection]

    assert [frame.get("error_code") for frame in frames] == [code]
    missing = [] if headers else [f"no Authorization header on {stt_url()}"]
    assert mock_soniox_ws.mistakes() == missing
    mock_soniox_ws.without_header.clear()


@pytest.mark.parametrize(
    "message", [{"api_key": "another-key"}, "test-api-key", b"test-api-key"]
)
async def test_the_fake_server_notices_a_key_in_a_message(mock_soniox_ws, message):
    """As every version up to 0.3.1-mirror657.2 sent it."""
    ws = mock_soniox_ws([HEARD])
    headers = {"Authorization": "Bearer test-api-key"}
    async with (
        aiohttp.ClientSession() as session,
        session.ws_connect(stt_url(), headers=headers) as connection,
    ):
        send = connection.send_bytes if message == b"test-api-key" else None
        await (send or connection.send_json)(message)

    assert mock_soniox_ws.mistakes() == [f"the API key is in a message to {stt_url()}"]
    ws.sent.clear()


# -- a refused connection ------------------------------------------------------


async def test_a_refused_key_ends_a_turn_and_is_in_the_log(
    hass, mock_catalog, soniox, caplog
):
    """The voice turn fails at once, with Soniox's reason."""
    await load_entry(hass, mock_catalog)
    realtime, _, _ = speech_entities(hass)
    soniox.api_key = "another-key"

    async with asyncio.timeout(5):
        result = await realtime.async_process_audio_stream(metadata(), audio())

    assert result.result is SpeechResultState.ERROR
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.soniox")
        and record.levelno >= logging.WARNING
    ] == ["Soniox STT error 401: Incorrect API key provided."]


async def test_a_refused_key_ends_a_reply_with_the_reason(hass, mock_catalog, soniox):
    """Home Assistant gets Soniox's reason, and not only a lost connection."""
    await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)
    soniox.api_key = "another-key"

    with pytest.raises(HomeAssistantError) as error:
        async with asyncio.timeout(5):
            await _say(tts)

    assert str(error.value) == (
        "Soniox TTS streaming error 401: Incorrect API key provided."
    )


async def test_a_refused_warm_connection_leaves_the_reason_to_the_reply(
    hass, mock_catalog, soniox, caplog
):
    """Nobody waits for it, so it only goes; the reply opens its own."""
    caplog.set_level(logging.DEBUG, "custom_components.soniox")
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)
    soniox.api_key = "another-key"

    entry.runtime_data.tts_pool.async_warm()
    await until(lambda: "Soniox TTS warm connection dropped" in caplog.text)
    assert "Soniox TTS connection error 401: Incorrect API key" in caplog.text

    with pytest.raises(HomeAssistantError, match="error 401: Incorrect API key"):
        await _say(tts)
    assert len(soniox.received) == 2


@pytest.mark.parametrize("stream", [{}, {"stream_id": ""}], ids=["no id", "empty id"])
async def test_an_error_of_the_connection_ends_every_reply_on_it(
    hass, mock_catalog, mock_soniox_ws, stream
):
    """Such an error names no stream, and each reply reports its reason."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)
    both = asyncio.Event()
    error = {
        **stream,
        "error_code": 429,
        "error_type": "max_concurrent_connections_reached",
        "error_message": LIMIT,
    }
    # The fake server stays open after the error, so that only the client can
    # close the connection.
    warm = mock_soniox_ws([both, error, asyncio.Event()], url=tts_url())
    entry.runtime_data.tts_pool.async_warm()
    await until(lambda: warm.sent)

    replies = [asyncio.create_task(_say(tts)) for _ in range(2)]
    await until(lambda: sum("model" in message for message in warm.sent) == 3)
    both.set()
    errors = await asyncio.gather(*replies, return_exceptions=True)

    assert [(type(error), str(error)) for error in errors] == [
        (HomeAssistantError, f"Soniox TTS streaming error 429: {LIMIT}")
    ] * 2
    await until(lambda: warm.closed)
