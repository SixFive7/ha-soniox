"""Options-flow tests for the Soniox integration (mocked HTTP; offline).

Verifies that the options flow surfaces the live voice catalog (instead of the
removed hardcoded TTS_VOICES), stays savable when the catalog fetch fails, and
round-trips saved options.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.data_entry_flow import InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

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
    DOMAIN,
    REGION_US,
    endpoints_for_region,
)

from .helpers import load_entry

FIXTURES = Path(__file__).parent / "fixtures"

CUSTOM_VOICE_ID = "497f6eca-6276-4993-bfeb-53cbbbba6f08"
EM_DASH = "\u2014"


def _load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _mock_catalog(aioclient_mock):
    """Mock the GET /v1/tts-models and GET /v1/voices endpoints."""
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
    return endpoints


def _mock_stt_models(aioclient_mock):
    """Mock GET /v1/models so a loaded entry has per-model STT languages."""
    endpoints = endpoints_for_region(REGION_US)
    aioclient_mock.get(
        endpoints.stt_models_url,
        text=_load_fixture("stt_models_payload.json"),
        headers={"Content-Type": "application/json"},
    )
    return endpoints


def _voice_options(result: dict):
    """Return the {value: label} mapping of the TTS voice selector."""
    _, selector = next(
        (marker, sel)
        for marker, sel in result["data_schema"].schema.items()
        if marker.schema == CONF_TTS_VOICE
    )
    return {option["value"]: option["label"] for option in selector.config["options"]}


def _entry(hass, *, options: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_API_KEY: "test-api-key", CONF_REGION: REGION_US},
        options=dict(options or {}),
    )
    entry.add_to_hass(hass)
    return entry


async def _loaded_entry(hass, aioclient_mock, *, options: dict | None = None):
    """Set up an entry so runtime_data carries the API STT languages."""
    _mock_catalog(aioclient_mock)
    _mock_stt_models(aioclient_mock)
    entry = _entry(hass, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()
    return entry


def _selector(result: dict, key: str):
    """Return (field, selector) of an options-schema entry."""
    return next(
        (marker, sel)
        for marker, sel in result["data_schema"].schema.items()
        if marker.schema == key
    )


def _select_options(selector) -> dict[str, str]:
    """Return the {value: label} mapping of a select selector."""
    return {
        option["value"]: option["label"] for option in selector.config["options"]
    }


def _speed_selector(result: dict):
    """Return (field, selector) of the CONF_TTS_SPEED schema entry."""
    return next(
        (marker, sel)
        for marker, sel in result["data_schema"].schema.items()
        if marker.schema == CONF_TTS_SPEED
    )


def _number_selector(result: dict, key: str):
    """Return (field, selector) of a numeric options-schema entry."""
    return next(
        (marker, sel)
        for marker, sel in result["data_schema"].schema.items()
        if marker.schema == key
    )


def _boolean_selector(result: dict, key: str):
    """Return (field, selector) of a boolean options-schema entry."""
    return next(
        (marker, sel)
        for marker, sel in result["data_schema"].schema.items()
        if marker.schema == key
    )


async def test_options_init_builds_voice_dropdown_from_catalog(hass, aioclient_mock):
    """Form open surfaces the live catalog voices for the selected model."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_TTS_MODEL: "tts-rt-v2"})

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    assert result["errors"] == {}

    by_value = _voice_options(result)

    # tts-rt-v2's built-ins (with prebuilt labels) plus the ready custom voice.
    assert set(by_value) == {
        "Maya",
        "Daniel",
        "Nina",
        "Owen",
        CUSTOM_VOICE_ID,
    }
    assert by_value["Maya"] == f"Maya {EM_DASH} female"
    assert by_value["Owen"] == f"Owen {EM_DASH} male"
    assert by_value[CUSTOM_VOICE_ID] == f"My Cloned Voice {EM_DASH} custom"
    # A hardcoded-era voice that the tts-rt-v2 catalog does not include is gone.
    assert "Emma" not in by_value


