"""The reply's clock: audio lengths, character times, and their messages.

The audio of a stream is counted from its MPEG frame headers (mp3) or from its
bytes (wav, pcm_s16le), in chunks that may split anything anywhere. The times
of each stream go on the reply's clock once the streams before it have ended.
Whatever does not add up ends the times, never the reply.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import random
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.soniox.const import DOMAIN
from custom_components.soniox.reply_timings import (
    TIMES_INTERVAL,
    Mp3Length,
    PcmLength,
    ReplyTimings,
    StreamTimes,
    Uncountable,
    WavLength,
)

from .helpers import until
from .reply_frames import (
    ENDS,
    FRAME_SECONDS,
    ID3_TAG,
    PROBE,
    STARTS,
    TEXT,
    joined,
    mp3_frames,
    mqtt_messages,
    of_type,
    probe_audio,
    probe_frames,
    times,
    wav_header,
)

TOPIC = "soniox/reply"
OPTIONS = {
    "language": "nl",
    "voice": "Dominic",
    "audio_format": "mp3",
    "sample_rate": 24000,
}


def _chunks(data: bytes, sizes) -> list[bytes]:
    """Cut data into chunks of these sizes, the rest in the last one."""
    out, pos = [], 0
    for size in sizes:
        out.append(data[pos : pos + size])
        pos += size
    out.append(data[pos:])
    return [chunk for chunk in out if chunk]


def _count(length, chunks) -> None:
    for chunk in chunks:
        length.feed(chunk)
    length.close()


# -- mp3 -----------------------------------------------------------------------


def test_the_probe_audio_is_173_frames_of_24_ms():
    """As Soniox sent it: the tag and the frames in the chunks of the frames."""
    length = Mp3Length()
    sizes = [
        frame["audio_bytes"] for frame in PROBE["frames"] if "audio_bytes" in frame
    ]

    _count(length, _chunks(probe_audio(), sizes))

    assert length.frames == 173
    assert length.rate == 24000
    assert length.seconds == pytest.approx(4.152)


@pytest.mark.parametrize("seed", range(20))
def test_any_cut_of_the_chunks_counts_the_same(seed):
    """Every chunk of the probe was whole frames; anything else must count too."""
    audio = probe_audio()
    rng = random.Random(seed)
    sizes = [
        rng.choice([1, 2, 3, 5, 9, 10, 11, 383, 384, 385, 1000]) for _ in range(400)
    ]
    length = Mp3Length()

    _count(length, _chunks(audio, sizes))

    assert (length.frames, length.samples) == (173, 173 * 576)


def test_byte_by_byte():
    length = Mp3Length()
    _count(length, [bytes([byte]) for byte in probe_audio()])
    assert length.frames == 173


def test_audio_without_a_tag_and_with_a_bigger_one():
    """A continuation may come without a tag; a tag may have a footer."""
    footer_tag = b"ID3\x04\x00\x10\x00\x00\x01\x00" + bytes(128) + b"3DI" + bytes(7)
    for audio in (mp3_frames(5), footer_tag + mp3_frames(5)):
        length = Mp3Length()
        _count(length, _chunks(audio, [7, 3, 400]))
        assert length.frames == 5


def _info_frame() -> bytes:
    """A frame of Info tag, after the side information of MPEG-2 mono."""
    info = bytearray(mp3_frames(1))
    info[4 + 9 : 4 + 9 + 4] = b"Info"
    return bytes(info)


def test_an_info_frame_is_counted_apart():
    """A Xing/Info frame describes the file; whether it plays depends on where
    the stream goes in the reply's audio."""
    length = Mp3Length()
    length.feed(ID3_TAG + _info_frame()[:100])
    assert length.info_samples is None  # not known before the frame is whole

    _count(length, [_info_frame()[100:] + mp3_frames(10)])

    assert (length.frames, length.info_samples) == (10, 576)
    assert length.seconds == pytest.approx(10 * FRAME_SECONDS)
    assert length.info_seconds == pytest.approx(FRAME_SECONDS)
    plain = Mp3Length()
    _count(plain, [mp3_frames(3)])
    assert (plain.info_samples, plain.info_seconds) == (0, 0.0)


