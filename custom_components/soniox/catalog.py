"""Live Soniox TTS capability catalog (models and voices).

Fetches the platform's published TTS models and custom voices so the
integration can adapt its advertised options without hardcoding them.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from typing import Any, Final

import aiohttp

from homeassistant.exceptions import HomeAssistantError

from .const import SUPPORTED_LANGUAGES, SonioxEndpoints

DEFAULT_SPEED_MIN: Final = 0.7
DEFAULT_SPEED_MAX: Final = 1.3

# U+2014 em dash used to join voice label parts.
_EM_DASH: Final = "\u2014"
_CUSTOM_LABEL: Final = f" {_EM_DASH} custom"

# Soniox describes its own voices in one pattern: "A deep, mature male voice
# with a rich British accent, measured pacing, and a tone that feels ...".
_CHARACTER_RE: Final = re.compile(
    r"(?:an?\s+)?([a-z][a-z, -]*?)\s+(?:(?:male|female|neutral)\s+)?voice\b",
    re.IGNORECASE,
)
_ACCENT_RE: Final = re.compile(r"\b([A-Z][a-z]+(?:[ -][A-Z][a-z]+)*) accent\b")
_NO_CHARACTER: Final = frozenset({"a", "an", "male", "female", "neutral"})
# A longer list of words is no character in a few words any more.
_MAX_CHARACTER_WORDS: Final = 3


@dataclass(frozen=True)
class CatalogVoice:
    """A single TTS voice (built-in or custom)."""

    voice_id: str
    label: str  # "Name — gender" | bare name
    gender: str = ""
    accent: str = ""  # Soniox's whole description of the voice
    custom: bool = False
    name: str = ""

    @property
    def traits(self) -> tuple[str, str]:
        """Return the accent and the character that the description names.

        Such as ("British", "deep, mature"); "" for what it does not name.
        """
        accent = _ACCENT_RE.search(self.accent)
        character = _CHARACTER_RE.match(self.accent)
        words = [
            word
            for part in (character[1].split(",") if character else ())
            if (word := part.strip()) and word.lower() not in _NO_CHARACTER
        ]
        if len(words) > _MAX_CHARACTER_WORDS:
            words = []
        return (accent[1] if accent else "", ", ".join(words))


@dataclass(frozen=True)
class CatalogModel:
    """A single TTS model and its supported voices."""

    model_id: str
    supports_speed_adjustment: bool = False
    speed_min: float = DEFAULT_SPEED_MIN
    speed_max: float = DEFAULT_SPEED_MAX
    voices: tuple[CatalogVoice, ...] = ()
    custom_voices: tuple[CatalogVoice, ...] = ()
    supports_silence_reduction: bool = False


@dataclass(frozen=True)
class SonioxCatalog:
    """The full TTS capability catalog keyed by model id."""

    models: dict[str, CatalogModel]


@dataclass(frozen=True)
class SttLanguage:
    """A language code and display name reported for an STT model."""

    code: str
    name: str


type SttLanguagesByModel = dict[str, tuple[SttLanguage, ...]]


def stt_languages_for_model(
    languages_by_model: SttLanguagesByModel, model: str
) -> tuple[SttLanguage, ...]:
    """Return a model's languages, or the curated list for an unknown model.

    A custom model id is absent from the live /v1/models payload; the curated
    list keeps the entity usable instead of advertising no languages.
    """
    languages = languages_by_model.get(model)
    if languages is not None:
        return languages
    return tuple(SttLanguage(code=code, name=code) for code in SUPPORTED_LANGUAGES)


class CatalogFetchError(HomeAssistantError):
    """Raised when the live catalog cannot be fetched."""


class CatalogAuthError(CatalogFetchError):
    """Raised when Soniox rejects the API key (HTTP 401)."""


def _is_number(value: Any) -> bool:
    """Return True for int/float values, treating bools as non-numeric."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _string_field(entry: dict[str, Any], key: str) -> str | None:
    """Return entry[key] when it is a non-empty string, else None."""
    value = entry.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _voice_label(name: str, gender: str) -> str:
    """Build a display label from the name and optional gender part."""
    if gender:
        return f"{name} {_EM_DASH} {gender}"
    return name


def _parse_voice(entry: Any) -> CatalogVoice | None:
    """Parse a single built-in voice entry, or None to skip it."""
    if not isinstance(entry, dict):
        return None
    voice_id = _string_field(entry, "id")
    if voice_id is None:
        return None
    gender = entry.get("gender", "")
    if not isinstance(gender, str):
        gender = ""
    accent = entry.get("description", "")
    if not isinstance(accent, str):
        accent = ""
    return CatalogVoice(
        voice_id=voice_id,
        label=_voice_label(voice_id, gender),
        gender=gender,
        accent=accent,
        name=voice_id,
    )


def _parse_model(entry: Any) -> CatalogModel | None:
    """Parse a single model entry, or None to skip it."""
    if not isinstance(entry, dict):
        return None
    model_id = _string_field(entry, "id")
    if model_id is None:
        return None

    supports_speed = entry.get("supports_speed_adjustment", False)
    if not isinstance(supports_speed, bool):
        supports_speed = False

    speed_min = DEFAULT_SPEED_MIN
    speed_max = DEFAULT_SPEED_MAX
    if _is_number(entry.get("speed_min")):
        speed_min = float(entry["speed_min"])
    if _is_number(entry.get("speed_max")):
        speed_max = float(entry["speed_max"])
    if speed_min > speed_max:
        speed_min, speed_max = speed_max, speed_min

    voices: tuple[CatalogVoice, ...] = ()
    raw_voices = entry.get("voices")
    if isinstance(raw_voices, list):
        voices = tuple(
            v for v in (_parse_voice(v) for v in raw_voices) if v is not None
        )

    return CatalogModel(
        model_id=model_id,
        supports_speed_adjustment=supports_speed,
        speed_min=speed_min,
        speed_max=speed_max,
        voices=voices,
        supports_silence_reduction=entry.get("supports_silence_reduction") is True,
    )


