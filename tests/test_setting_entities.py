"""The setting entities: ten options that anyone who may control entities can set.

The configuration screen is for administrators only. Each entity here is a
live view of one option of the config entry: it shows what is saved, whoever
saved it, and saves what it is set to.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.auth.const import GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.components.homeassistant.exposed_entities import (
    async_should_expose,
)
from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.soniox.const import (
    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    CONF_ENDPOINT_SENSITIVITY,
    CONF_MAX_ENDPOINT_DELAY_MS,
    CONF_STT_LANGUAGE_IDENTIFICATION,
    CONF_STT_MAX_COMMAND_SECONDS,
    CONF_STT_MQTT_LIVE_WORDS,
    CONF_STT_WAKE_WORD_GUARD,
    CONF_TTS_MODEL,
    CONF_TTS_MQTT_REPLY_TIMINGS,
    CONF_TTS_REDUCE_SILENCE,
    CONF_TTS_SPEED,
    CONF_TTS_VOICE,
    DOMAIN,
)

from .helpers import (
    audio,
    load_entry,
    metadata,
    reference_models,
    setting_id,
    setups,
    speech_entities,
)

COMPONENT = Path(__file__).parent.parent / "custom_components" / "soniox"
CUSTOM_VOICE = "497f6eca-6276-4993-bfeb-53cbbbba6f08"

# domain, option, English name, state without a saved value
SETTINGS = [
    ("select", CONF_TTS_VOICE, "Voice", "Maya"),
    ("number", CONF_TTS_SPEED, "Speaking speed", "1.0"),
    ("switch", CONF_TTS_REDUCE_SILENCE, "Shorter pauses", "off"),
    ("number", CONF_MAX_ENDPOINT_DELAY_MS, "Longest wait after speech", "2000"),
    (
        "number",
        CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
        "Faster end of speech",
        "0",
    ),
    ("number", CONF_ENDPOINT_SENSITIVITY, "End-of-speech sensitivity", "0.0"),
    (
        "switch",
        CONF_STT_LANGUAGE_IDENTIFICATION,
        "Identify the spoken language",
        "off",
    ),
    ("number", CONF_STT_MAX_COMMAND_SECONDS, "Maximum command length", "15"),
    (
        "switch",
        CONF_STT_WAKE_WORD_GUARD,
        "Keep listening after a wake-word leftover",
        "on",
    ),
    ("switch", CONF_STT_MQTT_LIVE_WORDS, "Live words", "off"),
    ("switch", CONF_TTS_MQTT_REPLY_TIMINGS, "Reply timings", "off"),
]

# domain, option, service, data, value to be saved, state to be shown
CHANGES = [
    (
        "select",
        CONF_TTS_VOICE,
        "select_option",
        {"option": "Arthur"},
        "Arthur",
        "Arthur",
    ),
    ("number", CONF_TTS_SPEED, "set_value", {"value": 1.05}, 1.05, "1.05"),
    ("switch", CONF_TTS_REDUCE_SILENCE, "turn_on", {}, True, "on"),
    ("number", CONF_MAX_ENDPOINT_DELAY_MS, "set_value", {"value": 1250}, 1250, "1250"),
    (
        "number",
        CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
        "set_value",
        {"value": 2},
        2,
        "2",
    ),
    ("number", CONF_ENDPOINT_SENSITIVITY, "set_value", {"value": -0.3}, -0.3, "-0.3"),
    ("switch", CONF_STT_LANGUAGE_IDENTIFICATION, "turn_on", {}, True, "on"),
    ("number", CONF_STT_MAX_COMMAND_SECONDS, "set_value", {"value": 20}, 20, "20"),
    ("switch", CONF_STT_WAKE_WORD_GUARD, "turn_off", {}, False, "off"),
    ("switch", CONF_STT_MQTT_LIVE_WORDS, "turn_on", {}, True, "on"),
    ("switch", CONF_TTS_MQTT_REPLY_TIMINGS, "turn_on", {}, True, "on"),
]


def _ids(settings) -> list[str]:
    return [setting[1] for setting in settings]


async def _user(hass, group_id: str) -> Context:
    """Return the context of a user who is no administrator."""
    group = await hass.auth.async_get_group(group_id)
    user = MockUser(groups=[group]).add_to_hass(hass)
    assert not user.is_admin
    return Context(user_id=user.id)


async def _call(hass, entity_id: str, service: str, data=None, context=None):
    """Call a service of the entity's own domain and wait for its answer."""
    await hass.services.async_call(
        entity_id.partition(".")[0],
        service,
        {"entity_id": entity_id, **(data or {})},
        blocking=True,
        context=context,
    )