def test_mpeg1_frames_with_padding():
    """44.1 kHz at 128 kbit/s: 417 bytes, or 418 with the padding bit; 1152 samples."""
    plain = mp3_frames(1, bytes.fromhex("fffb9000"), 417)
    padded = mp3_frames(1, bytes.fromhex("fffb9200"), 418)
    length = Mp3Length()

    _count(length, _chunks((plain + padded) * 3, [100, 500, 3]))

    assert (length.frames, length.rate) == (6, 44100)
    assert length.seconds == pytest.approx(6 * 1152 / 44100)


@pytest.mark.parametrize(
    "audio",
    [
        ID3_TAG + mp3_frames(3) + b"junk" + mp3_frames(3),
        ID3_TAG + bytes(384),
        ID3_TAG + mp3_frames(3, bytes.fromhex("fff3f4c0")),  # bit rate index 15
        ID3_TAG + mp3_frames(3, bytes.fromhex("fff5c4c0")),  # layer II
    ],
    ids=["junk between frames", "no frame", "a bad bit rate", "layer II"],
)
def test_what_is_no_mp3_cannot_be_counted(audio):
    length = Mp3Length()
    with pytest.raises(Uncountable):
        _count(length, [audio])


def test_audio_that_ends_inside_a_frame_cannot_be_counted():
    length = Mp3Length()
    length.feed(ID3_TAG + mp3_frames(3)[:-1])
    with pytest.raises(Uncountable):
        length.close()


def test_a_frame_counts_once_it_is_whole():
    """A stream can stop inside a frame: the part of it that came is no audio."""
    length = Mp3Length()
    length.feed(ID3_TAG + mp3_frames(3) + mp3_frames(1)[:100])
    assert length.frames == 3
    assert length.seconds == pytest.approx(3 * FRAME_SECONDS)

    length.feed(mp3_frames(1)[100:])
    length.close()
    assert length.frames == 4


def test_the_sample_rate_does_not_change_within_a_stream():
    length = Mp3Length()
    with pytest.raises(Uncountable):
        # The second pair at 22050 Hz: 417 bytes each.
        length.feed(mp3_frames(2) + mp3_frames(2, bytes.fromhex("fff3c0c0"), 417))


# -- wav and pcm ---------------------------------------------------------------


def test_wav_counts_the_bytes_after_its_header():
    """Whatever the header gives as the size of its data."""
    samples = bytes(2 * 48000)  # one second at 48 kHz
    for size in (0xFFFFFFFF, 0, len(samples)):
        length = WavLength(24000)
        audio = wav_header(48000, size) + samples
        _count(length, _chunks(audio, [3, 9, 1, 30, 1000]))
        assert (length.rate, length.samples) == (48000, 48000)


def test_wav_header_with_another_chunk_before_the_data():
    length = WavLength(24000)
    extra = b"LIST" + (5).to_bytes(4, "little") + b"hello" + b"\x00"
    _count(length, [wav_header(24000, extra=extra) + bytes(4800)])
    assert length.seconds == pytest.approx(0.1)


def test_wav_stereo_counts_both_channels_as_one_sample():
    length = WavLength(24000)
    _count(length, [wav_header(24000, channels=2) + bytes(4 * 2400)])
    assert length.seconds == pytest.approx(0.1)


def test_wav_without_its_header_is_the_requested_rate():
    """As the joiner passes on a continuation that came without a header."""
    length = WavLength(16000)
    _count(length, [bytes(3200)])
    assert length.seconds == pytest.approx(0.1)


