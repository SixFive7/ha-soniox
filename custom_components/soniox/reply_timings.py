"""Reply timings: when each character of a spoken reply sounds, over MQTT.

A display beside a voice satellite can follow a reply while it plays, word by
word, without a Soniox session of its own. Soniox tells, for each stream of
synthesis, when each character starts and ends in that stream's audio
(``return_timestamps``, asked only of the models known to accept it). One reply
can take several streams, whose audio is joined into the one audio of the reply
(audio_join.py), so the times are put on one clock per reply: 0 is the first
sample of the reply's audio, and a stream begins where the audio of the streams
before it ends. That length is counted from the audio itself: from its MPEG
frame headers for mp3 (an ID3 tag is not audio, nor is a Xing or Info frame
that opens the reply), from its bytes for pcm_s16le and wav (16-bit samples at
the rate the wav header names; the header is not audio). Any other format
publishes nothing.

Each reply publishes on one topic, as JSON:

    {"type": "start", "id": "3f9c2a1b", "seq": 0,
     "entity_id": "tts.soniox_text_to_speech",
     "satellite": "assist_satellite.example", "language": "nl",
     "voice": "Dominic", "format": "mp3"}
    {"type": "times", "id": "3f9c2a1b", "seq": 1, "from": 0, "chars": "Goed",
     "start": [0.111, 0.141, 0.196, 0.226], "end": [0.141, 0.171, 0.226, 0.256]}
    {"type": "end", "id": "3f9c2a1b", "seq": 9, "complete": true,
     "reason": "finished", "audio": 4.152, "streams": 1, "chars": 67}

``satellite`` is the Assist satellite whose pipeline run the reply answers, or
null when Home Assistant does not show one (origin.py). A ``times`` message
carries the characters that follow the ones sent before, as Soniox spells them
(it does not expand numbers): ``from`` is the index of its first character in
the reply, and ``start`` and ``end`` hold one time per character (Unicode code
point) of ``chars``, in seconds on the reply's clock, rounded to the
millisecond. Starts never go back; two characters may share one. A times
message goes out at most every 100 ms; what arrives inside that window goes out
with the next one.

One ``end`` follows the ``start`` when the reply ends, whatever ended it, and,
as far as MQTT still works then, when the entry is unloaded or Home Assistant
stops. Any message can be lost on the way (QoS 0), so a receiver must not wait
for the end. ``audio`` is the length in seconds of the reply's audio as far as
it was counted, up to and with the stream that played when the reply ended,
``streams`` the number of Soniox streams that sounded, and ``chars`` the number
of characters published. ``complete`` is true only when all of the reply's
text sounded and every time could be put on the clock; else ``reason`` says
what went wrong, in fixed words, never with text of the reply, of Soniox or of
an error. When the clock itself can no longer be trusted (audio that cannot be
counted, times that go back, or times past the end of their audio), no further
times go out and the end follows at once.

The messages go through Home Assistant's own MQTT integration with QoS 0 and
without the retain flag; without a set-up MQTT integration nothing is
published. They carry text only, never audio. One background task per reply
publishes them, and nothing here may raise into the synthesis, so a slow or
failing broker or a strange frame never delays or fails the reply.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# At most one times message per this many seconds.
TIMES_INTERVAL = 0.1

# The formats whose length can be counted from the audio.
TIMED_FORMATS = frozenset({"mp3", "wav", "pcm_s16le"})

# The Soniox models known to give the times (tried with tts-rt-v2). Another
# model might refuse a request that asks for them, so it is not asked.
TIMED_MODELS = frozenset({"tts-rt-v2"})

# How far a fully spoken stream's last character may end past the end of its
# audio before the count is not trusted. A frame missed in the count is 24 ms
# or more; the margin keeps rounding by Soniox from counting as one.
PAST_THE_AUDIO = 0.25

# A wav header longer than this does not end (the joiner's limit as well).
_MAX_WAV_HEADER = 1 << 20

# MPEG Layer III bit rates in kbit/s by bitrate index (0 = free, unsupported),
# for MPEG-1 and for MPEG-2 and 2.5.
_MP3_BITRATES = {
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
# Sample rates by the version bits (3 = MPEG-1, 2 = MPEG-2, 0 = MPEG-2.5).
_MP3_RATES = {
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}


class Uncountable(Exception):
    """The audio does not have the layout its format promises."""


class AudioLength:
    """The length of one stream's audio, counted chunk by chunk."""

    samples = 0
    rate = 0
    # The samples of a frame that opens the stream and only describes the file
    # (mp3: Xing, Info or VBRI); None while that is not known yet.
    info_samples: int | None = 0

    def feed(self, data: bytes) -> None:
        """Count the next bytes of the stream."""
        raise NotImplementedError

    def close(self) -> None:
        """The stream ended: raise Uncountable when it ended inside a unit."""

    @property
    def seconds(self) -> float:
        """The length counted so far, without such a frame."""
        return self.samples / self.rate if self.rate else 0.0

    @property
    def info_seconds(self) -> float:
        """The length of such a frame."""
        return (self.info_samples or 0) / self.rate if self.rate else 0.0