async def test_options_fetch_failure_shows_cannot_connect(hass, aioclient_mock):
    """Catalog fetch failure re-shows the form with a cannot_connect error."""
    aioclient_mock.get(
        endpoints_for_region(REGION_US).tts_models_url,
        status=500,
        text="boom",
        headers={"Content-Type": "application/json"},
    )
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_fetch_failure_fresh_entry_still_savable(hass, aioclient_mock):
    """A fresh entry (empty options) with a failing fetch can still be saved."""
    aioclient_mock.get(
        endpoints_for_region(REGION_US).tts_models_url,
        status=500,
        text="boom",
        headers={"Content-Type": "application/json"},
    )
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_TTS_VOICE] == "Maya"
    assert "preserved" not in result["data"]
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_TTS_VOICE] == "Maya"


async def test_options_fetch_failure_preserves_saved_voice(hass, aioclient_mock):
    """A previously saved voice survives a failed catalog fetch on re-submit."""
    aioclient_mock.get(
        endpoints_for_region(REGION_US).tts_models_url,
        status=500,
        text="boom",
        headers={"Content-Type": "application/json"},
    )
    entry = _entry(hass, options={CONF_TTS_VOICE: "Daniel"})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["errors"] == {"base": "cannot_connect"}

    # The saved voice remains a valid dropdown choice after a failed fetch.
    by_value = _voice_options(result)
    assert "Daniel" in by_value

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Daniel",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )
    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_TTS_VOICE] == "Daniel"


async def test_options_save_roundtrip(hass, aioclient_mock):
    """Submitting the form keeps the previously saved voice/model unchanged."""
    _mock_catalog(aioclient_mock)
    saved = {
        CONF_TTS_MODEL: "tts-rt-v2",
        CONF_TTS_VOICE: "Maya",
        CONF_TTS_LANGUAGE: "en",
        CONF_TTS_SAMPLE_RATE: 24000,
    }
    entry = _entry(hass, options=saved)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_TTS_VOICE] == "Maya"
    assert updated.options[CONF_TTS_MODEL] == "tts-rt-v2"
    assert "preserved" not in updated.options


async def test_options_speed_slider_for_speed_supporting_model(
    hass, aioclient_mock
):
    """A speed-supporting model surfaces a bounded CONF_TTS_SPEED slider."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_TTS_MODEL: "tts-rt-v2"})

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["errors"] == {}

    field, selector = _speed_selector(result)
    assert field.default() == 1.0
    assert selector.selector_type == "number"
    # Bounds/step come from the mocked catalog's tts-rt-v2 entry.
    assert selector.config["min"] == 0.7
    assert selector.config["max"] == 1.3
    assert selector.config["step"] == 0.05
    assert selector.config["mode"] == "slider"


async def test_options_no_speed_for_model_without_speed_adjustment(
    hass, aioclient_mock
):
    """A model lacking speed adjustment gets no CONF_TTS_SPEED field."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_TTS_MODEL: "tts-rt-v1"})

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["errors"] == {}
    assert all(
        marker.schema != CONF_TTS_SPEED
        for marker in result["data_schema"].schema
    )