@pytest.mark.parametrize(
    "audio",
    [
        wav_header(24000) + bytes(4801),
        wav_header(24000, code=3, bits=32) + bytes(4800),
        wav_header(24000)[:30],
        b"RIFF\xff\xff\xff\xffAVI " + bytes(100),
    ],
    ids=["half a sample", "float samples", "a header cut short", "no wave"],
)
def test_what_is_no_16_bit_wav_cannot_be_counted(audio):
    length = WavLength(24000)
    with pytest.raises(Uncountable):
        _count(length, [audio])


def test_pcm_counts_its_bytes():
    length = PcmLength(24000)
    _count(length, [bytes(1), bytes(4799)])
    assert length.seconds == pytest.approx(0.1)
    odd = PcmLength(24000)
    with pytest.raises(Uncountable):
        _count(odd, [bytes(3)])


# -- the clock and its messages ------------------------------------------------


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def messages(hass):
    with mqtt_messages(hass) as messages:
        yield messages


def _reply(hass, entry, **options) -> ReplyTimings:
    return ReplyTimings(
        hass,
        entry,
        TOPIC,
        "tts.example",
        "assist_satellite.example",
        {**OPTIONS, **options},
    )


def _play(stream: StreamTimes, frames, *, finish: bool = True) -> None:
    """Hand a stream its frames as the pool does."""
    for frame in frames:
        if "timestamps" in frame:
            stream.timestamps(frame["timestamps"])
        if "audio" in frame:
            stream.audio(base64.b64decode(frame["audio"]))
        if frame.get("audio_end") and finish:
            stream.finish(spoken=True)


async def _the_end(messages) -> dict:
    await until(lambda: of_type(messages, "end"))
    await asyncio.sleep(0)
    (end,) = of_type(messages, "end")
    return end


def _mp3(chars: str, start: float, frames: int) -> list[dict]:
    """One stream: its times, then its audio of frames with an audio_end."""
    audio = ID3_TAG + mp3_frames(frames)
    return [
        {"timestamps": times(chars, start)},
        {"audio": base64.b64encode(audio).decode(), "audio_end": True},
    ]


async def test_the_probe_on_one_clock(hass, entry, messages):
    """Start, the times as Soniox gave them, and a complete end."""
    reply = _reply(hass, entry)
    stream = reply.stream()

    _play(stream, probe_frames())
    reply.end(None)
    end = await _the_end(messages)

    assert of_type(messages, "start") == [
        {
            "type": "start",
            "id": messages[0].payload["id"],
            "seq": 0,
            "entity_id": "tts.example",
            "satellite": "assist_satellite.example",
            "language": "nl",
            "voice": "Dominic",
            "format": "mp3",
        }
    ]
    chars, starts, ends = joined(messages)
    assert chars == TEXT
    assert (starts, ends) == (STARTS, ENDS)
    assert end == {
        "type": "end",
        "id": messages[0].payload["id"],
        "seq": len(messages) - 1,
        "complete": True,
        "reason": "finished",
        "audio": 4.152,
        "streams": 1,
        "chars": len(TEXT),
    }
    assert [message.payload["seq"] for message in messages] == list(
        range(len(messages))
    )
    assert {message.payload["id"] for message in messages} == {end["id"]}
    assert {(m.topic, m.qos, m.retain) for m in messages} == {(TOPIC, 0, False)}


async def test_times_go_out_at_most_every_100_ms(hass, entry, messages):
    """The frames as they came: 15 with times, in about 3 seconds, sped up."""
    reply = _reply(hass, entry)
    stream = reply.stream()

    for frame in probe_frames():
        _play(stream, [frame])
        await asyncio.sleep(0.02)
    reply.end(None)
    end = await _the_end(messages)

    assert joined(messages)[0] == TEXT
    sent_at = [message.at for message in messages if message.payload["type"] == "times"]
    assert 2 < len(sent_at) < 15
    gaps = [later - earlier for earlier, later in itertools.pairwise(sent_at)]
    assert min(gaps) >= TIMES_INTERVAL - 0.005
    assert end["complete"] is True