class Mp3Length(AudioLength):
    """Count MPEG Layer III frames, skipping an ID3 tag.

    A frame header tells the frame's length in bytes and its number of samples,
    so only the four header bytes of each frame are read; the rest is passed by.
    Bytes left at the end of a chunk wait for the next one, and a frame counts
    once all of it has come. A Xing, Info or VBRI frame that opens the stream
    is counted apart: a decoder does not play it at the start of a file, but
    does in the middle, where the joined audio of a later stream has it
    (audio_join.py drops only that stream's ID3 tag).
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        # Bytes of the current tag or frame still to pass.
        self._skip = 0
        self._tag_checked = False
        # The samples of the frame being passed: they count once it is whole.
        self._frame_samples = 0
        self.info_samples: int | None = None
        self.frames = 0

    def feed(self, data: bytes) -> None:
        self._buf += data
        while True:
            if self._skip:
                passed = min(self._skip, len(self._buf))
                del self._buf[:passed]
                self._skip -= passed
                if self._skip:
                    return
                if self._frame_samples:  # a stream can stop inside a frame
                    self.samples += self._frame_samples
                    self.frames += 1
                    self._frame_samples = 0
            if not self._tag_checked:
                if len(self._buf) < 10:
                    if b"ID3".startswith(bytes(self._buf[:3])):
                        return  # maybe a tag; wait for its header
                    self._tag_checked = True
                    continue
                self._tag_checked = True
                if self._buf[:3] == b"ID3":
                    b = self._buf
                    size = (
                        ((b[6] & 0x7F) << 21)
                        | ((b[7] & 0x7F) << 14)
                        | ((b[8] & 0x7F) << 7)
                        | (b[9] & 0x7F)
                    )
                    self._skip = 10 + size + (10 if b[5] & 0x10 else 0)
                continue
            if len(self._buf) < 4:
                return
            length, samples, rate, header = self._frame(bytes(self._buf[:4]))
            if self.rate and rate != self.rate:
                raise Uncountable("the sample rate changes within a stream")
            if self.info_samples is None:
                if len(self._buf) < length:
                    return  # the first frame is checked whole
                if self._is_info_frame(bytes(self._buf[:length]), header):
                    self.info_samples, samples = samples, 0
                else:
                    self.info_samples = 0
            self.rate = rate
            self._frame_samples = samples
            self._skip = length

    def close(self) -> None:
        if self.info_samples is None:
            self.info_samples = 0  # not a single whole frame
        if self._skip or self._buf:
            raise Uncountable("the audio ends inside an MPEG frame")

    @staticmethod
    def _frame(head: bytes) -> tuple[int, int, int, int]:
        """Return length, samples, rate and the header of the frame at head."""
        header = int.from_bytes(head, "big")
        version = (header >> 19) & 3
        layer = (header >> 17) & 3
        bitrate_index = (header >> 12) & 0xF
        rate_index = (header >> 10) & 3
        if (
            header >> 21 != 0x7FF
            or version == 1
            or layer != 1
            or bitrate_index in (0, 15)
            or rate_index == 3
        ):
            raise Uncountable("no MPEG Layer III frame where one should start")
        mpeg1 = version == 3
        bitrate = _MP3_BITRATES[mpeg1][bitrate_index] * 1000
        rate = _MP3_RATES[version][rate_index]
        padding = (header >> 9) & 1
        length = (144 if mpeg1 else 72) * bitrate // rate + padding
        return length, 1152 if mpeg1 else 576, rate, header

    @staticmethod
    def _is_info_frame(frame: bytes, header: int) -> bool:
        """Return True for a Xing/Info or VBRI frame (no audio of its own).

        The Xing/Info tag follows the side information (and a CRC, when the
        frame has one); a VBRI tag stands 32 bytes after the header.
        """
        mpeg1 = (header >> 19) & 3 == 3
        mono = (header >> 6) & 3 == 3
        crc = 0 if header & 0x10000 else 2
        at = 4 + crc + ((17 if mono else 32) if mpeg1 else (9 if mono else 17))
        return frame[at : at + 4] in (b"Xing", b"Info") or frame[36:40] == b"VBRI"


class PcmLength(AudioLength):
    """Count 16-bit samples of one channel at a known rate."""

    def __init__(self, rate: int, channels: int = 1) -> None:
        self.rate = rate
        self._block = 2 * channels
        self._bytes = 0

    def feed(self, data: bytes) -> None:
        self._bytes += len(data)
        self.samples = self._bytes // self._block

    def close(self) -> None:
        if self._bytes % self._block:
            raise Uncountable("the audio ends inside a sample")


class WavLength(AudioLength):
    """Count wav audio: the header names the layout, the bytes after it count.

    Everything after the header plays as audio, whatever size the header gives
    its data (a stream does not know its own length). A stream that does not
    start with a RIFF header is taken for raw samples of the requested rate,
    as the joiner passes it on (audio_join.py).
    """

    def __init__(self, rate: int) -> None:
        self._requested = rate
        self._buf = bytearray()
        self._pcm: PcmLength | None = None

    def feed(self, data: bytes) -> None:
        if self._pcm is None:
            self._buf += data
            if not self._header():
                return
            data, self._buf = bytes(self._buf), bytearray()
        assert self._pcm is not None
        self._pcm.feed(data)
        self.samples, self.rate = self._pcm.samples, self._pcm.rate

    def close(self) -> None:
        if self._pcm is None:
            if self._buf:
                raise Uncountable("the audio ends inside its wav header")
            return
        self._pcm.close()

    def _header(self) -> bool:
        """Read the header when it is all there; leave the data in _buf."""
        buf = bytes(self._buf)
        if len(buf) > _MAX_WAV_HEADER:
            raise Uncountable("a wav header that does not end")
        if len(buf) < 4 and b"RIFF".startswith(buf):
            return False
        if not buf.startswith(b"RIFF"):
            self._pcm = PcmLength(self._requested)
            return True
        if len(buf) < 12:
            return False
        if buf[8:12] != b"WAVE":
            raise Uncountable("a RIFF header that is no wav")
        pos, layout = 12, None
        while True:
            if len(buf) < pos + 8:
                return False
            name = buf[pos : pos + 4]
            size = int.from_bytes(buf[pos + 4 : pos + 8], "little")
            if name == b"data":
                break
            if len(buf) < pos + 8 + size:
                return False
            if name == b"fmt " and size >= 16:
                layout = buf[pos + 8 : pos + 24]
            pos += 8 + size + (size & 1)
        if layout is None:
            raise Uncountable("a wav header without its format")
        code = int.from_bytes(layout[0:2], "little")
        channels = int.from_bytes(layout[2:4], "little")
        rate = int.from_bytes(layout[4:8], "little")
        bits = int.from_bytes(layout[14:16], "little")
        if code not in (1, 0xFFFE) or bits != 16 or not channels or not rate:
            raise Uncountable("wav audio that is not 16-bit PCM")
        self._pcm = PcmLength(rate, channels)
        del self._buf[: pos + 8]
        return True


def audio_length(audio_format: str, sample_rate: int) -> AudioLength:
    """Return the counter for a stream of this format (one of TIMED_FORMATS)."""
    if audio_format == "mp3":
        return Mp3Length()
    if audio_format == "wav":
        return WavLength(sample_rate)
    return PcmLength(sample_rate)


class StreamTimes:
    """One Soniox stream of a reply: its audio length and its character times.

    The pool calls these from its receive loop and its pump; they never raise.
    """

    def __init__(self, reply: ReplyTimings, length: AudioLength) -> None:
        self._reply = reply
        self.length = length
        self.had_audio = False
        self.finished = False
        # True: all its text sounded. False: some did not. None: Soniox retired
        # it before any audio, and its text may yet go to a new stream.
        self.spoken: bool | None = None
        self.failed = False
        self.chars: list[str] = []
        self.starts: list[float] = []
        self.ends: list[float] = []
        # How many of the characters above are on the reply's clock already.
        self.released = 0

    def timestamps(self, timestamps: Any) -> None:
        """Note a ``timestamps`` object of one of this stream's frames."""
        self._reply.guarded(self._timestamps, timestamps)

    def audio(self, data: bytes) -> None:
        """Count audio bytes of this stream."""
        self._reply.guarded(self._audio, data)

    def finish(self, *, spoken: bool | None, failed: bool = False) -> None:
        """The stream ended; see ``spoken``. Failed: the reply stops here."""
        self._reply.guarded(self._finish, spoken, failed)

    def replayed(self) -> None:
        """This stream's text went to a new stream, which speaks it instead."""
        self._reply.guarded(self._replayed)

    def _timestamps(self, timestamps: Any) -> None:
        if self.finished:
            return
        # An empty object, or one without these lists, holds no times.
        chars = timestamps.get("characters") or []
        starts = timestamps.get("character_start_times_seconds") or []
        ends = timestamps.get("character_end_times_seconds") or []
        if not len(chars) == len(starts) == len(ends):
            raise Uncountable("timestamps with lists of different lengths")
        # One time per character of the published text, so a reader can count.
        # Half of a UTF-16 surrogate pair is no character, nor can it go out
        # as UTF-8.
        if any(
            not isinstance(char, str) or len(char) != 1 or "\ud800" <= char <= "\udfff"
            for char in chars
        ):
            raise Uncountable("a timestamp that is not for one character")
        self.chars += chars
        self.starts += [float(start) for start in starts]
        self.ends += [float(end) for end in ends]
        self._reply.release()

    def _audio(self, data: bytes) -> None:
        if self.finished or not data:
            return
        self.had_audio = True
        self.length.feed(data)
        self._reply.release()

    def _finish(self, spoken: bool | None, failed: bool) -> None:
        if self.finished:
            return
        self.finished = True
        self.spoken = spoken
        self.failed = failed
        try:
            self.length.close()
        except Uncountable:
            # A failed stream can stop anywhere, also inside a frame: its
            # audio counts as far as it is whole, and the end says it failed.
            if not failed:
                raise
        self._reply.release()

    def _replayed(self) -> None:
        if self.spoken is None:
            self.spoken = True
        self._reply.release()


