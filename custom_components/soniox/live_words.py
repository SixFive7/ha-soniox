"""Live words: what a realtime Soniox session hears, published over MQTT.

A display beside a voice satellite can show the words while the user speaks,
taken from the session Home Assistant already runs, so it needs no Soniox
session (and no Soniox key) of its own. Each realtime session publishes on one
topic, as JSON:

    {"type": "start", "id": "3f9c2a1b", "seq": 0,
     "entity_id": "stt.soniox_speech_to_text", "language": "nl"}
    {"type": "text", "id": "3f9c2a1b", "seq": 1,
     "text": "zet de lamp", "final": "zet de", "lang": "nl"}
    {"type": "end", "id": "3f9c2a1b", "seq": 4,
     "text": "zet de lamp aan", "reason": "endpoint detected"}

`text` is everything heard so far (Soniox's final and non-final tokens, joined
as the transcript is), `final` the part Soniox will not change, `lang` the
language Soniox identified last ("" without language identification). A text
message goes out at most every 100 ms; a change inside that window goes out
when the window ends. Every `start` is followed by one `end`, whatever ended
the session; it carries the transcript the session returns to Home Assistant
("" when there is none) and why the session ended. `seq` counts the session's
messages from 0; `id` is random per session.

The messages go through Home Assistant's own MQTT integration with QoS 0 and
without the retain flag, so no stale words stay on the broker; without a set-up
MQTT integration nothing is published. They carry text only, never audio. One
background task per session publishes them, so a slow or failing broker never
delays or fails the voice turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# At most one text message per this many seconds.
TEXT_INTERVAL = 0.1


def mqtt_is_set_up(hass: HomeAssistant) -> bool:
    """Return True when Home Assistant's MQTT integration is set up."""
    return "mqtt" in hass.config.components


class LiveWords:
    """Publish one realtime session's words: start, the current text, end."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        topic: str,
        entity_id: str | None,
        language: str | None,
    ) -> None:
        self._hass = hass
        self._topic = topic
        self._id = secrets.token_hex(4)
        self._seq = 0
        self._start = {"entity_id": entity_id, "language": language or ""}
        # The newest (text, final, lang) not yet published, and the last one
        # published: a newer text replaces one still waiting for its turn.
        self._pending: tuple[str, str, str] | None = None
        self._published: tuple[str, str, str] = ("", "", "")
        self._end: dict[str, Any] | None = None
        self._changed = asyncio.Event()
        self._ended = asyncio.Event()
        self._failed = False
        # Unloading the entry cancels it; the session never awaits it.
        entry.async_create_background_task(
            hass, self._publish_all(), f"Soniox live words {self._id}"
        )

    def update(self, final: str, partial: str, lang: str) -> None:
        """Note the session's text after a Soniox response."""
        if self._end is not None:
            return
        text = ((final + partial).strip(), final.strip(), lang)
        if text == (self._pending or self._published):
            return
        self._pending = text
        self._changed.set()

    def end(self, transcript: str | None, reason: str) -> None:
        """Close the session's messages; only the first call counts."""
        if self._end is not None:
            return
        self._end = {"text": transcript or "", "reason": reason}
        self._ended.set()
        self._changed.set()

    async def _publish_all(self) -> None:
        """Publish start, the texts as the interval allows, then end."""
        loop = asyncio.get_running_loop()
        await self._publish("start", self._start)
        next_text_at = 0.0
        while True:
            await self._changed.wait()
            self._changed.clear()
            wait = next_text_at - loop.time()
            if self._end is None and wait > 0:
                # Inside the interval: the newest text goes out when it ends,
                # unless the session ends first.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._ended.wait(), wait)
            if self._end is not None:
                await self._publish("end", self._end)
                return
            if self._pending is None:
                continue
            text, final, lang = self._published = self._pending
            self._pending = None
            next_text_at = loop.time() + TEXT_INTERVAL
            await self._publish("text", {"text": text, "final": final, "lang": lang})

    async def _publish(self, kind: str, fields: dict[str, Any]) -> None:
        message: dict[str, Any] = {"type": kind, "id": self._id, "seq": self._seq}
        message.update(fields)
        self._seq += 1
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            # Imported here: the caller checked that MQTT is set up, so the
            # module is loaded, and an install without MQTT never imports it.
            from homeassistant.components import mqtt

            await mqtt.async_publish(
                self._hass, self._topic, payload, qos=0, retain=False
            )
        except Exception as err:  # noqa: BLE001 — the words must never break STT
            if not self._failed:
                self._failed = True
                _LOGGER.debug(
                    "Soniox live words not published on %s: %s", self._topic, err
                )
