"""Soniox, not Home Assistant's VAD, decides when the user has finished.

Home Assistant 2026.5+ runs no voice activity detection for an STT engine whose
``audio_processing`` reports ``requires_external_vad=False``. The realtime
entity reports that unless the user turns the option off. Its session then ends
the audio itself at the maximum command length, and ignores an endpoint that
follows a leftover of the wake word (kororos/ha-soniox issue #1). Switched
off, the session behaves as in 0.3.1.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import logging
import re
from unittest.mock import patch

import pytest
from homeassistant.components import assist_pipeline, stt
from homeassistant.components.assist_pipeline.pipeline import (
    async_get_pipelines,
    async_update_pipeline,
)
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
from homeassistant.core import Context
from homeassistant.helpers.entity_platform import DATA_ENTITY_PLATFORM
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.soniox import stt as stt_module
from custom_components.soniox.const import (
    CONF_API_KEY,
    CONF_MAX_ENDPOINT_DELAY_MS,
    CONF_REGION,
    CONF_STT_MAX_COMMAND_SECONDS,
    CONF_STT_MODEL,
    CONF_STT_SONIOX_ENDS_TURN,
    CONF_STT_WAKE_WORD_GUARD,
    DOMAIN,
    REGION_US,
)

# Home Assistant reads audio_processing from 2026.5 on; the release that
# requirements_test.txt pins (2025.12) has no SpeechAudioProcessing at all.
requires_audio_processing = pytest.mark.skipif(
    not hasattr(stt, "SpeechAudioProcessing"),
    reason="Home Assistant before 2026.5 runs its VAD for every STT engine",
)

# Assist streams 16 kHz mono 16-bit PCM.
BYTES_PER_SECOND = 16000 * 2
ONE_SECOND = bytes(BYTES_PER_SECOND)
TENTH_SECOND = bytes(BYTES_PER_SECOND // 10)

_END = {"text": "<end>", "is_final": True}
# A 1 s endpoint delay makes the guard wait 1 s for more speech.
_GUARD_OPTIONS = {CONF_MAX_ENDPOINT_DELAY_MS: 1000}


def _word(text: str, end_ms: int | None, *, final: bool = True) -> dict:
    """Return a Soniox token, with its audio end time when one is given."""
    token: dict = {"text": text, "is_final": final}
    if end_ms is not None:
        token["end_ms"] = end_ms
    return token


async def _setup_entry(hass, mock_catalog, options=None):
    """Set up one config entry; return its realtime and async STT entities."""
    mock_catalog()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_API_KEY: "test-api-key", CONF_REGION: REGION_US},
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


def _metadata(language: str = "en") -> SpeechMetadata:
    return SpeechMetadata(
        language=language,
        format=AudioFormats.WAV,
        codec=AudioCodecs.PCM,
        bit_rate=AudioBitRates.BITRATE_16,
        sample_rate=AudioSampleRates.SAMPLERATE_16000,
        channel=AudioChannels.CHANNEL_MONO,
    )


async def _audio(chunk: bytes, count: int):
    """Yield chunks, letting Soniox's side run between them like a satellite."""
    for _ in range(count):
        yield chunk
        await asyncio.sleep(0)


async def _one_chunk_then_hold(chunk: bytes):
    """Send one chunk, then stay open like a satellite that keeps listening."""
    yield chunk
    await asyncio.Event().wait()


def _audio_ms(ws) -> float:
    """Return how much audio the session has sent to Soniox, in ms."""
    sent = sum(len(item) for item in ws.sent if isinstance(item, bytes))
    return sent * 1000 / BYTES_PER_SECOND


def _audio_ended(ws) -> bool:
    """Return True once the session has sent Soniox its end-of-audio message."""
    return "" in ws.sent


def _after_audio(ms: float, frame: dict):
    """Script a Soniox frame for when `ms` of audio arrived or the audio ended."""

    async def _frame(ws):
        while _audio_ms(ws) < ms and not _audio_ended(ws):
            await asyncio.sleep(0)
        return frame

    return _frame


def _after_audio_end(frame: dict):
    """Script a Soniox frame for when the session has ended the audio."""
    return _after_audio(float("inf"), frame)


def _reason(caplog) -> str:
    """Return the reason given in the session's one end-of-speech debug line."""
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.soniox.stt"
        and "ms after the end of speech" in record.getMessage()
    ]
    assert len(lines) == 1
    match = re.fullmatch(
        r"Soniox STT transcript \d+ ms after the end of speech \((.+)\)",
        lines[0],
    )
    assert match is not None
    return match.group(1)


