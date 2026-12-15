"""Config flow for the Soniox integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .catalog import (
    CatalogFetchError,
    CatalogModel,
    SttLanguagesByModel,
    async_fetch_catalog,
    stt_languages_for_model,
)
from .const import (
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
    DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
    DEFAULT_ENDPOINT_SENSITIVITY,
    DEFAULT_MAX_ENDPOINT_DELAY_MS,
    DEFAULT_REGION,
    DEFAULT_STT_ASYNC_MODEL,
    DEFAULT_STT_EXTRA_LANGUAGES,
    DEFAULT_STT_HOME_CONTEXT,
    DEFAULT_STT_LANGUAGE_IDENTIFICATION,
    DEFAULT_STT_MAX_COMMAND_SECONDS,
    DEFAULT_STT_MODEL,
    DEFAULT_STT_MQTT_LIVE_WORDS,
    DEFAULT_STT_MQTT_SATELLITES,
    DEFAULT_STT_MQTT_TOPIC,
    DEFAULT_STT_SONIOX_ENDS_TURN,
    DEFAULT_STT_WAKE_WORD_GUARD,
    DEFAULT_TTS_AUDIO_FORMAT,
    DEFAULT_TTS_LANGUAGE,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_MQTT_REPLY_TIMINGS,
    DEFAULT_TTS_MQTT_REPLY_TOPIC,
    DEFAULT_TTS_REDUCE_SILENCE,
    DEFAULT_TTS_SAMPLE_RATE,
    DEFAULT_TTS_SPEED,
    DEFAULT_TTS_VOICE,
    DOMAIN,
    REGION_EU,
    REGION_JP,
    REGION_LABELS,
    REGION_US,
    STT_ASYNC_MODELS,
    STT_REALTIME_MODELS,
    SUPPORTED_LANGUAGES,
    TTS_MODELS,
    endpoints_for_region,
    is_valid_publish_topic,
)
from .options import (
    ENDPOINT_LATENCY_LEVEL,
    ENDPOINT_SENSITIVITY,
    MAX_COMMAND_SECONDS,
    MAX_ENDPOINT_DELAY,
    NumberOption,
)

_LOGGER = logging.getLogger(__name__)

TTS_AUDIO_FORMATS = ["mp3", "wav", "pcm_s16le"]
TTS_SAMPLE_RATES = [8000, 16000, 24000, 44100, 48000]


def _model_options(
    choices: list[str], current: str | None
) -> list[SelectOptionDict]:
    """Keep a user-saved custom model visible in the dropdown."""
    values = list(choices)
    if current and current not in values:
        values.append(current)
    return [SelectOptionDict(value=value, label=value) for value in values]


def _stt_language_options(
    languages_by_model: SttLanguagesByModel,
    *models: str,
) -> list[SelectOptionDict]:
    """Union of the selected models' API languages, realtime order first."""
    options: list[SelectOptionDict] = []
    seen: set[str] = set()
    for model in models:
        for language in stt_languages_for_model(languages_by_model, model):
            if language.code in seen:
                continue
            seen.add(language.code)
            label = (
                language.code
                if language.name == language.code
                else f"{language.name} ({language.code})"
            )
            options.append(SelectOptionDict(value=language.code, label=label))
    return options


def _number_box(option: NumberOption) -> NumberSelector:
    """Return a box for a numeric option, with the option's own range."""
    return NumberSelector(
        NumberSelectorConfig(
            min=option.minimum,
            max=option.maximum,
            step=option.step,
            mode=NumberSelectorMode.BOX,
        )
    )


def _region_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(
                    value=REGION_US, label="United States — api.soniox.com"
                ),
                SelectOptionDict(
                    value=REGION_EU, label="European Union — api.eu.soniox.com"
                ),
                SelectOptionDict(
                    value=REGION_JP, label="Japan — api.jp.soniox.com"
                ),
            ],
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _credentials_schema(
    *, api_key: str | None = None, region: str = DEFAULT_REGION
) -> vol.Schema:
    api_key_field = (
        vol.Required(CONF_API_KEY, default=api_key)
        if api_key
        else vol.Required(CONF_API_KEY)
    )
    return vol.Schema(
        {
            api_key_field: str,
            vol.Required(CONF_REGION, default=region): _region_selector(),
        }
    )