# -- the entities as they are --------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "option", "name", "state"), SETTINGS, ids=_ids(SETTINGS)
)
async def test_each_setting_is_a_config_entity_on_the_soniox_device(
    hass, mock_catalog, domain, option, name, state
):
    """Beside the speech entities, with a name and the default as its state."""
    entry = await load_entry(hass, mock_catalog)
    _, _, tts = speech_entities(hass)

    registry = er.async_get(hass)
    registered = registry.async_get(setting_id(hass, entry, domain, option))

    assert registered.entity_category is EntityCategory.CONFIG
    assert registered.disabled_by is None
    assert registered.original_name == name
    assert registered.device_id == registry.async_get(tts.entity_id).device_id
    shown = hass.states.get(registered.entity_id)
    assert shown.state == state
    assert shown.name == f"Soniox (United States) {name}"


async def test_nothing_else_is_added(hass, mock_catalog):
    """The eleven settings and the three speech entities, on one device."""
    entry = await load_entry(hass, mock_catalog)

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)

    assert sorted(entity.unique_id for entity in entities) == sorted(
        [f"{entry.entry_id}-{option}" for _, option, _, _ in SETTINGS]
        + [f"{entry.entry_id}-{speech}" for speech in ("stt", "stt-async", "tts")]
    )
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [device.name for device in devices] == ["Soniox (United States)"]


@pytest.mark.parametrize(
    ("option", "low", "high", "step", "unit"),
    [
        (CONF_TTS_SPEED, 0.7, 1.3, 0.05, None),
        (CONF_MAX_ENDPOINT_DELAY_MS, 500, 3000, 100, "ms"),
        (CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL, 0, 3, 1, None),
        (CONF_ENDPOINT_SENSITIVITY, -1.0, 1.0, 0.1, None),
        (CONF_STT_MAX_COMMAND_SECONDS, 5, 60, 1, "s"),
    ],
)
async def test_numbers_tell_their_range(
    hass, mock_catalog, option, low, high, step, unit
):
    """The range is the one that Soniox or the integration accepts."""
    entry = await load_entry(hass, mock_catalog)

    attributes = hass.states.get(setting_id(hass, entry, "number", option)).attributes

    assert (attributes["min"], attributes["max"], attributes["step"]) == (
        low,
        high,
        step,
    )
    assert attributes.get("unit_of_measurement") == unit


async def test_the_speed_range_is_the_one_of_the_model(hass, mock_catalog):
    """The catalog says for each model how slow and how fast it can speak."""
    models = reference_models()
    models["models"][0].update(speed_min=0.8, speed_max=1.2)
    entry = await load_entry(hass, mock_catalog, models=models)
    speed = setting_id(hass, entry, "number", CONF_TTS_SPEED)

    assert hass.states.get(speed).attributes["min"] == 0.8
    assert hass.states.get(speed).attributes["max"] == 1.2
    with pytest.raises(ServiceValidationError):
        await _call(hass, speed, "set_value", {"value": 1.25})
    await _call(hass, speed, "set_value", {"value": 1.2})
    assert entry.options[CONF_TTS_SPEED] == 1.2


async def test_settings_are_not_offered_to_assist(hass, mock_catalog):
    """Assist gets no new entities, and Soniox no new home names, by default."""
    assert await async_setup_component(hass, "homeassistant", {}) is True
    entry = await load_entry(hass, mock_catalog)

    for domain, option, _, _ in SETTINGS:
        entity_id = setting_id(hass, entry, domain, option)
        assert async_should_expose(hass, "conversation", entity_id) is False


# -- setting them --------------------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "option", "service", "data", "saved", "state"),
    CHANGES,
    ids=_ids(CHANGES),
)
async def test_an_ordinary_user_changes_a_setting(
    hass, mock_catalog, aioclient_mock, domain, option, service, data, saved, state
):
    """The option is saved and shown before the call returns, without a reload."""
    others = {CONF_TTS_MODEL: "tts-rt-v2", "stt_mqtt_topic": "a/b"}
    entry = await load_entry(hass, mock_catalog, others)
    before = speech_entities(hass)
    entity_id = setting_id(hass, entry, domain, option)

    await _call(hass, entity_id, service, data, await _user(hass, GROUP_ID_USER))

    assert hass.states.get(entity_id).state == state
    assert dict(entry.options) == {**others, option: saved}
    assert type(entry.options[option]) is type(saved)
    await hass.async_block_till_done()
    assert setups(aioclient_mock) == 1
    assert speech_entities(hass) == before


