"""Shared fixtures for the Soniox integration tests."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import aiohttp
import pytest

from custom_components.soniox.const import REGION_US, endpoints_for_region

pytest_plugins = "pytest_homeassistant_custom_component"

FIXTURES = Path(__file__).parent / "fixtures"

# The key that the fake websocket server accepts (``mock_soniox_ws.api_key``).
API_KEY = "test-api-key"

_CATALOG_PAYLOADS = (
    ("tts_models_url", "models_payload.json"),
    ("voices_url", "voices_payload.json"),
    ("stt_models_url", "stt_models_payload.json"),
)


@pytest.fixture
def mock_catalog(aioclient_mock):
    """Return a function that registers the three setup GET payloads.

    Setup fetches the TTS models, the voices and the STT languages, so every
    test that loads an entry needs all three mocked. Tests call the function
    when they want the healthy catalog, which also lets a test start with
    failing endpoints and register the healthy ones after ``clear_requests()``.
    ``models`` names another fixture, or is the payload itself, for the TTS
    models.
    """
    endpoints = endpoints_for_region(REGION_US)

    def register(models="models_payload.json"):
        for attr, fixture in _CATALOG_PAYLOADS:
            payload = models if attr == "tts_models_url" else fixture
            aioclient_mock.get(
                getattr(endpoints, attr),
                text=(
                    (FIXTURES / payload).read_text(encoding="utf-8")
                    if isinstance(payload, str)
                    else json.dumps(payload)
                ),
                headers={"Content-Type": "application/json"},
            )
        return endpoints

    return register


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading custom integrations in all tests."""
    yield


class _FakeSonioxWebsocket:
    """Fake aiohttp websocket used by the Soniox integration.

    Records JSON-decoded outgoing messages on ``.sent`` (the integration uses
    ``send_json``) and yields scripted incoming messages. A ``dict`` in the
    script becomes a fake TEXT ``WSMessage`` carrying its JSON; a callable is
    evaluated lazily against this fake (so a frame can be built from an
    outgoing message); any other item is yielded unchanged so tests can push
    CLOSED/ERROR-style fakes. ``.refusal`` is the error frame of a connection
    that Soniox refuses: it comes instead of the script.
    """

    def __init__(self, incoming, connect_gate=None):
        self.incoming = list(incoming)
        self.sent = []
        self.url = None
        self.kwargs = None
        # Issue #8 pool tests: hold the WS "open" (await this before the fake
        # dial completes) so a warm-up can be scripted to stay in flight.
        self.connect_gate = connect_gate
        # Set when the pool explicitly closes the conn (borrowed teardown).
        self.closed = False
        self.refusal = None
        self._it = None

    async def __aenter__(self):
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        return self

    async def __aexit__(self, *exc):
        return False

    async def close(self):
        """Track an explicit client-side close (pool-managed connections)."""
        self.closed = True

    async def send_json(self, data, **_: object) -> None:
        self.sent.append(data)

    async def send_bytes(self, data, **_: object) -> None:
        self.sent.append(data)

    async def send_str(self, data, **_: object) -> None:
        self.sent.append(data)

    def __aiter__(self):
        self._it = iter(self.incoming)
        return self

    async def __anext__(self):
        if self._it is None:
            self._it = iter(self.incoming)
        if self.refusal is not None:
            # Soniox checks a connection at its first message, or about a
            # second after it opened if that comes first. Then it closes it.
            for _ in range(100):
                if self.sent:
                    break
                await asyncio.sleep(0.01)
            self._it = iter([self.refusal])
            self.refusal = None
        while True:
            try:
                item = next(self._it)
            except StopIteration:
                raise StopAsyncIteration
            # A scripted asyncio.Event holds the receive loop open until the
            # test releases it — lets pool tests keep a warm conn "alive"
            # without inventing server frames.
            if isinstance(item, asyncio.Event):
                await item.wait()
                continue
            # A callable (sync or async) is evaluated lazily against this fake,
            # so a test can build a frame from an earlier outgoing message —
            # e.g. tag audio with the stream_id of the config just sent.
            if callable(item):
                item = item(self)
                if inspect.isawaitable(item):
                    item = await item
                if item is None:
                    continue
            if isinstance(item, dict):
                return aiohttp.WSMessage(
                    aiohttp.WSMsgType.TEXT, json.dumps(item), None
                )
            return item