async def test_a_later_stream_waits_for_the_one_before(hass, entry, messages):
    """The second stream speaks before the first ends; its times wait for it."""
    reply = _reply(hass, entry)
    first, second = reply.stream(), reply.stream()

    _play(first, _mp3("Hallo.", 0.1, 50), finish=False)  # 50 frames: 1.2 s
    _play(second, _mp3(" Tot ziens.", 0.2, 75))
    await asyncio.sleep(0.15)
    assert joined(messages)[0] == "Hallo."

    first.finish(spoken=True)
    reply.end(None)
    end = await _the_end(messages)

    chars, starts, _ = joined(messages)
    assert chars == "Hallo. Tot ziens."
    assert starts[6] == pytest.approx(50 * FRAME_SECONDS + 0.2)
    assert end["audio"] == pytest.approx(125 * FRAME_SECONDS)
    assert (end["complete"], end["streams"], end["chars"]) == (True, 2, 17)


async def test_a_stream_retired_before_its_audio_is_left_out(hass, entry, messages):
    """Its text goes to a new stream, which says it: once on the clock."""
    reply = _reply(hass, entry)
    retired = reply.stream()
    retired.timestamps(times("Hallo.", 0.1))
    retired.finish(spoken=None)
    replay = reply.stream()
    retired.replayed()

    _play(replay, _mp3("Hallo.", 0.1, 30))
    reply.end(None)
    end = await _the_end(messages)

    assert joined(messages)[0] == "Hallo."
    assert joined(messages)[1][0] == 0.1
    assert (end["complete"], end["streams"], end["audio"]) == (True, 1, 0.72)


async def test_a_retired_stream_that_was_not_replayed_is_incomplete(
    hass, entry, messages
):
    reply = _reply(hass, entry)
    retired = reply.stream()
    retired.timestamps(times("Hallo.", 0.1))
    retired.finish(spoken=None)
    reply.end(None)
    end = await _the_end(messages)

    assert of_type(messages, "times") == []
    assert (end["complete"], end["reason"]) == (
        False,
        "part of the reply did not sound",
    )


async def test_a_stream_cut_short_keeps_the_clock(hass, entry, messages):
    """Soniox retired it after it spoke: what sounded is on the clock."""
    reply = _reply(hass, entry)
    cut, after = reply.stream(), reply.stream()

    _play(cut, _mp3("Hallo", 0.1, 20), finish=False)
    cut.finish(spoken=False)
    _play(after, _mp3(" daar.", 0.1, 20))
    reply.end(None)
    end = await _the_end(messages)

    chars, starts, _ = joined(messages)
    assert chars == "Hallo daar."
    assert starts[5] == pytest.approx(20 * FRAME_SECONDS + 0.1)
    assert (end["complete"], end["reason"], end["streams"]) == (
        False,
        "part of the reply did not sound",
        2,
    )


async def test_a_failed_stream_ends_the_times(hass, entry, messages):
    """The reply's audio stops after it, so the next stream is not on the clock."""
    reply = _reply(hass, entry)
    failed, after = reply.stream(), reply.stream()

    _play(after, _mp3(" daar.", 0.1, 20))
    _play(failed, _mp3("Hallo", 0.1, 20), finish=False)
    failed.finish(spoken=False, failed=True)
    reply.end("failed")
    end = await _the_end(messages)

    assert joined(messages)[0] == "Hallo"
    assert (end["complete"], end["reason"], end["streams"], end["audio"]) == (
        False,
        "a stream failed",
        1,
        0.48,
    )