def _entry_title(region: str) -> str:
    label = REGION_LABELS.get(region, REGION_LABELS[DEFAULT_REGION])
    return f"Soniox ({label})"


def _key_suffix(api_key: str) -> str:
    """Return a short, non-secret tail of an API key for display and ids."""
    return api_key[-8:]


def _unique_id(region: str, api_key: str) -> str:
    """Identify an entry by its region and key tail, never by the full key."""
    return f"{region}:{_key_suffix(api_key)}"


async def _validate_api_key(
    session: aiohttp.ClientSession, api_key: str, region: str
) -> str | None:
    """Return an error key, or None if the key works on the chosen region."""
    endpoints = endpoints_for_region(region)
    try:
        async with session.get(
            endpoints.tts_models_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 401:
                return "invalid_auth"
            if resp.status >= 400:
                return "cannot_connect"
    except aiohttp.ClientError:
        return "cannot_connect"
    except TimeoutError:
        return "cannot_connect"
    return None


class SonioxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Soniox."""

    VERSION = 3

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for the API key and regional endpoint."""
        errors: dict[str, str] = {}

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            error = await _validate_api_key(
                session, user_input[CONF_API_KEY], user_input[CONF_REGION]
            )
            if error:
                errors["base"] = error
            else:
                await self.async_set_unique_id(
                    _unique_id(user_input[CONF_REGION], user_input[CONF_API_KEY])
                )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=_entry_title(user_input[CONF_REGION]), data=user_input
                )

        defaults = user_input or {}
        return self.async_show_form(
            step_id="user",
            data_schema=_credentials_schema(
                api_key=defaults.get(CONF_API_KEY),
                region=defaults.get(CONF_REGION, DEFAULT_REGION),
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating the API key and regional endpoint."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            error = await _validate_api_key(
                session, user_input[CONF_API_KEY], user_input[CONF_REGION]
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, **user_input},
                    title=_entry_title(user_input[CONF_REGION]),
                    unique_id=(
                        _unique_id(user_input[CONF_REGION], user_input[CONF_API_KEY])
                    ),
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_credentials_schema(
                region=entry.data.get(CONF_REGION, DEFAULT_REGION)
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication after Soniox rejected the stored key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for a replacement API key for the entry's region."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            region = entry.data.get(CONF_REGION, DEFAULT_REGION)
            error = await _validate_api_key(
                session, user_input[CONF_API_KEY], region
            )
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_API_KEY: user_input[CONF_API_KEY]},
                    unique_id=_unique_id(region, user_input[CONF_API_KEY]),
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            description_placeholders={
                "key_suffix": _key_suffix(
                    entry.data.get(CONF_API_KEY, "")
                )
            },
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return SonioxOptionsFlow()


class SonioxOptionsFlow(OptionsFlow):
    """Per-engine defaults that the user can change without re-adding the entry."""

    # What was saved when the form opened, as the form shows it.
    _opened_with: dict[str, Any] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show / save the options form."""
        errors: dict[str, str] = {}
        if user_input is not None:
            saved = self.config_entry.options
            # The form saves every field, and a setting entity may have changed
            # one while it was open: a field that was left alone here keeps the
            # value that is saved now.
            opened_with = self._opened_with or {}
            for key, shown in opened_with.items():
                if key in saved and user_input.get(key) == shown:
                    user_input[key] = opened_with[key] = saved[key]
            # A form without the fields of the live words or the reply timings
            # keeps the saved values; an empty topic means the default one.
            published: dict[str, Any] = {}
            for switch, switch_default, topic_key, topic_default in (
                (
                    CONF_STT_MQTT_LIVE_WORDS,
                    DEFAULT_STT_MQTT_LIVE_WORDS,
                    CONF_STT_MQTT_TOPIC,
                    DEFAULT_STT_MQTT_TOPIC,
                ),
                (
                    CONF_TTS_MQTT_REPLY_TIMINGS,
                    DEFAULT_TTS_MQTT_REPLY_TIMINGS,
                    CONF_TTS_MQTT_REPLY_TOPIC,
                    DEFAULT_TTS_MQTT_REPLY_TOPIC,
                ),
            ):
                on = user_input.get(switch)
                if on is None:
                    on = saved.get(switch, switch_default)
                topic = user_input.get(topic_key)
                if topic is None:
                    topic = saved.get(topic_key, topic_default)
                topic = str(topic).strip() or topic_default
                # A topic that MQTT refuses would silently publish nothing.
                if not is_valid_publish_topic(topic):
                    errors[topic_key] = "invalid_topic"
                published[switch] = bool(on)
                published[topic_key] = topic
            # A receiver tells the live words and the reply timings apart by
            # their topics.
            if (
                not errors
                and published[CONF_TTS_MQTT_REPLY_TOPIC]
                == published[CONF_STT_MQTT_TOPIC]
            ):
                errors[CONF_TTS_MQTT_REPLY_TOPIC] = "same_topic"
        if user_input is not None and not errors:
            user_input.update(published)
            for key, default in (
                (CONF_TTS_SAMPLE_RATE, DEFAULT_TTS_SAMPLE_RATE),
                (CONF_MAX_ENDPOINT_DELAY_MS, DEFAULT_MAX_ENDPOINT_DELAY_MS),
                (
                    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
                    DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
                ),
                (CONF_STT_MAX_COMMAND_SECONDS, DEFAULT_STT_MAX_COMMAND_SECONDS),
            ):
                try:
                    user_input[key] = int(user_input[key])
                except (KeyError, TypeError, ValueError):
                    user_input[key] = default
            # Preserve a previously saved speed when the form held no speed
            # field (fetch failure or model without speed adjustment).
            user_input.setdefault(
                CONF_TTS_SPEED,
                self.config_entry.options.get(
                    CONF_TTS_SPEED, DEFAULT_TTS_SPEED
                ),
            )
            saved = self.config_entry.options
            extras = user_input.get(CONF_STT_EXTRA_LANGUAGES)
            if extras is None:
                extras = saved.get(
                    CONF_STT_EXTRA_LANGUAGES, DEFAULT_STT_EXTRA_LANGUAGES
                )
            user_input[CONF_STT_EXTRA_LANGUAGES] = list(
                dict.fromkeys(code for code in extras if isinstance(code, str))
            )
            identification = user_input.get(CONF_STT_LANGUAGE_IDENTIFICATION)
            if identification is None:
                identification = saved.get(
                    CONF_STT_LANGUAGE_IDENTIFICATION,
                    DEFAULT_STT_LANGUAGE_IDENTIFICATION,
                )
            user_input[CONF_STT_LANGUAGE_IDENTIFICATION] = bool(identification)
            # The same for these three: the first is on the form only for a model
            # that supports it.
            for key in (
                CONF_TTS_REDUCE_SILENCE,
                CONF_ENDPOINT_SENSITIVITY,
                CONF_STT_MQTT_SATELLITES,
            ):
                if key not in user_input and key in saved:
                    user_input[key] = saved[key]
            if CONF_ENDPOINT_SENSITIVITY in user_input:
                user_input[CONF_ENDPOINT_SENSITIVITY] = ENDPOINT_SENSITIVITY.stored(
                    user_input
                )
            return self.async_create_entry(title="", data=user_input)

        opts: Mapping[str, Any] = self.config_entry.options
        if user_input is not None:
            # Show the form again with the values just entered.
            opts = {**opts, **user_input}
        voice_options: list[SelectOptionDict] = []
        self._catalog_model: CatalogModel | None = None

        try:
            catalog = await async_fetch_catalog(
                async_get_clientsession(self.hass),
                endpoints_for_region(
                    self.config_entry.data.get(CONF_REGION, DEFAULT_REGION)
                ),
                self.config_entry.data[CONF_API_KEY],
            )
        except CatalogFetchError:
            errors["base"] = "cannot_connect"
        else:
            model = catalog.models.get(
                opts.get(CONF_TTS_MODEL, DEFAULT_TTS_MODEL)
            )
            if model is not None:
                self._catalog_model = model
                voice_options = [
                    SelectOptionDict(value=voice.voice_id, label=voice.label)
                    for voice in (*model.voices, *model.custom_voices)
                ]

        # Guarantee the default (or saved) voice is a valid choice so the form
        # stays savable even when the catalog is unavailable / lists no voices.
        fallback_voice = opts.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE)
        if fallback_voice not in {
            option["value"] for option in voice_options
        }:
            voice_options.append(
                SelectOptionDict(value=fallback_voice, label=fallback_voice)
            )

        schema = self._options_schema(opts, voice_options)
        if self._opened_with is None:
            self._opened_with = {
                marker.schema: marker.default() for marker in schema.schema
            }
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )

    def _options_schema(
        self,
        opts: Mapping[str, Any],
        voice_options: list[SelectOptionDict],
    ) -> vol.Schema:
        """Build the options form schema."""
        lang_options = [
            SelectOptionDict(value=code, label=code) for code in SUPPORTED_LANGUAGES
        ]
        format_options = [
            SelectOptionDict(value=f, label=f) for f in TTS_AUDIO_FORMATS
        ]
        sample_rate_options = [
            SelectOptionDict(value=str(r), label=str(r)) for r in TTS_SAMPLE_RATES
        ]
        stt_model_options = _model_options(
            STT_REALTIME_MODELS, opts.get(CONF_STT_MODEL)
        )
        stt_async_model_options = _model_options(
            STT_ASYNC_MODELS, opts.get(CONF_STT_ASYNC_MODEL)
        )
        tts_model_options = _model_options(TTS_MODELS, opts.get(CONF_TTS_MODEL))

        runtime_data = getattr(self.config_entry, "runtime_data", None)
        extra_language_options = _stt_language_options(
            runtime_data.stt_languages if runtime_data is not None else {},
            opts.get(CONF_STT_MODEL, DEFAULT_STT_MODEL),
            opts.get(CONF_STT_ASYNC_MODEL, DEFAULT_STT_ASYNC_MODEL),
        )
        saved_extra_languages = list(
            opts.get(CONF_STT_EXTRA_LANGUAGES, DEFAULT_STT_EXTRA_LANGUAGES)
        )
        # A saved hint the live list no longer offers stays selectable, so the
        # form never rejects the user's existing configuration on save.
        known_codes = {option["value"] for option in extra_language_options}
        for code in saved_extra_languages:
            if code not in known_codes:
                known_codes.add(code)
                extra_language_options.append(
                    SelectOptionDict(value=code, label=code)
                )

        schema_fields: dict[vol.Marker, Any] = {
            vol.Optional(
                CONF_STT_MODEL,
                default=opts.get(CONF_STT_MODEL, DEFAULT_STT_MODEL),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=stt_model_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional(
                CONF_STT_ASYNC_MODEL,
                default=opts.get(CONF_STT_ASYNC_MODEL, DEFAULT_STT_ASYNC_MODEL),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=stt_async_model_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_STT_EXTRA_LANGUAGES,
                default=saved_extra_languages,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=extra_language_options,
                    mode=SelectSelectorMode.DROPDOWN,
                    multiple=True,
                )
            ),
            vol.Optional(
                CONF_STT_LANGUAGE_IDENTIFICATION,
                default=opts.get(
                    CONF_STT_LANGUAGE_IDENTIFICATION,
                    DEFAULT_STT_LANGUAGE_IDENTIFICATION,
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_MAX_ENDPOINT_DELAY_MS,
                default=opts.get(
                    CONF_MAX_ENDPOINT_DELAY_MS, DEFAULT_MAX_ENDPOINT_DELAY_MS
                ),
            ): _number_box(MAX_ENDPOINT_DELAY),
            vol.Optional(
                CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
                default=opts.get(
                    CONF_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
                    DEFAULT_ENDPOINT_LATENCY_ADJUSTMENT_LEVEL,
                ),
            ): _number_box(ENDPOINT_LATENCY_LEVEL),
            vol.Optional(
                CONF_STT_SONIOX_ENDS_TURN,
                default=opts.get(
                    CONF_STT_SONIOX_ENDS_TURN, DEFAULT_STT_SONIOX_ENDS_TURN
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_STT_MAX_COMMAND_SECONDS,
                default=opts.get(
                    CONF_STT_MAX_COMMAND_SECONDS, DEFAULT_STT_MAX_COMMAND_SECONDS
                ),
            ): _number_box(MAX_COMMAND_SECONDS),
            vol.Optional(
                CONF_STT_WAKE_WORD_GUARD,
                default=opts.get(
                    CONF_STT_WAKE_WORD_GUARD, DEFAULT_STT_WAKE_WORD_GUARD
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_STT_HOME_CONTEXT,
                default=opts.get(
                    CONF_STT_HOME_CONTEXT, DEFAULT_STT_HOME_CONTEXT
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_STT_MQTT_LIVE_WORDS,
                default=opts.get(
                    CONF_STT_MQTT_LIVE_WORDS, DEFAULT_STT_MQTT_LIVE_WORDS
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_STT_MQTT_SATELLITES,
                default=list(
                    opts.get(CONF_STT_MQTT_SATELLITES, DEFAULT_STT_MQTT_SATELLITES)
                ),
            ): EntitySelector(
                EntitySelectorConfig(domain="assist_satellite", multiple=True)
            ),
            vol.Optional(
                CONF_STT_MQTT_TOPIC,
                default=opts.get(CONF_STT_MQTT_TOPIC, DEFAULT_STT_MQTT_TOPIC),
            ): TextSelector(),
            vol.Optional(
                CONF_TTS_MODEL,
                default=opts.get(CONF_TTS_MODEL, DEFAULT_TTS_MODEL),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=tts_model_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional(
                CONF_TTS_VOICE,
                default=opts.get(CONF_TTS_VOICE, DEFAULT_TTS_VOICE),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=voice_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional(
                CONF_TTS_LANGUAGE,
                default=opts.get(CONF_TTS_LANGUAGE, DEFAULT_TTS_LANGUAGE),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=lang_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional(
                CONF_TTS_AUDIO_FORMAT,
                default=opts.get(CONF_TTS_AUDIO_FORMAT, DEFAULT_TTS_AUDIO_FORMAT),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=format_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional(
                CONF_TTS_SAMPLE_RATE,
                default=str(
                    opts.get(CONF_TTS_SAMPLE_RATE, DEFAULT_TTS_SAMPLE_RATE)
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=sample_rate_options, mode=SelectSelectorMode.DROPDOWN
                )
            ),
        }

        # Expose the speed slider and the shorter pauses only for models that
        # support them; the model comes from the fresh fetch in async_step_init.
        model = self._catalog_model
        if model is not None and model.supports_speed_adjustment:
            schema_fields[vol.Optional(
                CONF_TTS_SPEED,
                default=opts.get(CONF_TTS_SPEED, DEFAULT_TTS_SPEED),
            )] = NumberSelector(
                NumberSelectorConfig(
                    min=model.speed_min,
                    max=model.speed_max,
                    step=0.05,
                    mode=NumberSelectorMode.SLIDER,
                )
            )
        if model is not None and model.supports_silence_reduction:
            schema_fields[vol.Optional(
                CONF_TTS_REDUCE_SILENCE,
                default=opts.get(
                    CONF_TTS_REDUCE_SILENCE, DEFAULT_TTS_REDUCE_SILENCE
                ),
            )] = BooleanSelector()
        # The reply timings close the speech fields; their voice devices are
        # the ones chosen for the live words.
        schema_fields[vol.Optional(
            CONF_TTS_MQTT_REPLY_TIMINGS,
            default=opts.get(
                CONF_TTS_MQTT_REPLY_TIMINGS, DEFAULT_TTS_MQTT_REPLY_TIMINGS
            ),
        )] = BooleanSelector()
        schema_fields[vol.Optional(
            CONF_TTS_MQTT_REPLY_TOPIC,
            default=opts.get(
                CONF_TTS_MQTT_REPLY_TOPIC, DEFAULT_TTS_MQTT_REPLY_TOPIC
            ),
        )] = TextSelector()
        schema_fields[vol.Optional(
            CONF_ENDPOINT_SENSITIVITY,
            default=opts.get(
                CONF_ENDPOINT_SENSITIVITY, DEFAULT_ENDPOINT_SENSITIVITY
            ),
        )] = _number_box(ENDPOINT_SENSITIVITY)

        return vol.Schema(schema_fields)