@requires_audio_processing
async def test_realtime_tells_home_assistant_that_soniox_ends_the_turn(
    hass, mock_catalog
):
    """By default only the VAD flag changes; the audio preferences stay HA's."""
    realtime, _ = await _setup_entry(hass, mock_catalog)

    home_assistant_default = SpeechToTextEntity.audio_processing.fget(realtime)
    assert home_assistant_default.requires_external_vad is True
    assert realtime.audio_processing == dataclasses.replace(
        home_assistant_default, requires_external_vad=False
    )


@requires_audio_processing
async def test_switch_off_keeps_home_assistant_vad(hass, mock_catalog):
    """Switched off, the realtime entity reports Home Assistant's default."""
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_SONIOX_ENDS_TURN: False}
    )

    assert realtime.audio_processing == (
        SpeechToTextEntity.audio_processing.fget(realtime)
    )


@requires_audio_processing
async def test_async_stt_keeps_home_assistant_vad(hass, mock_catalog):
    """The async API reads the stream until HA closes it, so HA's VAD stays."""
    realtime, async_ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_MODEL: "stt-async-v6"}
    )

    assert async_.audio_processing.requires_external_vad is True
    # A realtime entity set to an async model takes the async path too.
    assert realtime.audio_processing.requires_external_vad is True


@pytest.mark.parametrize(
    ("options", "cap_ms"),
    [({}, 15_000), ({CONF_STT_MAX_COMMAND_SECONDS: 5}, 5_000)],
    ids=["default", "option"],
)
async def test_max_command_length_ends_the_turn_with_what_was_heard(
    hass, mock_catalog, mock_soniox_ws, caplog, options, cap_ms
):
    """Without an endpoint, the session ends the audio at the cap.

    Soniox then finalizes the words it still held as non-final.
    """
    realtime, _ = await _setup_entry(hass, mock_catalog, options)
    ws = mock_soniox_ws(
        [
            {"tokens": [_word("Play", 400), _word(" some", None, final=False)]},
            _after_audio_end(
                {
                    "tokens": [_word(" some", 700), _word(" music", 1100)],
                    "finished": True,
                }
            ),
        ]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox.stt")
    stream = _audio(ONE_SECOND, 60)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Play some music"
    assert _audio_ms(ws) == cap_ms
    assert ws.sent[-1] == ""
    assert _reason(caplog) == "max command length reached"


async def test_no_cap_while_home_assistant_ends_the_turn(
    hass, mock_catalog, mock_soniox_ws, caplog
):
    """Switched off, audio flows until HA closes the stream, as in 0.3.1."""
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_SONIOX_ENDS_TURN: False}
    )
    ws = mock_soniox_ws(
        [
            _after_audio_end(
                {"tokens": [_word("Play some music", 1100)], "finished": True}
            )
        ]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox.stt")

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(
            _metadata(), _audio(ONE_SECOND, 20)
        ),
        timeout=5,
    )

    assert result.text == "Play some music"
    assert _audio_ms(ws) == 20_000
    assert _reason(caplog) == "audio stream ended"


async def test_cap_keeps_the_words_heard_when_soniox_stalls(
    hass, mock_catalog, mock_soniox_ws, monkeypatch, caplog
):
    """A cut-off turn returns Soniox's final words even if it never finishes."""
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_MAX_COMMAND_SECONDS: 5}
    )
    monkeypatch.setattr(stt_module, "_REALTIME_FINALIZE_TIMEOUT", 0.05)
    # The Event holds the socket open without the `finished` reply.
    mock_soniox_ws([{"tokens": [_word("Play some", 700)]}, asyncio.Event()])
    caplog.set_level(logging.WARNING, logger="custom_components.soniox.stt")
    stream = _audio(ONE_SECOND, 60)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Play some"
    warnings = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name == "custom_components.soniox.stt"
    ]
    assert len(warnings) == 1
    assert "max command length reached" in warnings[0].getMessage()


