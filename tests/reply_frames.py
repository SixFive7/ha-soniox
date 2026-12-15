"""Soniox TTS frames with character times, and audio to go with them.

The frames of fixtures/reply_timings_probe.json came from Soniox for a made-up
sentence; the audio of each frame is given there by its size, and built here.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

PROBE: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "reply_timings_probe.json").read_text(
        encoding="utf-8"
    )
)
TEXT: str = PROBE["text"]
STARTS = [
    start
    for frame in PROBE["frames"]
    for start in frame.get("timestamps", {}).get("character_start_times_seconds", [])
]
ENDS = [
    end
    for frame in PROBE["frames"]
    for end in frame.get("timestamps", {}).get("character_end_times_seconds", [])
]

# MPEG-2 Layer III, 128 kbit/s, 24000 Hz, mono, no CRC: 384 bytes, 24 ms.
FRAME_HEADER = bytes.fromhex(PROBE["audio"]["frame_header"])
FRAME_BYTES: int = PROBE["audio"]["frame_bytes"]
FRAME_SECONDS = 0.024
# An ID3v2.4 tag of 44 bytes: its header, then 34 bytes of padding.
ID3_TAG = b"ID3\x04\x00\x00\x00\x00\x00\x22" + bytes(34)


def mp3_frames(
    count: int, header: bytes = FRAME_HEADER, size: int = FRAME_BYTES
) -> bytes:
    """Return count MPEG frames with this header, filled with zeros."""
    return (header + bytes(size - len(header))) * count


def probe_audio() -> bytes:
    """Return audio with the layout of the probe's: a tag and 173 frames."""
    return ID3_TAG + mp3_frames(PROBE["audio"]["frames"])


def wav_header(
    rate: int,
    data_size: int = 0xFFFFFFFF,
    *,
    channels: int = 1,
    bits: int = 16,
    code: int = 1,
    extra: bytes = b"",
) -> bytes:
    """Return a RIFF/WAVE header up to the samples; extra chunks go before data."""
    block = channels * bits // 8
    fmt = (
        code.to_bytes(2, "little")
        + channels.to_bytes(2, "little")
        + rate.to_bytes(4, "little")
        + (rate * block).to_bytes(4, "little")
        + block.to_bytes(2, "little")
        + bits.to_bytes(2, "little")
    )
    body = b"WAVE" + b"fmt " + len(fmt).to_bytes(4, "little") + fmt + extra
    body += b"data" + data_size.to_bytes(4, "little")
    size = 0xFFFFFFFF if data_size == 0xFFFFFFFF else len(body) + data_size
    return b"RIFF" + size.to_bytes(4, "little") + body


def b64(data: bytes) -> str:
    """Return audio as Soniox sends it."""
    return base64.b64encode(data).decode()


def probe_frames(stream_id: str | None = None) -> list[dict[str, Any]]:
    """Return the probe's frames, each with audio of its size from probe_audio()."""
    audio = probe_audio()
    frames, pos = [], 0
    for frame in PROBE["frames"]:
        out = {
            key: value
            for key, value in frame.items()
            if key not in ("ms", "audio_bytes")
        }
        if size := frame.get("audio_bytes"):
            out["audio"] = b64(audio[pos : pos + size])
            pos += size
        if stream_id is not None:
            out["stream_id"] = stream_id
        frames.append(out)
    assert pos == len(audio)
    return frames


def times(chars: str, start: float, step: float = 0.05) -> dict[str, Any]:
    """Return Soniox's timestamps object for chars, one every step seconds."""
    return {
        "characters": list(chars),
        "character_start_times_seconds": [
            round(start + index * step, 3) for index in range(len(chars))
        ],
        "character_end_times_seconds": [
            round(start + (index + 1) * step, 3) for index in range(len(chars))
        ],
    }


@contextlib.contextmanager
def mqtt_messages(hass) -> Iterator[list[SimpleNamespace]]:
    """Set MQTT up as far as the integration looks; collect what it publishes."""
    messages: list[SimpleNamespace] = []

    async def publish(hass, topic, payload, *args, **kwargs) -> None:
        messages.append(
            SimpleNamespace(
                topic=topic,
                # Home Assistant's MQTT client sends a str payload as UTF-8.
                payload=json.loads(payload.encode("utf-8")),
                qos=kwargs.get("qos"),
                retain=kwargs.get("retain"),
                at=asyncio.get_running_loop().time(),
            )
        )

    with patch("homeassistant.components.mqtt.async_publish", new=publish):
        hass.config.components.add("mqtt")
        yield messages


def of_type(messages, kind: str) -> list[dict[str, Any]]:
    """Return the payloads of one type."""
    return [message.payload for message in messages if message.payload["type"] == kind]


def joined(messages) -> tuple[str, list[float], list[float]]:
    """Return the characters, starts and ends of all times messages, in order."""
    chars, starts, ends = "", [], []
    for payload in of_type(messages, "times"):
        assert payload["from"] == len(chars)
        assert len(payload["chars"]) == len(payload["start"]) == len(payload["end"])
        chars += payload["chars"]
        starts += payload["start"]
        ends += payload["end"]
    return chars, starts, ends