def parse_catalog(models_payload: Any, voices_payload: Any) -> SonioxCatalog:
    """Parse the /tts-models and /voices JSON payloads into a SonioxCatalog.

    Never raises: malformed input degrades to sensible defaults.
    """
    models: dict[str, CatalogModel] = {}

    if isinstance(models_payload, dict):
        raw_models = models_payload.get("models")
        if isinstance(raw_models, list):
            for entry in raw_models:
                model = _parse_model(entry)
                if model is not None:
                    models[model.model_id] = model

    # Collect custom voices ready per model, keyed by model id.
    custom_by_model: dict[str, list[CatalogVoice]] = {}

    if isinstance(voices_payload, dict):
        raw_voices = voices_payload.get("voices")
        if isinstance(raw_voices, list):
            for entry in raw_voices:
                if not isinstance(entry, dict):
                    continue
                if (voice_id := _string_field(entry, "id")) is None:
                    continue
                name = entry.get("name", "")
                if not isinstance(name, str) or not name:
                    name = voice_id
                label = f"{name}{_CUSTOM_LABEL}"
                voice = CatalogVoice(
                    voice_id=voice_id, label=label, custom=True, name=name
                )
                raw_ready = entry.get("models")
                if not isinstance(raw_ready, list):
                    continue  # not ready for any model; kept out of all tuples
                seen: set[str] = set()
                for ready in raw_ready:
                    if not isinstance(ready, dict):
                        continue
                    model = ready.get("model")
                    status = ready.get("status")
                    if not isinstance(model, str) or not model:
                        continue
                    if status != "ready":
                        continue
                    if model in seen:
                        continue
                    seen.add(model)
                    custom_by_model.setdefault(model, []).append(voice)

    for model_id, custom_voices in custom_by_model.items():
        if model_id in models:
            model = models[model_id]
            models[model_id] = replace(
                model, custom_voices=tuple(custom_voices)
            )

    return SonioxCatalog(models=models)


def parse_stt_languages(payload: Any) -> SttLanguagesByModel:
    """Parse the /v1/models JSON payload into per-model language tuples.

    Never raises: malformed input degrades to an empty mapping.
    """
    languages_by_model: SttLanguagesByModel = {}
    if not isinstance(payload, dict):
        return languages_by_model
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return languages_by_model

    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        model_id = _string_field(entry, "id")
        if model_id is None:
            continue
        raw_languages = entry.get("languages")
        if not isinstance(raw_languages, list):
            continue
        languages: list[SttLanguage] = []
        seen: set[str] = set()
        for raw_language in raw_languages:
            if not isinstance(raw_language, dict):
                continue
            code = _string_field(raw_language, "code")
            if code is None or code in seen:
                continue
            seen.add(code)
            languages.append(
                SttLanguage(
                    code=code,
                    name=_string_field(raw_language, "name") or code,
                )
            )
        languages_by_model[model_id] = tuple(languages)

    return languages_by_model


async def _async_get_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    timeout: aiohttp.ClientTimeout,
) -> Any:
    """GET a JSON document, raising CatalogFetchError on any failure."""
    try:
        resp = await session.get(url, headers=headers, timeout=timeout)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise CatalogFetchError(f"Soniox request failed: {err}") from err
    if resp.status == 401:
        raise CatalogAuthError("Soniox rejected the API key")
    if resp.status >= 400 or resp.status < 200:
        raise CatalogFetchError(f"Soniox returned HTTP {resp.status}")
    try:
        return await resp.json()
    except (ValueError, aiohttp.ClientError, TimeoutError) as err:
        raise CatalogFetchError("Soniox returned invalid JSON") from err


async def async_fetch_catalog(
    session: aiohttp.ClientSession,
    endpoints: SonioxEndpoints,
    api_key: str,
    *,
    timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=30),
) -> SonioxCatalog:
    """Fetch the live TTS catalog (models + custom voices) from Soniox."""
    headers = {"Authorization": f"Bearer {api_key}"}
    results = await asyncio.gather(
        _async_get_json(session, endpoints.tts_models_url, headers, timeout),
        _async_get_json(session, endpoints.voices_url, headers, timeout),
        return_exceptions=True,
    )
    # A rejected key must reach setup as CatalogAuthError even when the other
    # request failed differently, or the reauthentication flow never starts.
    for result in results:
        if isinstance(result, CatalogAuthError):
            raise result
    for result in results:
        if isinstance(result, BaseException):
            raise result
    models_payload, voices_payload = results
    if not isinstance(models_payload, dict):
        raise CatalogFetchError(
            "Soniox catalog models payload was not a JSON object"
        )
    if not isinstance(voices_payload, dict):
        raise CatalogFetchError(
            "Soniox catalog voices payload was not a JSON object"
        )
    return parse_catalog(models_payload, voices_payload)


async def async_fetch_stt_languages(
    session: aiohttp.ClientSession,
    endpoints: SonioxEndpoints,
    api_key: str,
    *,
    timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=30),
) -> SttLanguagesByModel:
    """Fetch the per-model STT languages from Soniox's /v1/models."""
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = await _async_get_json(
        session, endpoints.stt_models_url, headers, timeout
    )
    if not isinstance(payload, dict):
        raise CatalogFetchError(
            "Soniox models payload was not a JSON object"
        )
    return parse_stt_languages(payload)