class _FakeWSConnect:
    """Async context manager and awaitable bridging either ``ws_connect`` call site.

    ``async with session.ws_connect(...) as ws`` enters the connection;
    ``ws = await session.ws_connect(...)`` awaits to the same fake object.
    """

    def __init__(self, ws: _FakeSonioxWebsocket):
        self._ws = ws

    def __await__(self):
        async def _go() -> _FakeSonioxWebsocket:
            if self._ws.connect_gate is not None:
                await self._ws.connect_gate.wait()
            return self._ws

        return _go().__await__()

    async def __aenter__(self) -> _FakeSonioxWebsocket:
        if self._ws.connect_gate is not None:
            await self._ws.connect_gate.wait()
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _refusal(authorization: str | None, api_key: str) -> dict | None:
    """The error frame for a connection with this header, or None if it is right.

    The texts are those of Soniox's reference, for the rules that hold from
    15 January 2027 (https://docs.soniox.com/authentication/websocket-authentication).
    """
    if authorization == f"Bearer {api_key}":
        return None
    if authorization is None:
        return {
            "error_code": 401,
            "error_type": "unauthenticated",
            "error_message": (
                "Missing API key. Send it with the connection: the Authorization "
                'header "Bearer <api_key>", or soniox-api-key and the key in the '
                "WebSocket protocols list."
            ),
        }
    if not authorization.startswith("Bearer "):
        return {
            "error_code": 400,
            "error_type": "invalid_request",
            "error_message": 'Authorization header must be "Bearer <api_key>".',
        }
    return {
        "error_code": 401,
        "error_type": "unauthenticated",
        "error_message": "Incorrect API key provided.",
    }


def _holds_a_key(message, api_key: str) -> bool:
    """Whether a sent message names an API key."""
    text = (
        message.decode("utf-8", "replace")
        if isinstance(message, bytes)
        else json.dumps(message)
    )
    return "api_key" in text or api_key in text


@pytest.fixture
def mock_soniox_ws(monkeypatch) -> object:
    """Monkeypatch ``aiohttp.ClientSession.ws_connect`` with a fake Soniox websocket.

    Use ``factory(incoming_script)`` to register a script (dicts become TEXT WS
    messages, other items pass through unchanged). The next ``ws_connect`` call
    uses the most recently registered script (or an empty one) and records
    ``url``/``kwargs`` on the connection. Inspect per-test results through
    ``factory.connections``.

    The fake looks at the API key as Soniox does from 15 January 2027: a
    connection whose ``Authorization`` header does not carry
    ``factory.api_key`` is refused. A test also fails when a connection came
    without the header, or when a message holds the key: ``factory.mistakes()``
    lists those.

    A connection to anything else than Soniox is a real one, such as that of a
    browser to Home Assistant (``hass_ws_client``).
    """

    real_ws_connect = aiohttp.ClientSession.ws_connect
    registered: list[_FakeSonioxWebsocket] = []
    connected: list[_FakeSonioxWebsocket] = []
    by_url: dict[str, _FakeSonioxWebsocket] = {}

    class _ScriptFactory:
        api_key = API_KEY

        def __init__(self) -> None:
            self.without_header: list[str] = []

        @property
        def connections(self) -> list[_FakeSonioxWebsocket]:
            return registered

        def __call__(
            self, incoming=None, url=None, connect_gate=None
        ) -> _FakeSonioxWebsocket:
            # Issue #8: URL-keyed scripts let a test script the STT and the
            # TTS (warm) websockets separately on one config entry. A plain
            # registration keeps the legacy single-script behaviour.
            ws = _FakeSonioxWebsocket(incoming or [], connect_gate=connect_gate)
            registered.append(ws)
            if url is not None:
                by_url[url] = ws
            return ws

        def mistakes(self) -> list[str]:
            """What was wrong in how the connections so far sent the key."""
            return [
                *self.without_header,
                *(
                    f"the API key is in a message to {ws.url}"
                    for ws in connected
                    if any(_holds_a_key(message, self.api_key) for message in ws.sent)
                ),
            ]

    factory = _ScriptFactory()

    def fake_ws_connect(self, url, **kwargs):
        if "soniox.com" not in str(url):
            return real_ws_connect(self, url, **kwargs)
        ws = by_url.get(url)
        if ws is None:
            ws = registered[-1] if registered else _FakeSonioxWebsocket([])
        ws.url = url
        ws.kwargs = kwargs
        authorization = (kwargs.get("headers") or {}).get("Authorization")
        if authorization is None:
            factory.without_header.append(f"no Authorization header on {url}")
        ws.refusal = _refusal(authorization, factory.api_key)
        if ws not in connected:
            connected.append(ws)
        return _FakeWSConnect(ws)

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", fake_ws_connect)
    yield factory
    assert factory.mistakes() == []