@pytest.mark.parametrize(
    ("domain", "option", "service", "data", "saved", "state"),
    CHANGES,
    ids=_ids(CHANGES),
)
async def test_a_read_only_user_changes_nothing(
    hass, mock_catalog, domain, option, service, data, saved, state
):
    """Home Assistant's own permissions decide who may set them."""
    entry = await load_entry(hass, mock_catalog)
    entity_id = setting_id(hass, entry, domain, option)

    with pytest.raises(Unauthorized):
        await _call(
            hass, entity_id, service, data, await _user(hass, GROUP_ID_READ_ONLY)
        )

    assert dict(entry.options) == {}


async def test_a_switch_goes_both_ways(hass, mock_catalog):
    """Off is saved as off, not dropped."""
    entry = await load_entry(hass, mock_catalog)
    switch = setting_id(hass, entry, "switch", CONF_STT_MQTT_LIVE_WORDS)

    for service, value in (("turn_on", True), ("turn_off", False), ("toggle", True)):
        await _call(hass, switch, service)
        assert entry.options[CONF_STT_MQTT_LIVE_WORDS] is value
        assert hass.states.get(switch).state == ("on" if value else "off")


@pytest.mark.parametrize(
    ("option", "value"),
    [
        (CONF_TTS_SPEED, 1.35),
        (CONF_TTS_SPEED, 0.65),
        (CONF_MAX_ENDPOINT_DELAY_MS, 499),
        (CONF_MAX_ENDPOINT_DELAY_MS, 3001),
        (CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL, 4),
        (CONF_ENDPOINT_SENSITIVITY, -1.1),
        (CONF_STT_MAX_COMMAND_SECONDS, 4),
    ],
)
async def test_a_number_outside_the_range_is_refused(hass, mock_catalog, option, value):
    """Soniox would refuse it, so it is never saved."""
    entry = await load_entry(hass, mock_catalog)

    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            setting_id(hass, entry, "number", option),
            "set_value",
            {"value": value},
        )

    assert dict(entry.options) == {}


async def test_rounding_noise_is_not_saved(hass, mock_catalog):
    """A slider that counts in steps sends 0.7999999999999999 for 0.8."""
    entry = await load_entry(hass, mock_catalog)
    assert 0.7 + 0.1 != 0.8

    await _call(
        hass,
        setting_id(hass, entry, "number", CONF_TTS_SPEED),
        "set_value",
        {"value": 0.7 + 0.1},
    )
    await _call(
        hass,
        setting_id(hass, entry, "number", CONF_MAX_ENDPOINT_DELAY_MS),
        "set_value",
        {"value": 1249.9999},
    )

    assert entry.options[CONF_TTS_SPEED] == 0.8
    assert entry.options[CONF_MAX_ENDPOINT_DELAY_MS] == 1250


async def test_stepping_down_to_zero_shows_zero(hass, mock_catalog):
    """Three steps of 0.1 down from 0.3 end a hair below zero, not at "-0.0"."""
    entry = await load_entry(hass, mock_catalog, {CONF_ENDPOINT_SENSITIVITY: 0.3})
    sensitivity = setting_id(hass, entry, "number", CONF_ENDPOINT_SENSITIVITY)
    assert hass.states.get(sensitivity).state == "0.3"
    value = 0.3 - 0.1 - 0.1 - 0.1
    assert value < 0

    await _call(hass, sensitivity, "set_value", {"value": value})

    assert hass.states.get(sensitivity).state == "0.0"


# -- one truth -----------------------------------------------------------------