@pytest.mark.parametrize(
    ("frames", "reason"),
    [
        (
            [
                {"timestamps": times("ab", 0.5)},
                {"timestamps": times("cd", 0.2)},
                {"audio": base64.b64encode(mp3_frames(40)).decode()},
            ],
            "times that go back",
        ),
        (
            [
                {"timestamps": times("ab", 0.5)},
                {"audio": base64.b64encode(b"ID3" + bytes(7) + b"junk!").decode()},
            ],
            "no MPEG Layer III frame where one should start",
        ),
        (
            [
                # 20 frames are 0.48 s; the last character ends at 0.9.
                {"timestamps": times("ab", 0.8)},
                {"audio": base64.b64encode(mp3_frames(20)).decode(), "audio_end": True},
            ],
            "times past the end of their audio",
        ),
        (
            [
                {
                    "timestamps": {
                        "characters": ["ab"],
                        "character_start_times_seconds": [0.1],
                        "character_end_times_seconds": [0.2],
                    }
                },
                {"audio": base64.b64encode(mp3_frames(20)).decode()},
            ],
            "a timestamp that is not for one character",
        ),
        (
            [
                {"timestamps": {"characters": ["a", "b"]}},
                {"audio": base64.b64encode(mp3_frames(20)).decode()},
            ],
            "timestamps with lists of different lengths",
        ),
    ],
    ids=[
        "back",
        "unreadable audio",
        "past the audio",
        "two characters",
        "characters without times",
    ],
)
async def test_what_does_not_add_up_ends_at_once(hass, entry, messages, frames, reason):
    """No further times, and the end does not wait for the reply."""
    reply = _reply(hass, entry)
    stream = reply.stream()

    _play(stream, frames)
    end = await _the_end(messages)
    _play(stream, _mp3("ef", 5.0, 10))

    assert (end["complete"], end["reason"]) == (False, reason)
    await asyncio.sleep(0.15)
    assert of_type(messages, "end") == [end]
    assert "ef" not in joined(messages)[0]


@pytest.mark.parametrize(
    "timestamps",
    [
        {},
        {
            "characters": None,
            "character_start_times_seconds": None,
            "character_end_times_seconds": None,
        },
        {"characters": []},
    ],
    ids=["empty", "null lists", "no characters"],
)
async def test_a_timestamps_object_without_times(hass, entry, messages, timestamps):
    """It holds no times, and nothing is wrong with it."""
    reply = _reply(hass, entry)
    stream = reply.stream()

    stream.timestamps(times("ab", 0.1))
    stream.timestamps(timestamps)
    _play(stream, _mp3("c", 0.3, 20))
    reply.end(None)
    end = await _the_end(messages)

    assert joined(messages)[0] == "abc"
    assert (end["complete"], end["reason"], end["chars"]) == (True, "finished", 3)


@pytest.mark.parametrize(
    ("audio_format", "audio", "seconds"),
    [
        ("mp3", ID3_TAG + mp3_frames(5) + mp3_frames(1)[:100], 0.12),
        ("mp3", ID3_TAG + mp3_frames(1)[:100], 0.0),
        ("wav", wav_header(24000) + bytes(2 * 2880 + 1), 0.12),
        ("wav", wav_header(24000)[:20], 0.0),
        ("pcm_s16le", bytes(2 * 2880 + 1), 0.12),
    ],
    ids=[
        "mp3, inside a frame",
        "mp3, inside its first frame",
        "wav, inside a sample",
        "wav, inside its header",
        "pcm_s16le, inside a sample",
    ],
)
async def test_a_stream_that_fails_inside_a_frame(
    hass, entry, messages, audio_format, audio, seconds
):
    """The connection broke off in the middle of a frame (or of a sample, or
    of the wav header): the stream failed, and what came of that unit is no
    audio."""
    reply = _reply(hass, entry, audio_format=audio_format)
    stream = reply.stream()

    stream.timestamps(times("ab", 0.05))
    stream.audio(audio)
    stream.finish(spoken=False, failed=True)
    reply.end("failed")
    end = await _the_end(messages)

    assert joined(messages)[0] == "ab"
    assert (end["complete"], end["reason"]) == (False, "a stream failed")
    assert (end["audio"], end["streams"], end["chars"]) == (seconds, 1, 2)


