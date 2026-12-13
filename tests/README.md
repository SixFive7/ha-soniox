# Tests

Offline test harness for the Soniox integration (GitHub issue #2).

## Install

System Python often lacks C headers, so use a uv-managed CPython (ships full
headers; `lru-dict` (an HA 2025.12 dependency) needs them to build). Keep the
venv **out of the repo**:

```sh
uv venv --python-preference only-managed --python 3.13 ../ha-soniox-tests/.venv
uv pip install --python ../ha-soniox-tests/.venv/bin/python -r requirements_test.txt
```

## Run

```sh
../ha-soniox-tests/.venv/bin/python -m pytest -q
```

From the repo root (`pytest.ini` sets `testpaths = tests`, `asyncio_mode = auto`,
`pythonpath = .`).

## Home Assistant 2026.11 and newer

`pytest-homeassistant-custom-component` stopped at Home Assistant 2026.10.4.
Home Assistant now publishes
[`pytest-homeassistant`](https://pypi.org/project/pytest-homeassistant/), one
release for each of its own versions. To run the suite on one of those, install
that package in a venv of its own (Python 3.14), with what the manifests of that
Home Assistant require for `assist_pipeline`, `conversation`, `ffmpeg` and
`tts`, and with the `aiohasupervisor` of the package's `bluetooth` extra. Then
run a copy of the tree in which the tests use the new name:

```sh
grep -rl pytest_homeassistant_custom_component tests |
  xargs sed -i 's/pytest_homeassistant_custom_component/pytest_homeassistant/g'
mkdir -p tests/testing_config
python -m pytest -q -p no:respx
```

## Layers

- **HTTP**: phacc's `aioclient_mock` fixture. With it active, any request to an
  unmocked URL raises, so unmocked network access fails loudly.
- **WebSocket**: `mock_soniox_ws` fixture (tests/conftest.py). Call
  `mock_soniox_ws([msg1, msg2])` to script the incoming side (`dict` →
  `WSMsgType.TEXT` with JSON `data`; other objects, e.g. `CLOSED`, pass
  through). The fake records URL/kwargs and every JSON-decoded outgoing
  message; assert on `.sent` / `mock_soniox_ws.connections`. It looks at the API
  key as Soniox does from 15 January 2027: without the right `Authorization`
  header it refuses the connection, and a test that sends the key in a message
  fails. `test_sign_in.py` checks the same with the real client against a real
  server on this computer.
- **Payloads**: `tests/fixtures/models_payload.json` (GET /v1/tts-models) and
  `voices_payload.json` (GET /v1/voices). Field shapes follow the Soniox API
  reference and soniox-python SDK types: models carry per-model
  `supports_speed_adjustment` / `speed_min` / `speed_max` and a nested `voices`
  array; project voices carry per-model `status` (`ready` / …) for filtering.
  `models_reference_payload.json` holds the 28 voices of the example in
  Soniox's API reference, for a model with speed and silence reduction and for
  one without.
- **Voice devices and questions**: `test_live_words_origin.py` starts pipeline
  runs with Home Assistant's own satellite entity and its websocket, and in
  `test_stt_turn_end.py` a conversation agent asks a question. They fail when a
  release of Home Assistant changes the inner parts that `origin.py` reads; the
  integration then publishes no live words for chosen devices, and waits for more
  after a one-word answer. So run them for a new release.
- **Recorded requests**: `tests/fixtures/requests_mirror657_2.json` is what
  0.3.1-mirror657.2 sent to Soniox, recorded by running its code. With the same
  options the integration has to send the same, without the API key that the
  first message of a connection held.