async def test_the_configuration_screen_and_the_entities_show_the_same(
    hass, mock_catalog
):
    """What one side saves, the other side shows."""
    entry = await load_entry(hass, mock_catalog)
    speed = setting_id(hass, entry, "number", CONF_TTS_SPEED)
    voice = setting_id(hass, entry, "select", CONF_TTS_VOICE)
    pauses = setting_id(hass, entry, "switch", CONF_TTS_REDUCE_SILENCE)
    sensitivity = setting_id(hass, entry, "number", CONF_ENDPOINT_SENSITIVITY)

    await _call(hass, speed, "set_value", {"value": 1.1})
    await _call(hass, voice, "select_option", {"option": "Nina"})
    await _call(hass, pauses, "turn_on")
    await _call(hass, sensitivity, "set_value", {"value": 0.3})
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    shown = {field.schema: field.default() for field in flow["data_schema"].schema}

    assert shown[CONF_TTS_SPEED] == 1.1
    assert shown[CONF_TTS_VOICE] == "Nina"
    assert shown[CONF_TTS_REDUCE_SILENCE] is True
    assert shown[CONF_ENDPOINT_SENSITIVITY] == 0.3

    result = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            **shown,
            CONF_TTS_SPEED: 0.9,
            CONF_TTS_VOICE: "Arthur",
            CONF_TTS_REDUCE_SILENCE: False,
            CONF_ENDPOINT_SENSITIVITY: -0.2,
            CONF_MAX_ENDPOINT_DELAY_MS: 1500,
        },
    )

    assert result["type"] == "create_entry"
    assert hass.states.get(speed).state == "0.9"
    assert hass.states.get(voice).state == "Arthur"
    assert hass.states.get(pauses).state == "off"
    assert hass.states.get(sensitivity).state == "-0.2"
    delay = setting_id(hass, entry, "number", CONF_MAX_ENDPOINT_DELAY_MS)
    assert hass.states.get(delay).state == "1500"


# -- the voice -----------------------------------------------------------------