async def test_an_early_end_inside_a_frame_counts_whole_frames(hass, entry, messages):
    reply = _reply(hass, entry)
    stream = reply.stream()

    stream.timestamps(times("ab", 0.05))
    stream.audio(ID3_TAG + mp3_frames(5) + mp3_frames(1)[:100])
    reply.end("cancelled")
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (False, "cancelled")
    assert (end["audio"], end["streams"], end["chars"]) == (0.12, 1, 2)


async def test_half_of_a_surrogate_pair_is_no_character(hass, entry, messages):
    """Soniox's JSON can give half of a UTF-16 pair as a character of its own.
    It cannot go out as UTF-8, so the times end there, and no message is
    lost on the way."""
    reply = _reply(hass, entry)
    stream = reply.stream()
    stream.timestamps(times("ab", 0.1))
    stream.audio(ID3_TAG + mp3_frames(20))
    await until(lambda: of_type(messages, "times"))

    stream.timestamps(
        {
            "characters": ["\ud83d"],
            "character_start_times_seconds": [0.3],
            "character_end_times_seconds": [0.35],
        }
    )
    stream.finish(spoken=True)
    reply.end(None)
    end = await _the_end(messages)

    assert joined(messages)[0] == "ab"
    assert (end["complete"], end["reason"], end["chars"]) == (
        False,
        "a timestamp that is not for one character",
        2,
    )
    assert [m.payload["seq"] for m in messages] == list(range(len(messages)))


async def test_equal_starts_are_no_step_back(hass, entry, messages):
    """The probe has them: e, e and m of "neem" start at 3.479."""
    reply = _reply(hass, entry)
    stream = reply.stream()
    ts = times("neem", 0.1)
    ts["character_start_times_seconds"] = [0.1, 0.12, 0.12, 0.12]

    _play(stream, [{"timestamps": ts}, *_mp3("", 0.0, 10)])
    reply.end(None)
    end = await _the_end(messages)

    assert end["complete"] is True
    assert joined(messages)[1] == [0.1, 0.12, 0.12, 0.12]


async def test_a_cancelled_reply_ends_incomplete(hass, entry, messages):
    reply = _reply(hass, entry)
    stream = reply.stream()
    _play(stream, probe_frames()[:5])

    reply.end("cancelled")
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (False, "cancelled")
    assert joined(messages)[0] == TEXT[: len(joined(messages)[0])]


async def test_a_reply_without_streams(hass, entry, messages):
    reply = _reply(hass, entry)
    reply.end(None)
    end = await _the_end(messages)
    assert [message.payload["type"] for message in messages] == ["start", "end"]
    assert (end["complete"], end["audio"], end["streams"], end["chars"]) == (
        True,
        0.0,
        0,
        0,
    )


async def test_only_the_first_end_counts(hass, entry, messages):
    reply = _reply(hass, entry)
    reply.end("cancelled")
    reply.end(None)
    end = await _the_end(messages)
    await asyncio.sleep(0.05)
    assert of_type(messages, "end") == [end]
    assert end["reason"] == "cancelled"


async def test_an_info_frame_plays_only_after_the_start(hass, entry, messages):
    """As in the joined audio: a decoder skips the Info frame that opens the
    reply, but plays one that opens a later stream, which audio_join keeps."""
    reply = _reply(hass, entry)
    silent, first, second = reply.stream(), reply.stream(), reply.stream()
    # Retired before any audio, its text spoken again by the next stream.
    silent.timestamps(times("Hallo", 0.1))
    silent.finish(spoken=None)
    silent.replayed()
    for stream, chars, frames in ((first, "Hallo", 20), (second, " daar.", 10)):
        stream.timestamps(times(chars, 0.1))
        stream.audio(ID3_TAG + _info_frame() + mp3_frames(frames))
        stream.finish(spoken=True)
    reply.end(None)
    end = await _the_end(messages)

    chars, starts, _ = joined(messages)
    assert chars == "Hallo daar."
    assert starts[0] == 0.1
    assert starts[5] == pytest.approx(20 * FRAME_SECONDS + FRAME_SECONDS + 0.1)
    assert (end["complete"], end["audio"], end["streams"]) == (
        True,
        round(31 * FRAME_SECONDS, 3),
        2,
    )