async def test_options_fetch_failure_preserves_saved_speed(hass, aioclient_mock):
    """A failed catalog fetch re-keeps the saved speed on submit."""
    aioclient_mock.get(
        endpoints_for_region(REGION_US).tts_models_url,
        status=500,
        text="boom",
        headers={"Content-Type": "application/json"},
    )
    entry = _entry(
        hass,
        options={
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_SPEED: 0.9,
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["errors"] == {"base": "cannot_connect"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_TTS_SPEED] == 0.9


async def test_options_endpoint_fields_show_bounds_and_saved_values(
    hass, aioclient_mock
):
    """Both endpoint options render as bounded BOX numbers with saved values."""
    _mock_catalog(aioclient_mock)
    entry = _entry(
        hass,
        options={
            CONF_MAX_ENDPOINT_DELAY_MS: 1000,
            CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: 2,
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["errors"] == {}

    delay_field, delay_selector = _number_selector(
        result, CONF_MAX_ENDPOINT_DELAY_MS
    )
    assert delay_field.default() == 1000
    assert delay_selector.selector_type == "number"
    assert delay_selector.config["min"] == 500
    assert delay_selector.config["max"] == 3000
    assert delay_selector.config["step"] == 100
    assert delay_selector.config["mode"] == "box"

    level_field, level_selector = _number_selector(
        result, CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL
    )
    assert level_field.default() == 2
    assert level_selector.selector_type == "number"
    assert level_selector.config["min"] == 0
    assert level_selector.config["max"] == 3
    assert level_selector.config["step"] == 1
    assert level_selector.config["mode"] == "box"


async def test_options_endpoint_values_persist_as_ints(hass, aioclient_mock):
    """Saving non-default endpoint values stores them as ints."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
            CONF_MAX_ENDPOINT_DELAY_MS: "1000",
            CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL: "2",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_MAX_ENDPOINT_DELAY_MS] == 1000
    assert updated.options[CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL] == 2
    assert isinstance(updated.options[CONF_MAX_ENDPOINT_DELAY_MS], int)
    assert isinstance(updated.options[CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL], int)


async def test_options_turn_end_fields_default_to_soniox_ending_the_turn(
    hass, aioclient_mock
):
    """The turn-end switch and guard default on; the cap is a bounded BOX."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    switch_field, switch_selector = _boolean_selector(
        result, CONF_STT_SONIOX_ENDS_TURN
    )
    assert switch_field.default() is True
    assert switch_selector.selector_type == "boolean"

    cap_field, cap_selector = _number_selector(
        result, CONF_STT_MAX_COMMAND_SECONDS
    )
    assert cap_field.default() == 15
    assert cap_selector.selector_type == "number"
    assert cap_selector.config["min"] == 5
    assert cap_selector.config["max"] == 60
    assert cap_selector.config["step"] == 1
    assert cap_selector.config["mode"] == "box"

    guard_field, guard_selector = _boolean_selector(
        result, CONF_STT_WAKE_WORD_GUARD
    )
    assert guard_field.default() is True
    assert guard_selector.selector_type == "boolean"


async def test_options_turn_end_values_persist(hass, aioclient_mock):
    """Saving the turn-end options stores two booleans and an int cap."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_SONIOX_ENDS_TURN: False,
            CONF_STT_MAX_COMMAND_SECONDS: "20",
            CONF_STT_WAKE_WORD_GUARD: False,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_SONIOX_ENDS_TURN] is False
    assert updated.options[CONF_STT_MAX_COMMAND_SECONDS] == 20
    assert isinstance(updated.options[CONF_STT_MAX_COMMAND_SECONDS], int)
    assert updated.options[CONF_STT_WAKE_WORD_GUARD] is False


async def test_options_home_context_boolean_default_off(hass, aioclient_mock):
    """The home-context opt-in renders as a boolean that defaults to off."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    field, selector = _boolean_selector(result, CONF_STT_HOME_CONTEXT)
    assert field.default() is False
    assert selector.selector_type == "boolean"


async def test_options_home_context_persists_when_enabled(hass, aioclient_mock):
    """Saving the home-context opt-in as True stores True in the options."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_HOME_CONTEXT: True,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_HOME_CONTEXT] is True


async def test_options_home_context_field_without_catalog(hass, aioclient_mock):
    """The home-context opt-in is not catalog-dependent and survives a failure."""
    aioclient_mock.get(
        endpoints_for_region(REGION_US).tts_models_url,
        status=500,
        text="boom",
        headers={"Content-Type": "application/json"},
    )
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["errors"] == {"base": "cannot_connect"}
    field, selector = _boolean_selector(result, CONF_STT_HOME_CONTEXT)
    assert field.default() is False
    assert selector.selector_type == "boolean"


async def test_options_extra_languages_union_of_selected_models(
    hass, aioclient_mock
):
    """The multi-select offers exactly the two models' API language union."""
    entry = await _loaded_entry(hass, aioclient_mock)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["errors"] == {}

    field, selector = _selector(result, CONF_STT_EXTRA_LANGUAGES)
    assert field.default() == []
    assert selector.selector_type == "select"
    assert selector.config["multiple"] is True
    assert selector.config["mode"] == "dropdown"

    # stt-rt-v6 first, then stt-async-v6's new languages; "en" is shared.
    assert [option["value"] for option in selector.config["options"]] == [
        "en",
        "de",
        "ja",
        "es",
    ]
    assert _select_options(selector) == {
        "en": "English (en)",
        "de": "German (de)",
        "ja": "Japanese (ja)",
        "es": "Spanish (es)",
    }


async def test_options_extra_languages_render_saved_values(hass, aioclient_mock):
    """A saved hint list and identification flag render as their saved values."""
    entry = await _loaded_entry(
        hass,
        aioclient_mock,
        options={
            CONF_STT_EXTRA_LANGUAGES: ["de", "ja"],
            CONF_STT_LANGUAGE_IDENTIFICATION: True,
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    field, _ = _selector(result, CONF_STT_EXTRA_LANGUAGES)
    assert field.default() == ["de", "ja"]
    ident_field, ident_selector = _selector(
        result, CONF_STT_LANGUAGE_IDENTIFICATION
    )
    assert ident_field.default() is True
    assert ident_selector.selector_type == "boolean"


async def test_options_extra_languages_saved_code_missing_from_api(
    hass, aioclient_mock
):
    """A saved code the live list dropped stays a selectable, savable option."""
    entry = await _loaded_entry(
        hass, aioclient_mock, options={CONF_STT_EXTRA_LANGUAGES: ["xx"]}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    field, selector = _selector(result, CONF_STT_EXTRA_LANGUAGES)
    assert field.default() == ["xx"]
    assert _select_options(selector)["xx"] == "xx"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_EXTRA_LANGUAGES: ["xx"],
            CONF_STT_LANGUAGE_IDENTIFICATION: False,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_EXTRA_LANGUAGES] == ["xx"]
    await hass.async_block_till_done()


async def test_options_extra_languages_save_dedupes_and_keeps_order(
    hass, aioclient_mock
):
    """Saving stores a deduped, order-preserving list and a real bool."""
    entry = await _loaded_entry(hass, aioclient_mock)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_EXTRA_LANGUAGES: ["de", "de", "ja", "de"],
            CONF_STT_LANGUAGE_IDENTIFICATION: True,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_EXTRA_LANGUAGES] == ["de", "ja"]
    assert updated.options[CONF_STT_LANGUAGE_IDENTIFICATION] is True
    await hass.async_block_till_done()


async def test_options_identification_default_off(hass, aioclient_mock):
    """Language identification is an opt-in boolean that defaults to off."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    field, selector = _selector(result, CONF_STT_LANGUAGE_IDENTIFICATION)
    assert field.default() is False
    assert selector.selector_type == "boolean"


async def test_options_identification_persists_when_enabled(
    hass, aioclient_mock
):
    """Saving identification as on stores True in the options."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_EXTRA_LANGUAGES: [],
            CONF_STT_LANGUAGE_IDENTIFICATION: True,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_LANGUAGE_IDENTIFICATION] is True


async def test_options_missing_stt_language_fields_keep_saved_values(
    hass, aioclient_mock
):
    """A form payload without the STT language fields keeps the saved values."""
    _mock_catalog(aioclient_mock)
    entry = _entry(
        hass,
        options={
            CONF_STT_EXTRA_LANGUAGES: ["es", "de"],
            CONF_STT_LANGUAGE_IDENTIFICATION: True,
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_EXTRA_LANGUAGES] == ["es", "de"]
    assert updated.options[CONF_STT_LANGUAGE_IDENTIFICATION] is True


async def test_options_extra_languages_fall_back_without_runtime_data(
    hass, aioclient_mock
):
    """Before setup (no runtime_data) the curated list keeps the form usable."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_STT_EXTRA_LANGUAGES: ["de"]})

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    field, selector = _selector(result, CONF_STT_EXTRA_LANGUAGES)
    assert field.default() == ["de"]
    assert "de" in _select_options(selector)
    assert "unknown-code" not in _select_options(selector)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_STT_MODEL: "stt-rt-v6",
            CONF_STT_ASYNC_MODEL: "stt-async-v6",
            CONF_STT_EXTRA_LANGUAGES: ["de"],
            CONF_STT_LANGUAGE_IDENTIFICATION: False,
            CONF_TTS_MODEL: "tts-rt-v2",
            CONF_TTS_VOICE: "Maya",
            CONF_TTS_LANGUAGE: "en",
            CONF_TTS_AUDIO_FORMAT: "mp3",
            CONF_TTS_SAMPLE_RATE: "24000",
        },
    )

    assert result["type"] == "create_entry"


async def test_options_stt_fields_group_in_order(hass, aioclient_mock):
    """STT fields form one group: model, languages, endpoint, home, live words."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    keys = [marker.schema for marker in result["data_schema"].schema]
    assert keys[:13] == [
        CONF_STT_MODEL,
        CONF_STT_ASYNC_MODEL,
        CONF_STT_EXTRA_LANGUAGES,
        CONF_STT_LANGUAGE_IDENTIFICATION,
        CONF_MAX_ENDPOINT_DELAY_MS,
        CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
        CONF_STT_SONIOX_ENDS_TURN,
        CONF_STT_MAX_COMMAND_SECONDS,
        CONF_STT_WAKE_WORD_GUARD,
        CONF_STT_HOME_CONTEXT,
        CONF_STT_MQTT_LIVE_WORDS,
        CONF_STT_MQTT_SATELLITES,
        CONF_STT_MQTT_TOPIC,
    ]
    assert keys[13] == CONF_TTS_MODEL


def test_options_strings_have_stt_language_labels():
    """Both the source strings and the runtime translations label the options."""
    component = Path(__file__).parent.parent / "custom_components" / "soniox"
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text(encoding="utf-8"))
        step = strings["options"]["step"]["init"]
        assert step["data"][CONF_STT_EXTRA_LANGUAGES]
        assert step["data"][CONF_STT_LANGUAGE_IDENTIFICATION]
        assert step["data_description"][CONF_STT_EXTRA_LANGUAGES]
        assert step["data_description"][CONF_STT_LANGUAGE_IDENTIFICATION]


def test_options_strings_label_turn_end_options():
    """Both string files label and describe the three turn-end options."""
    component = Path(__file__).parent.parent / "custom_components" / "soniox"
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text(encoding="utf-8"))
        step = strings["options"]["step"]["init"]
        for key in (
            CONF_STT_SONIOX_ENDS_TURN,
            CONF_STT_MAX_COMMAND_SECONDS,
            CONF_STT_WAKE_WORD_GUARD,
        ):
            assert step["data"][key]
            assert step["data_description"][key]



# The base form every save test submits (fields without a saved value).
_BASE_FORM = {
    CONF_STT_MODEL: "stt-rt-v6",
    CONF_STT_ASYNC_MODEL: "stt-async-v6",
    CONF_TTS_MODEL: "tts-rt-v2",
    CONF_TTS_VOICE: "Maya",
    CONF_TTS_LANGUAGE: "en",
    CONF_TTS_AUDIO_FORMAT: "mp3",
    CONF_TTS_SAMPLE_RATE: "24000",
}


async def test_options_live_words_default_off_with_default_topic(
    hass, aioclient_mock
):
    """Live words are off by default; the topic is a text box with soniox/live."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    switch_field, switch_selector = _boolean_selector(
        result, CONF_STT_MQTT_LIVE_WORDS
    )
    assert switch_field.default() is False
    assert switch_selector.selector_type == "boolean"
    topic_field, topic_selector = _selector(result, CONF_STT_MQTT_TOPIC)
    assert topic_field.default() == "soniox/live"
    assert topic_selector.selector_type == "text"


async def test_options_live_words_persist(hass, aioclient_mock):
    """Saving stores the switch as a bool and the topic without blanks."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_BASE_FORM,
            CONF_STT_MQTT_LIVE_WORDS: True,
            CONF_STT_MQTT_TOPIC: " mirror/hall/words ",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_MQTT_LIVE_WORDS] is True
    assert updated.options[CONF_STT_MQTT_TOPIC] == "mirror/hall/words"


async def test_options_live_words_empty_topic_means_the_default(
    hass, aioclient_mock
):
    """An emptied topic box saves soniox/live instead of an unusable topic."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_STT_MQTT_TOPIC: "old/topic"})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**_BASE_FORM, CONF_STT_MQTT_LIVE_WORDS: True, CONF_STT_MQTT_TOPIC: "  "},
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_MQTT_TOPIC] == "soniox/live"


@pytest.mark.parametrize("topic", ["soniox/#", "soniox/+/live", "$SYS/soniox"])
async def test_options_live_words_reject_a_topic_mqtt_refuses(
    hass, aioclient_mock, topic
):
    """Wildcards or a broker topic send the form back with the entered values."""
    _mock_catalog(aioclient_mock)
    saved = {CONF_STT_MQTT_LIVE_WORDS: False, CONF_STT_MQTT_TOPIC: "soniox/live"}
    entry = _entry(hass, options=saved)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**_BASE_FORM, CONF_STT_MQTT_LIVE_WORDS: True, CONF_STT_MQTT_TOPIC: topic},
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_STT_MQTT_TOPIC: "invalid_topic"}
    assert _selector(result, CONF_STT_MQTT_TOPIC)[0].default() == topic
    assert _boolean_selector(result, CONF_STT_MQTT_LIVE_WORDS)[0].default() is True
    assert dict(hass.config_entries.async_get_entry(entry.entry_id).options) == saved

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_BASE_FORM,
            CONF_STT_MQTT_LIVE_WORDS: True,
            CONF_STT_MQTT_TOPIC: "soniox/live",
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_MQTT_LIVE_WORDS] is True


async def test_options_missing_live_words_fields_keep_saved_values(
    hass, aioclient_mock
):
    """A form without the three fields leaves what they hold alone."""
    _mock_catalog(aioclient_mock)
    entry = _entry(
        hass,
        options={
            CONF_STT_MQTT_LIVE_WORDS: True,
            CONF_STT_MQTT_SATELLITES: ["assist_satellite.hall"],
            CONF_STT_MQTT_TOPIC: "a/b",
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], dict(_BASE_FORM)
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_STT_MQTT_LIVE_WORDS] is True
    assert updated.options[CONF_STT_MQTT_SATELLITES] == ["assist_satellite.hall"]
    assert updated.options[CONF_STT_MQTT_TOPIC] == "a/b"


async def test_options_live_words_from_chosen_satellites(hass, aioclient_mock):
    """A choice of Assist satellites, several if wanted, that can be emptied."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    field, selector = _selector(result, CONF_STT_MQTT_SATELLITES)
    assert field.default() == []
    assert selector.selector_type == "entity"
    assert selector.config["domain"] == ["assist_satellite"]
    assert selector.config["multiple"] is True

    for chosen in (["assist_satellite.hall", "assist_satellite.kitchen"], []):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**_BASE_FORM, CONF_STT_MQTT_SATELLITES: chosen}
        )
        assert result["type"] == "create_entry"
        updated = hass.config_entries.async_get_entry(entry.entry_id)
        assert updated.options[CONF_STT_MQTT_SATELLITES] == chosen
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert _selector(result, CONF_STT_MQTT_SATELLITES)[0].default() == chosen