async def test_each_voice_has_a_label_to_choose_by(hass, mock_catalog):
    """The state is the voice's id; `voices` says what each one sounds like."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_VOICE: "Arthur"})

    state = hass.states.get(setting_id(hass, entry, "select", CONF_TTS_VOICE))
    voices = state.attributes["voices"]

    assert state.state == "Arthur"
    listed = [voice["id"] for voice in reference_models()["models"][0]["voices"]]
    assert state.attributes["options"] == [*listed, CUSTOM_VOICE]
    assert list(voices) == state.attributes["options"]
    assert voices["Arthur"] == {
        "name": "Arthur",
        "gender": "male",
        "accent": "British",
        "character": "deep, mature",
        "description": (
            "A deep, mature male voice with a rich British accent, measured "
            "pacing, and a textured tone that feels composed, assured, and "
            "quietly powerful."
        ),
        "label": "Arthur — male, British accent, deep, mature",
        "available": True,
    }
    assert voices["Maya"]["label"] == "Maya — female, steady, clear"
    assert voices[CUSTOM_VOICE] == {
        "name": "My Cloned Voice",
        "gender": "",
        "accent": "",
        "character": "",
        "description": "",
        "label": "My Cloned Voice — custom",
        "available": True,
    }
    # Every entry of Soniox's own list gets its gender and a few words.
    assert all(voices[voice]["gender"] for voice in listed)
    assert all(voices[voice]["character"] for voice in listed)
    # Enough text to miss in the history of every change.
    assert "voices" in state.state_info["unrecorded_attributes"]


async def test_a_voice_that_soniox_no_longer_lists_stays_visible(
    hass, mock_catalog, mock_soniox_ws
):
    """It stays the state, marked; after another choice it is gone."""
    entry = await load_entry(hass, mock_catalog, {CONF_TTS_VOICE: "Retired"})
    voice = setting_id(hass, entry, "select", CONF_TTS_VOICE)

    state = hass.states.get(voice)
    assert state.state == "Retired"
    assert state.attributes["options"][-1] == "Retired"
    assert state.attributes["voices"]["Retired"] == {
        "name": "Retired",
        "gender": "",
        "accent": "",
        "character": "",
        "description": "",
        "label": "Retired — not in Soniox's list",
        "available": False,
    }
    with pytest.raises(ServiceValidationError):
        await _call(hass, voice, "select_option", {"option": "Nobody"})
    assert entry.options == {CONF_TTS_VOICE: "Retired"}

    await _call(hass, voice, "select_option", {"option": "Owen"})
    state = hass.states.get(voice)
    assert state.state == "Owen"
    assert "Retired" not in state.attributes["options"]
    assert "Retired" not in state.attributes["voices"]


@pytest.mark.parametrize(
    ("options", "models"),
    [
        ({CONF_TTS_MODEL: "tts-rt-v9", CONF_TTS_VOICE: "Arthur"}, reference_models()),
        ({CONF_TTS_VOICE: "Arthur"}, {"models": []}),
    ],
    ids=["model not in the list", "empty list"],
)
async def test_without_a_catalog_for_the_model_the_saved_values_stay(
    hass, mock_catalog, options, models
):
    """What is known still shows; what depends on the model is guarded."""
    entry = await load_entry(hass, mock_catalog, options, models=models)

    voice = hass.states.get(setting_id(hass, entry, "select", CONF_TTS_VOICE))
    assert voice.state == "Arthur"
    assert voice.attributes["options"] == ["Arthur"]
    assert voice.attributes["voices"]["Arthur"]["available"] is False
    speed = hass.states.get(setting_id(hass, entry, "number", CONF_TTS_SPEED))
    assert speed.state == "1.0"
    assert (speed.attributes["min"], speed.attributes["max"]) == (0.7, 1.3)
    pauses = setting_id(hass, entry, "switch", CONF_TTS_REDUCE_SILENCE)
    assert hass.states.get(pauses).state == STATE_UNAVAILABLE


async def test_a_model_without_speed_and_silence_has_neither(hass, mock_catalog):
    """Both entities are unavailable, the saved values stay saved."""
    options = {
        CONF_TTS_MODEL: "tts-rt-v1",
        CONF_TTS_SPEED: 1.2,
        CONF_TTS_REDUCE_SILENCE: True,
    }
    entry = await load_entry(hass, mock_catalog, options)

    for domain, option in (
        ("number", CONF_TTS_SPEED),
        ("switch", CONF_TTS_REDUCE_SILENCE),
    ):
        entity_id = setting_id(hass, entry, domain, option)
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
    voice = hass.states.get(setting_id(hass, entry, "select", CONF_TTS_VOICE))
    assert voice.attributes["options"] == ["Maya", "Daniel"]
    assert dict(entry.options) == options


# -- values that the screen cannot save ----------------------------------------


@pytest.mark.parametrize(
    ("option", "stored", "shown", "sent"),
    [
        (CONF_MAX_ENDPOINT_DELAY_MS, 5000, "5000", 3000),
        (CONF_MAX_ENDPOINT_DELAY_MS, 100, "100", 500),
        (CONF_MAX_ENDPOINT_DELAY_MS, "soon", "2000", 2000),
        (CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL, 7, "7", 3),
        (CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL, None, "0", 0),
        (CONF_ENDPOINT_SENSITIVITY, 2, "2.0", 1.0),
        (CONF_ENDPOINT_SENSITIVITY, "high", "0.0", None),
    ],
)
async def test_a_stored_number_out_of_range_is_shown_and_sent_within_it(
    hass, mock_catalog, mock_soniox_ws, option, stored, shown, sent
):
    """Edited by hand: the entity shows it, and Soniox is not asked for it."""
    entry = await load_entry(hass, mock_catalog, {option: stored})
    realtime, _, _ = speech_entities(hass)
    ws = mock_soniox_ws([{"finished": True}])

    await realtime.async_process_audio_stream(metadata(), audio())

    assert hass.states.get(setting_id(hass, entry, "number", option)).state == shown
    assert ws.sent[0].get(option) == sent
    assert entry.options[option] == stored


# -- names ---------------------------------------------------------------------


def _entity_strings(name: str) -> dict:
    return json.loads((COMPONENT / name).read_text(encoding="utf-8"))["entity"]


def _texts(strings, path="") -> dict[str, str]:
    """Return every text of nested strings under its path."""
    if isinstance(strings, str):
        return {path: strings}
    return {
        key: text
        for name, value in strings.items()
        for key, text in _texts(value, f"{path}/{name}").items()
    }


def test_every_setting_is_named_in_english_and_dutch():
    """The two English files are the same; the Dutch one names the same things."""
    english = _entity_strings("strings.json")

    assert _entity_strings("translations/en.json") == english
    texts = _texts(english)
    dutch = _texts(_entity_strings("translations/nl.json"))
    assert dutch.keys() == texts.keys()
    assert [key for key in texts if dutch[key].strip() in ("", texts[key])] == []
    named = {
        (domain, option): strings["name"]
        for domain, options in english.items()
        for option, strings in options.items()
    }
    assert named == {(domain, option): name for domain, option, name, _ in SETTINGS}


async def test_home_assistant_reads_the_dutch_names(hass, mock_catalog):
    """A custom integration's nl.json counts, and English fills the rest."""
    await load_entry(hass, mock_catalog)

    names = await async_get_translations(hass, "nl", "entity", {DOMAIN})
    screen = await async_get_translations(hass, "nl", "options", {DOMAIN})

    prefix = f"component.{DOMAIN}"
    assert names[f"{prefix}.entity.select.tts_voice.name"] == "Stem"
    assert names[f"{prefix}.entity.number.tts_speed.name"] == "Spreeksnelheid"
    assert screen[f"{prefix}.options.step.init.title"] == "Soniox defaults"
