"""Shorter pauses between the words: Soniox's `reduce_silence`.

Soniox refuses the whole request when the model does not support it, so it is
sent only for a model that does. Driven through Home Assistant's own
text-to-speech API, which merges the saved setting into each request.
"""

from __future__ import annotations

import pytest
from homeassistant.components.tts import ATTR_PREFERRED_FORMAT, async_create_stream

from custom_components.soniox.const import (
    ATTR_REDUCE_SILENCE,
    CONF_TTS_MODEL,
    CONF_TTS_REDUCE_SILENCE,
)

from .helpers import load_entry, speech_entities, tts_url, until


async def _config(hass, mock_soniox_ws, options: dict) -> dict:
    """Speak one sentence; return the message that opened the stream."""
    _, _, tts = speech_entities(hass)
    ws = mock_soniox_ws([{"terminated": True}], url=tts_url())
    stream = async_create_stream(
        hass,
        engine=tts.entity_id,
        language="en",
        options={ATTR_PREFERRED_FORMAT: "flac", **options},
    )
    stream.async_set_message("Good morning.")
    await until(lambda: any(message.get("text_end") for message in ws.sent))
    await hass.async_block_till_done()
    return ws.sent[0]


@pytest.mark.parametrize(
    ("saved", "requested", "sent"),
    [
        ({}, {}, False),
        ({CONF_TTS_REDUCE_SILENCE: False}, {}, False),
        ({CONF_TTS_REDUCE_SILENCE: True}, {}, True),
        # The request itself decides, as it does for the voice and the speed.
        ({CONF_TTS_REDUCE_SILENCE: True}, {ATTR_REDUCE_SILENCE: False}, False),
        ({}, {ATTR_REDUCE_SILENCE: True}, True),
        # The address of a media source carries text.
        ({CONF_TTS_REDUCE_SILENCE: True}, {ATTR_REDUCE_SILENCE: "false"}, False),
        ({}, {ATTR_REDUCE_SILENCE: "true"}, True),
        ({}, {ATTR_REDUCE_SILENCE: "perhaps"}, False),
        ({}, {ATTR_REDUCE_SILENCE: None}, False),
    ],
)
async def test_shorter_pauses_are_asked_for(
    hass, mock_catalog, mock_soniox_ws, saved, requested, sent
):
    """As `true`, and left out otherwise: off is what Soniox does by itself."""
    await load_entry(hass, mock_catalog, saved)

    config = await _config(hass, mock_soniox_ws, requested)

    assert config.get("reduce_silence", "left out") == (True if sent else "left out")


@pytest.mark.parametrize("model", ["tts-rt-v1", "tts-rt-v9"])
async def test_shorter_pauses_are_never_asked_of_a_model_without_them(
    hass, mock_catalog, mock_soniox_ws, model
):
    """Neither for the saved setting nor for a request, nor without a list."""
    await load_entry(
        hass, mock_catalog, {CONF_TTS_MODEL: model, CONF_TTS_REDUCE_SILENCE: True}
    )
    _, _, tts = speech_entities(hass)

    assert ATTR_REDUCE_SILENCE not in tts.default_options
    assert "reduce_silence" not in await _config(hass, mock_soniox_ws, {})
    assert "reduce_silence" not in await _config(
        hass, mock_soniox_ws, {ATTR_REDUCE_SILENCE: True}
    )