async def test_options_live_words_refuse_another_kind_of_entity(hass, aioclient_mock):
    """Such as a media player, which starts no pipeline run."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {**_BASE_FORM, CONF_STT_MQTT_SATELLITES: ["media_player.hall"]},
        )


def test_options_strings_label_live_words_options():
    """Both string files label and describe the three options and the error."""
    component = Path(__file__).parent.parent / "custom_components" / "soniox"
    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text(encoding="utf-8"))
        step = strings["options"]["step"]["init"]
        for key in (
            CONF_STT_MQTT_LIVE_WORDS,
            CONF_STT_MQTT_SATELLITES,
            CONF_STT_MQTT_TOPIC,
        ):
            assert step["data"][key]
            assert step["data_description"][key]
        assert strings["options"]["error"]["invalid_topic"]


# -- shorter pauses and the sensitivity (0.3.1-mirror657.3) --------------------


def _shown(result: dict) -> dict:
    """Return the values with which a form opens."""
    return {field.schema: field.default() for field in result["data_schema"].schema}


async def test_options_show_shorter_pauses_and_the_sensitivity(hass, mock_catalog):
    """Both fields are on the form with the saved value."""
    entry = await load_entry(
        hass,
        mock_catalog,
        {CONF_TTS_REDUCE_SILENCE: True, CONF_ENDPOINT_SENSITIVITY: 0.3},
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    field, selector = _selector(result, CONF_TTS_REDUCE_SILENCE)
    assert field.default() is True
    assert selector.selector_type == "boolean"
    field, selector = _selector(result, CONF_ENDPOINT_SENSITIVITY)
    assert field.default() == 0.3
    assert selector.selector_type == "number"
    assert selector.config["min"] == -1.0
    assert selector.config["max"] == 1.0
    assert selector.config["step"] == 0.1
    assert selector.config["mode"] == "box"


async def test_options_shorter_pauses_only_for_a_model_that_can(hass, mock_catalog):
    """Without the field on the form, saving keeps the stored value."""
    saved = {CONF_TTS_MODEL: "tts-rt-v1", CONF_TTS_REDUCE_SILENCE: True}
    entry = await load_entry(hass, mock_catalog, saved)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    shown = _shown(result)
    assert CONF_TTS_REDUCE_SILENCE not in shown
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], shown
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_TTS_REDUCE_SILENCE] is True


async def test_options_an_old_client_keeps_the_saved_sensitivity(hass, mock_catalog):
    """A form sent without the field does not set it back to 0."""
    entry = await load_entry(hass, mock_catalog, {CONF_ENDPOINT_SENSITIVITY: -0.4})
    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})

    assert result["type"] == "create_entry"
    assert entry.options[CONF_ENDPOINT_SENSITIVITY] == -0.4


@pytest.mark.parametrize(
    ("entered", "saved"), [(0.1 + 0.2, 0.3), (-1, -1.0), (0, 0.0)]
)
async def test_options_sensitivity_is_saved_like_the_entity_saves_it(
    hass, mock_catalog, entered, saved
):
    """A number with two decimals, whatever the browser sends."""
    entry = await load_entry(hass, mock_catalog)
    result = await hass.config_entries.options.async_init(entry.entry_id)

    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ENDPOINT_SENSITIVITY: entered}
    )

    assert entry.options[CONF_ENDPOINT_SENSITIVITY] == saved
    assert type(entry.options[CONF_ENDPOINT_SENSITIVITY]) is float


async def test_options_an_open_form_does_not_undo_a_change(hass, mock_catalog):
    """A setting entity changed values while an administrator had the form open.

    The form sends every field back. What the administrator left alone keeps
    the new value; what they changed is theirs.
    """
    entry = await load_entry(
        hass, mock_catalog, {CONF_TTS_VOICE: "Maya", CONF_TTS_SPEED: 1.0}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    shown = _shown(result)

    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_TTS_VOICE: "Arthur",
            CONF_TTS_SPEED: 1.2,
            CONF_ENDPOINT_SENSITIVITY: 0.5,  # was not saved before
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**shown, CONF_TTS_SPEED: 0.9, CONF_MAX_ENDPOINT_DELAY_MS: 1500},
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_TTS_VOICE] == "Arthur"
    assert entry.options[CONF_ENDPOINT_SENSITIVITY] == 0.5
    assert entry.options[CONF_TTS_SPEED] == 0.9
    assert entry.options[CONF_MAX_ENDPOINT_DELAY_MS] == 1500


async def test_options_a_form_shown_again_keeps_both_sides(hass, mock_catalog):
    """After a rejected topic too, only the fields that were changed count."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_VOICE: "Maya"})
    result = await hass.config_entries.options.async_init(entry.entry_id)

    hass.config_entries.async_update_entry(entry, options={CONF_TTS_VOICE: "Arthur"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_shown(result),
            CONF_MAX_ENDPOINT_DELAY_MS: 1500,
            CONF_STT_MQTT_TOPIC: "words/#",
        },
    )
    assert result["errors"] == {CONF_STT_MQTT_TOPIC: "invalid_topic"}
    again = _shown(result)
    assert again[CONF_TTS_VOICE] == "Arthur"
    assert again[CONF_MAX_ENDPOINT_DELAY_MS] == 1500

    hass.config_entries.async_update_entry(entry, options={CONF_TTS_VOICE: "Nina"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**again, CONF_STT_MQTT_TOPIC: "words/live"}
    )

    assert result["type"] == "create_entry"
    assert entry.options[CONF_TTS_VOICE] == "Nina"
    assert entry.options[CONF_MAX_ENDPOINT_DELAY_MS] == 1500
    assert entry.options[CONF_STT_MQTT_TOPIC] == "words/live"