async def test_an_early_end_counts_the_stream_that_played(hass, entry, messages):
    """Up to and with it: as far as its audio was counted. Not a stream that
    opened after it."""
    reply = _reply(hass, entry)
    playing, next_one = reply.stream(), reply.stream()
    playing.timestamps(times("Hallo", 0.1))
    playing.audio(ID3_TAG + mp3_frames(20))
    next_one.timestamps(times(" daar.", 0.1))
    next_one.audio(ID3_TAG + mp3_frames(5))

    reply.end("cancelled")
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (False, "cancelled")
    assert (end["audio"], end["streams"], end["chars"]) == (0.48, 1, 5)


async def test_the_reason_never_quotes_a_frame(hass, entry, messages, caplog):
    """The text of an error can hold what a frame held: only the debug log
    gets it."""
    caplog.set_level(logging.DEBUG, logger="custom_components.soniox")
    reply = _reply(hass, entry)
    reply.stream().timestamps(
        {
            "characters": ["H"],
            "character_start_times_seconds": ["some text from a frame"],
            "character_end_times_seconds": [0.2],
        }
    )
    end = await _the_end(messages)

    assert (end["complete"], end["reason"]) == (False, "error")
    assert not any("some text" in json.dumps(m.payload) for m in messages)
    assert "some text from a frame" in caplog.text


async def test_an_unload_still_sends_the_end(hass, entry, messages):
    """Unloading the entry cancels the publishing; the end goes out from a task
    of its own, with what was counted."""
    reply = _reply(hass, entry)
    stream = reply.stream()
    stream.timestamps(times("Hallo", 0.1))
    stream.audio(ID3_TAG + mp3_frames(20))
    await until(lambda: of_type(messages, "times"))
    (publishing,) = [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("Soniox reply timings ")
    ]

    publishing.cancel()
    end = await _the_end(messages)
    reply.end(None)
    await asyncio.sleep(0.05)

    assert (end["complete"], end["reason"]) == (False, "unloaded")
    assert (end["audio"], end["streams"], end["chars"]) == (0.48, 1, 5)
    assert of_type(messages, "end") == [end]


@pytest.mark.parametrize(
    ("audio_format", "audio"),
    [
        ("wav", wav_header(16000) + bytes(16000)),
        ("pcm_s16le", bytes(16000)),
    ],
)
async def test_wav_and_pcm_on_the_clock(hass, entry, messages, audio_format, audio):
    """Half a second of 16 kHz audio per stream, the second at 0.5 s."""
    reply = _reply(hass, entry, audio_format=audio_format, sample_rate=16000)
    for chars in ("Ja", "Nee"):
        stream = reply.stream()
        stream.timestamps(times(chars, 0.1))
        stream.audio(audio[:7])
        stream.audio(audio[7:])
        stream.finish(spoken=True)
    reply.end(None)
    end = await _the_end(messages)

    chars, starts, _ = joined(messages)
    assert chars == "JaNee"
    assert starts[2] == pytest.approx(0.6)
    assert (end["complete"], end["audio"]) == (True, 1.0)


async def test_a_broker_that_fails_breaks_nothing(hass, entry, caplog):
    """The reply goes on; the log says it once, for those who look."""

    async def publish(*args, **kwargs):
        raise RuntimeError("broker gone")

    caplog.set_level(logging.DEBUG, logger="custom_components.soniox")

    with patch("homeassistant.components.mqtt.async_publish", new=publish):
        hass.config.components.add("mqtt")
        reply = _reply(hass, entry)
        _play(reply.stream(), probe_frames())
        reply.end(None)
        await asyncio.sleep(0.3)

    failures = [r for r in caplog.records if "not published" in r.getMessage()]
    assert len(failures) == 1
    assert failures[0].levelno == logging.DEBUG