async def test_guard_keeps_listening_after_a_wake_word_leftover(
    hass, mock_catalog, mock_soniox_ws
):
    """An endpoint after one short early word does not end the turn.

    The command that follows does, and the grace period moves on while the
    user speaks.
    """
    realtime, _ = await _setup_entry(hass, mock_catalog, _GUARD_OPTIONS)
    ws = mock_soniox_ws(
        [
            _after_audio(1200, {"tokens": [_word("Ja", 300), _word(".", 360), _END]}),
            _after_audio(1800, {"tokens": [_word(" Turn", None, final=False)]}),
            _after_audio(
                2600, {"tokens": [_word(" Turn on the", None, final=False)]}
            ),
            _after_audio(
                3400,
                {"tokens": [_word(" Turn on", 2600), _word(" the light", 3000), _END]},
            ),
            asyncio.Event(),
        ]
    )
    stream = _audio(TENTH_SECOND, 100)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Ja. Turn on the light"
    # The endpoint after the command ended the turn, not the grace period.
    assert not _audio_ended(ws)
    assert _audio_ms(ws) >= 3400


async def test_guard_ends_the_turn_with_the_word_when_nothing_follows(
    hass, mock_catalog, mock_soniox_ws, caplog
):
    """A one-word reply ("Ja") ends the turn one grace period after its endpoint."""
    realtime, _ = await _setup_entry(hass, mock_catalog, _GUARD_OPTIONS)
    ws = mock_soniox_ws(
        [
            _after_audio(1200, {"tokens": [_word("Ja", 300), _word(".", 360), _END]}),
            _after_audio_end({"finished": True}),
        ]
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox.stt")
    stream = _audio(TENTH_SECOND, 100)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Ja."
    # One 1 s grace period after the endpoint, long before the 15 s cap.
    assert 2200 <= _audio_ms(ws) <= 2300
    assert _audio_ended(ws)
    assert _reason(caplog) == "no more speech after a wake-word leftover"


async def test_guard_grace_does_not_restart_on_a_repeated_endpoint(
    hass, mock_catalog, mock_soniox_ws
):
    """A second <end> without new speech leaves the grace where it was."""
    realtime, _ = await _setup_entry(hass, mock_catalog, _GUARD_OPTIONS)
    ws = mock_soniox_ws(
        [
            _after_audio(1200, {"tokens": [_word("Ja", 300), _word(".", 360), _END]}),
            _after_audio(1700, {"tokens": [_END]}),
            _after_audio_end({"finished": True}),
        ]
    )
    stream = _audio(TENTH_SECOND, 100)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.text == "Ja."
    # Still one grace period after the first endpoint, not after the second.
    assert 2200 <= _audio_ms(ws) <= 2300


@pytest.mark.parametrize(
    "options",
    [
        {CONF_STT_WAKE_WORD_GUARD: False},
        {CONF_STT_SONIOX_ENDS_TURN: False, CONF_STT_WAKE_WORD_GUARD: True},
    ],
    ids=["guard-off", "home-assistant-ends-turn"],
)
async def test_without_the_guard_the_first_endpoint_ends_the_turn(
    hass, mock_catalog, mock_soniox_ws, options
):
    """The guard needs both options on; otherwise <end> ends the turn as in 0.3.1."""
    realtime, _ = await _setup_entry(hass, mock_catalog, options)
    mock_soniox_ws(
        [{"tokens": [_word("Ja", 300), _word(".", 360), _END]}, asyncio.Event()]
    )

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(
            _metadata(), _one_chunk_then_hold(TENTH_SECOND)
        ),
        timeout=1,
    )

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Ja."


@pytest.mark.parametrize(
    "tokens",
    [
        [_word("Ja", 1700), _word(".", 1760)],
        [_word("Jarvis", 400), _word(".", 460)],
        [_word("Ja", 200), _word(",", 230), _word(" nee", 500)],
        [_word("Ja", None), _word(".", None)],
    ],
    ids=["after-the-window", "long-word", "two-words", "no-timestamp"],
)
async def test_guard_lets_other_endpoints_end_the_turn(
    hass, mock_catalog, mock_soniox_ws, tokens
):
    """Only one short word ending in the first 1.5 s keeps the turn open."""
    realtime, _ = await _setup_entry(hass, mock_catalog)
    mock_soniox_ws([{"tokens": [*tokens, _END]}, asyncio.Event()])

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(
            _metadata(), _one_chunk_then_hold(TENTH_SECOND)
        ),
        timeout=1,
    )

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "".join(token["text"] for token in tokens)


async def test_guard_keeps_listening_after_an_endpoint_without_words(
    hass, mock_catalog, mock_soniox_ws
):
    """An endpoint before any word has nothing to return, so the turn goes on."""
    realtime, _ = await _setup_entry(hass, mock_catalog)
    ws = mock_soniox_ws(
        [
            {"tokens": [_END]},
            _after_audio(
                2000, {"tokens": [_word("Turn on the light", 1800), _END]}
            ),
            asyncio.Event(),
        ]
    )
    stream = _audio(TENTH_SECOND, 100)

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(_metadata(), stream), timeout=5
    )
    await stream.aclose()

    assert result.result == SpeechResultState.SUCCESS
    assert result.text == "Turn on the light"
    assert _audio_ms(ws) >= 2000