async def test_options_every_field_has_a_label(hass, mock_catalog):
    """In strings.json and in the English file that Home Assistant loads."""
    entry = await load_entry(hass, mock_catalog)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    component = Path(__file__).parent.parent / "custom_components" / "soniox"

    for name in ("strings.json", "translations/en.json"):
        strings = json.loads((component / name).read_text(encoding="utf-8"))
        labels = strings["options"]["step"]["init"]["data"]
        assert set(_shown(result)) == set(labels)


async def test_options_reply_timings_close_the_speech_fields(hass, aioclient_mock):
    """Off by default, with soniox/reply, after the fields of the replies."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    keys = [marker.schema for marker in result["data_schema"].schema]
    assert keys[-3:] == [
        CONF_TTS_MQTT_REPLY_TIMINGS,
        CONF_TTS_MQTT_REPLY_TOPIC,
        CONF_ENDPOINT_SENSITIVITY,
    ]
    switch_field, switch_selector = _boolean_selector(
        result, CONF_TTS_MQTT_REPLY_TIMINGS
    )
    assert switch_field.default() is False
    assert switch_selector.selector_type == "boolean"
    topic_field, topic_selector = _selector(result, CONF_TTS_MQTT_REPLY_TOPIC)
    assert topic_field.default() == "soniox/reply"
    assert topic_selector.selector_type == "text"


@pytest.mark.parametrize(
    ("entered", "saved"),
    [(" display/reply ", "display/reply"), ("  ", "soniox/reply")],
    ids=["blanks", "empty"],
)
async def test_options_reply_timings_persist(hass, aioclient_mock, entered, saved):
    """The switch as a bool, the topic without blanks; empty is the default."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass, options={CONF_TTS_MQTT_REPLY_TOPIC: "old/topic"})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_BASE_FORM,
            CONF_TTS_MQTT_REPLY_TIMINGS: True,
            CONF_TTS_MQTT_REPLY_TOPIC: entered,
        },
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_TTS_MQTT_REPLY_TIMINGS] is True
    assert updated.options[CONF_TTS_MQTT_REPLY_TOPIC] == saved
    assert updated.options[CONF_STT_MQTT_TOPIC] == "soniox/live"