class ReplyTimings:
    """Publish one reply's character times on its clock: start, times, end."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        topic: str,
        entity_id: str | None,
        satellite: str | None,
        options: Mapping[str, Any],
    ) -> None:
        self._hass = hass
        self._topic = topic
        self._id = secrets.token_hex(4)
        self._seq = 0
        self._format = str(options.get("audio_format", ""))
        self._rate = int(options.get("sample_rate") or 0)
        self._start = {
            "entity_id": entity_id,
            "satellite": satellite,
            "language": options.get("language", ""),
            "voice": options.get("voice", ""),
            "format": self._format,
        }
        self._streams: list[StreamTimes] = []
        # The first stream whose times are not all on the clock, and where it
        # begins on the clock: the length of the streams before it.
        self._head = 0
        self._offset = 0.0
        self._sounded = 0
        self._chars = 0
        self._last_start = 0.0
        # The first thing that went wrong, and whether the clock still holds.
        self._problem: str | None = None
        self._stopped = False
        # True when the reply's audio stopped with a failed stream.
        self._cut = False
        self._pending_from = 0
        self._pending: tuple[list[str], list[float], list[float]] = ([], [], [])
        self._end: dict[str, Any] | None = None
        self._end_sent = False
        self._changed = asyncio.Event()
        self._failed = False
        # Unloading the entry cancels it; the reply never awaits it.
        entry.async_create_background_task(
            hass, self._publish_all(), f"Soniox reply timings {self._id}"
        )

    def stream(self) -> StreamTimes:
        """Add the reply's next stream; streams count in the order they open."""
        times = StreamTimes(self, audio_length(self._format, self._rate))
        self._streams.append(times)
        return times

    def end(self, reason: str | None) -> None:
        """Close the reply's messages; None: the reply ended as it should."""
        self.guarded(self._close, reason)

    def guarded(self, action: Callable[..., None], *args: Any) -> None:
        """Run a step; whatever goes wrong ends the times, never the reply."""
        if self._end is not None:
            return
        try:
            action(*args)
        except Uncountable as err:
            self._stop(str(err))  # always fixed words (see the raises)
        except Exception as err:  # noqa: BLE001 — the reply must go on
            # The text of an error can quote a frame: it goes to the log only.
            _LOGGER.debug("Soniox reply timings stopped: %r", err)
            self._stop("error")

    def release(self) -> None:
        """Put the times on the clock that can go there now.

        A stream's times can go once every stream before it has ended, so that
        its place on the clock is known, and once it has sounded: a stream that
        Soniox retires before any audio is spoken again by a new stream.
        """
        while not self._stopped and self._head < len(self._streams):
            stream = self._streams[self._head]
            if (
                stream.had_audio
                and stream.length.info_samples is not None
                and stream.released < len(stream.chars)
            ):
                self._put_on_clock(stream)
                if self._stopped:
                    return
            if not stream.finished:
                return
            if (
                stream.spoken
                and stream.ends
                and max(stream.ends) > stream.length.seconds + PAST_THE_AUDIO
            ):
                self._stop("times past the end of their audio")
                return
            self._offset += self._lead_in(stream) + stream.length.seconds
            if stream.had_audio:
                self._sounded += 1
            elif stream.chars:
                _LOGGER.debug(
                    "Soniox reply timings: %d characters of a stream without audio"
                    " left out",
                    len(stream.chars),
                )
            self._head += 1
            if stream.failed:
                # The reply's audio stops after this stream (pool.consume).
                self._note("a stream failed")
                self._stopped = self._cut = True
                return

    def _lead_in(self, stream: StreamTimes) -> float:
        """Audio before the stream's own time 0 in the joined audio.

        A Xing/Info frame that opens the reply is no audio, but one that opens
        a later stream plays as a frame there (Mp3Length).
        """
        return stream.length.info_seconds if self._sounded else 0.0

    def _put_on_clock(self, stream: StreamTimes) -> None:
        chars, starts, ends = self._pending
        if not chars:
            self._pending_from = self._chars
        begin = self._offset + self._lead_in(stream)
        for index in range(stream.released, len(stream.chars)):
            start = round(begin + stream.starts[index], 3)
            end = round(begin + stream.ends[index], 3)
            if start < self._last_start or end < start:
                self._stop("times that go back")
                return
            self._last_start = start
            chars.append(stream.chars[index])
            starts.append(start)
            ends.append(end)
            self._chars += 1
            stream.released = index + 1
        self._changed.set()

    def _note(self, problem: str) -> None:
        if self._problem is None:
            self._problem = problem

    def _stop(self, problem: str) -> None:
        """The clock no longer holds: no more times, the end goes out now."""
        self._note(problem)
        self._stopped = True
        self._close(problem)

    def _close(self, reason: str | None) -> None:
        if self._end is not None:
            return
        if reason is not None:
            self._note(reason)
        self.release()
        if not self._stopped:
            for stream in self._streams:
                if not stream.finished or stream.spoken is not True:
                    self._note("part of the reply did not sound")
                    break
        audio, streams = self._offset, self._sounded
        if not self._cut and self._head < len(self._streams):
            # A reply that ends early ends in the stream that was playing, which
            # sounded as far as its audio was counted.
            playing = self._streams[self._head]
            if playing.had_audio:
                audio += self._lead_in(playing) + playing.length.seconds
                streams += 1
        self._end = {
            "complete": self._problem is None,
            "reason": self._problem or "finished",
            "audio": round(audio, 3),
            "streams": streams,
            "chars": self._chars,
        }
        self._changed.set()

    def _take_pending(self) -> dict[str, Any]:
        chars, starts, ends = self._pending
        self._pending = ([], [], [])
        return {
            "from": self._pending_from,
            "chars": "".join(chars),
            "start": starts,
            "end": ends,
        }

    async def _publish_all(self) -> None:
        """Publish start, the times as the interval allows, then end."""
        try:
            await self._publish_in_turn()
        except asyncio.CancelledError:
            self._publish_rest_unawaited()
            raise

    async def _publish_in_turn(self) -> None:
        loop = asyncio.get_running_loop()
        await self._publish("start", self._start)
        next_times_at = 0.0
        while True:
            await self._changed.wait()
            self._changed.clear()
            if self._pending[0]:
                wait = next_times_at - loop.time()
                if wait > 0:
                    # What arrives meanwhile goes out with these.
                    await asyncio.sleep(wait)
                next_times_at = loop.time() + TIMES_INTERVAL
                await self._publish("times", self._take_pending())
                if self._pending[0]:
                    self._changed.set()
                    continue
            if self._end is not None:
                self._end_sent = True
                await self._publish("end", self._end)
                return

    def _publish_rest_unawaited(self) -> None:
        """Unloading the entry or stopping Home Assistant cancelled the publishing.

        Best effort, since MQTT may stop first: the rest goes out from a task
        that nobody waits for, so that it can neither hold up nor fail the
        unload.
        """
        if self._seq == 0 or self._end_sent:
            return  # not even the start went out, or the end did
        try:
            self.guarded(self._close, "unloaded")
            if (end := self._end) is not None:
                self._end_sent = True
                self._hass.async_create_background_task(
                    self._publish_rest(end), f"Soniox reply timings {self._id} end"
                )
        except Exception as err:  # noqa: BLE001 — never into the unload
            _LOGGER.debug("Soniox reply timings: no end after the unload: %s", err)

    async def _publish_rest(self, end: dict[str, Any]) -> None:
        if self._pending[0]:
            await self._publish("times", self._take_pending())
        await self._publish("end", end)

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
        except Exception as err:  # noqa: BLE001 — the timings must never break TTS
            if not self._failed:
                self._failed = True
                _LOGGER.debug(
                    "Soniox reply timings not published on %s: %s", self._topic, err
                )