async def test_endpoint_without_words_ends_the_turn_without_the_guard(
    hass, mock_catalog, mock_soniox_ws
):
    """With the guard off, such an endpoint ends the turn empty, as in 0.3.1."""
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_WAKE_WORD_GUARD: False}
    )
    mock_soniox_ws([{"tokens": [_END]}, asyncio.Event()])

    result = await asyncio.wait_for(
        realtime.async_process_audio_stream(
            _metadata(), _one_chunk_then_hold(TENTH_SECOND)
        ),
        timeout=1,
    )

    assert result.result == SpeechResultState.ERROR


@pytest.mark.parametrize(
    ("text", "speech_end_ms", "expected"),
    [
        ("Ja.", 300, True),
        ("Да.", 300, True),
        ("vis", 1500, True),
        ("Ja.", 1501, False),
        ("Ja.", None, False),
        ("Jarvis.", 300, False),
        ("Ja, nee.", 300, False),
        ("...", 300, False),
    ],
)
def test_wake_word_leftover_is_one_short_early_word(text, speech_end_ms, expected):
    assert stt_module._is_wake_word_leftover(text, speech_end_ms) is expected


async def _soniox_pipeline(hass, stt_entity_id: str) -> None:
    """Point every Assist pipeline at the Soniox realtime STT, without TTS."""
    assert await async_setup_component(hass, "homeassistant", {}) is True
    assert await async_setup_component(hass, "assist_pipeline", {}) is True
    await hass.async_block_till_done()
    for pipeline in async_get_pipelines(hass):
        await async_update_pipeline(
            hass,
            pipeline,
            stt_engine=stt_entity_id,
            stt_language="en",
            tts_engine=None,
        )


@requires_audio_processing
@pytest.mark.parametrize(
    "soniox_ends_turn", [True, False], ids=["soniox", "home-assistant"]
)
async def test_assist_pipeline_vad_ends_the_command_only_when_switched_off(
    hass, mock_catalog, mock_soniox_ws, soniox_ends_turn
):
    """Through Home Assistant's own Assist pipeline, with its VAD enabled.

    The user speaks for 1 s and pauses; Home Assistant's VAD would end the
    command 0.7 s into the pause. Soniox hears the user go on and sends its
    endpoint once 3 s of audio arrived.
    """
    realtime, _ = await _setup_entry(
        hass, mock_catalog, {CONF_STT_SONIOX_ENDS_TURN: soniox_ends_turn}
    )
    await _soniox_pipeline(hass, realtime.entity_id)
    ws = mock_soniox_ws(
        [
            _after_audio(
                3000,
                {"tokens": [_word("Turn on", 600), _word(" the light", 2700), _END]},
            ),
            asyncio.Event(),
        ]
    )
    events: list[assist_pipeline.PipelineEvent] = []
    stream = _audio(TENTH_SECOND, 100)

    with patch(
        "homeassistant.components.assist_pipeline.audio_enhancer.MicroVad"
    ) as micro_vad:
        # Speech probability per 10 ms chunk: 1 s of speech, then silence.
        micro_vad.return_value.Process10ms.side_effect = itertools.chain(
            itertools.repeat(1.0, 100), itertools.repeat(0.0)
        )
        await asyncio.wait_for(
            assist_pipeline.async_pipeline_from_audio_stream(
                hass,
                context=Context(),
                event_callback=events.append,
                stt_metadata=_metadata(language=""),
                stt_stream=stream,
                audio_settings=assist_pipeline.AudioSettings(is_vad_enabled=True),
                end_stage=assist_pipeline.PipelineStage.STT,
            ),
            timeout=5,
        )
    await stream.aclose()

    stt_end = [
        event
        for event in events
        if event.type == assist_pipeline.PipelineEventType.STT_END
    ]
    assert len(stt_end) == 1
    assert stt_end[0].data["stt_output"]["text"] == "Turn on the light"
    if soniox_ends_turn:
        # No VAD ran: the stream stayed open until Soniox's endpoint.
        assert _audio_ms(ws) >= 3000
        assert not _audio_ended(ws)
    else:
        # Home Assistant's VAD closed the stream during the pause.
        assert _audio_ms(ws) < 3000
        assert _audio_ended(ws)