async def test_options_reply_timings_reject_a_topic_mqtt_refuses(hass, aioclient_mock):
    """As for the live words: the form comes back, and nothing is saved."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_BASE_FORM,
            CONF_TTS_MQTT_REPLY_TIMINGS: True,
            CONF_TTS_MQTT_REPLY_TOPIC: "soniox/#",
        },
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_TTS_MQTT_REPLY_TOPIC: "invalid_topic"}
    assert dict(hass.config_entries.async_get_entry(entry.entry_id).options) == {}


@pytest.mark.parametrize(
    ("live", "reply"),
    [("soniox/live", " soniox/live "), ("display/words", "display/words")],
    ids=["the default", "another"],
)
async def test_options_reply_timings_need_a_topic_of_their_own(
    hass, aioclient_mock, live, reply
):
    """A receiver tells the live words and the reply timings apart by topic."""
    _mock_catalog(aioclient_mock)
    entry = _entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            **_BASE_FORM,
            CONF_STT_MQTT_TOPIC: live,
            CONF_TTS_MQTT_REPLY_TOPIC: reply,
        },
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_TTS_MQTT_REPLY_TOPIC: "same_topic"}
    assert dict(hass.config_entries.async_get_entry(entry.entry_id).options) == {}
    component = Path(__file__).parent.parent / "custom_components" / "soniox"
    for name in ("strings.json", "translations/en.json", "translations/nl.json"):
        strings = json.loads((component / name).read_text(encoding="utf-8"))
        assert strings["options"]["error"]["same_topic"]


async def test_options_missing_reply_timings_fields_keep_saved_values(
    hass, aioclient_mock
):
    _mock_catalog(aioclient_mock)
    saved = {CONF_TTS_MQTT_REPLY_TIMINGS: True, CONF_TTS_MQTT_REPLY_TOPIC: "a/b"}
    entry = _entry(hass, options=saved)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], dict(_BASE_FORM)
    )

    assert result["type"] == "create_entry"
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_TTS_MQTT_REPLY_TIMINGS] is True
    assert updated.options[CONF_TTS_MQTT_REPLY_TOPIC] == "a/b"
