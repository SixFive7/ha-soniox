<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/soniox/brand/dark_logo.png">
    <img alt="Soniox for Home Assistant" src="custom_components/soniox/brand/logo.png" width="420">
  </picture>
</p>

# Soniox for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)
[![Validate](https://github.com/TomGrozev/ha-soniox/actions/workflows/validate.yml/badge.svg)](https://github.com/TomGrozev/ha-soniox/actions/workflows/validate.yml)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/TomGrozev/ha-soniox)](https://github.com/TomGrozev/ha-soniox/releases)
[![License: MIT](https://img.shields.io/github/license/TomGrozev/ha-soniox)](https://github.com/TomGrozev/ha-soniox/blob/main/LICENSE)

## About this fork (SixFive7/mirror657)

[SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox) is a fork of
[TomGrozev/ha-soniox](https://github.com/TomGrozev/ha-soniox) 0.3.1, the
upstream that the rest of this README describes. Its `mirror657` branch
changes five things.

**1. Soniox alone decides when you have finished speaking.**

- **Why:** upstream ends the turn when Soniox's endpoint detection fires, but
  Home Assistant's own silence detection keeps running beside it and ends the
  turn after 0.7 s of silence by default. Whichever fires first wins, so a
  pause mid-sentence cuts you off.
- **What:** the realtime Speech-to-Text entity tells Home Assistant 2026.5 and
  newer that it detects the end of speech itself
  (`requires_external_vad=False`), so Home Assistant runs no silence detection
  for it. Three options on the **Configure** screen go with it: *Let Soniox
  end the turn* (on; off restores upstream's behaviour), *Maximum command
  length* (15 s, after which the turn ends with what was heard) and *Keep
  listening after a wake-word leftover* (on; a pause after a lone short first
  word such as "Ja." does not end the turn, see
  [kororos/ha-soniox#1](https://github.com/kororos/ha-soniox/issues/1)). When
  the assistant has just asked something, that word is your answer and ends the
  turn at once.

**2. The words can go out over MQTT while you speak.**

- **Why:** a display beside a voice satellite may want to show your words as
  you say them, but Home Assistant hands over the text only when the turn is
  over. Such a display then has to open a Soniox session of its own beside the
  one Home Assistant runs: two streams of the same audio, billed twice.
- **What:** with *Publish live words over MQTT* on (off by default), the
  realtime Speech-to-Text entity publishes what Soniox hears so far through
  Home Assistant's own MQTT integration, on the topic set in *MQTT topic for
  the live words* (default `soniox/live`). The display subscribes to the topic
  and needs no Soniox key. Each session publishes JSON messages like these:

  ```json
  {"type": "start", "id": "3f9c2a1b", "seq": 0, "entity_id": "stt.soniox_speech_to_text", "language": "nl"}
  {"type": "text", "id": "3f9c2a1b", "seq": 1, "text": "zet de lamp", "final": "zet de", "lang": "nl"}
  {"type": "end", "id": "3f9c2a1b", "seq": 4, "text": "zet de lamp aan", "reason": "endpoint detected"}
  ```

  - `text` holds everything heard so far: Soniox's final tokens and its
    current non-final ones, joined as the transcript is. `final` is the part
    Soniox will not change any more. `lang` is the language Soniox identified
    last, or `""` without language identification.
  - A `text` message goes out at most every 100 ms. A change that arrives
    within those 100 ms goes out when they are over.
  - Every `start` gets one `end`, also when the session fails or Home
    Assistant cancels it. The `end` carries the transcript that the session
    returns (`""` when there is none) and the reason it ended: the reason of
    the debug log line, or `connection failed`, `timed out`, `cancelled` or
    `error`.
  - `id` is random for each session, and `seq` counts its messages from 0.
  - The messages are sent with QoS 0 and without the retain flag. They carry
    text only, never audio.
  - Nothing is published while MQTT is not set up. A broker that fails or
    hangs never delays or fails the voice turn.
  - Every client that the broker lets subscribe to the topic can read the
    words. To keep those of phones, browsers and other rooms away from it,
    choose the satellites of the display in *Live words and reply timings
    only for these voice devices*: for anybody else nothing goes out, not even
    that somebody speaks.
    Home Assistant does not tell a speech-to-text entity who speaks, so this
    looks at inner parts of Home Assistant. When a new version changes those,
    nothing is published and the log says why. The same happens to a satellite
    that lets Home Assistant listen for the wake word, when ten newer runs of
    its assistant started while it waited.

**3. The speech settings are also entities, and a change takes no reload.**

- **Why:** only an administrator can open the **Configure** screen, and every
  change on it reloaded the integration, which took the speech entities away
  for a moment and cut off a reply that was being spoken.
- **What:** eleven settings are also entities on the integration's device. Every
  user who may control entities can set them, for example on a panel beside a
  voice satellite, and so can an automation:

  | Entity | Values | Counts from |
  | --- | --- | --- |
  | *Voice* (select) | the voices of the chosen model | the next reply |
  | *Speaking speed* (number) | the range of the model, such as 0.7–1.3 | the next reply |
  | *Shorter pauses* (switch) | on, off | the next reply |
  | *Longest wait after speech* (number) | 500–3000 ms | the next turn |
  | *Faster end of speech* (number) | 0–3 | the next turn |
  | *End-of-speech sensitivity* (number) | -1 to 1 | the next turn |
  | *Maximum command length* (number) | 5–60 s | the next turn |
  | *Identify the spoken language* (switch) | on, off | the next turn |
  | *Keep listening after a wake-word leftover* (switch) | on, off | the next turn |
  | *Live words* (switch) | on, off | the next turn |
  | *Reply timings* (switch) | on, off | the next reply |

  - The screen and the entities show the same values, whichever side changed
    them. A turn or a reply that is running keeps the values it started with.
    Only another model still reloads the integration, and a voice that Soniox
    added after the integration was loaded.
  - The state of *Voice* is the voice's id. Its attribute `voices` says for
    each id what a person can choose by:

    ```json
    {"Arthur": {"name": "Arthur", "gender": "male", "accent": "British", "character": "deep, mature",
                "description": "A deep, mature male voice with a rich British accent, ...",
                "label": "Arthur — male, British accent, deep, mature", "available": true}}
    ```

  - A voice set in an Assist assistant, or given with a request, wins over the
    entity.
  - There is one set of values for each config entry, so a change counts for
    every device that speaks or listens through it.

**4. It signs in to Soniox in the way that still works after 15 January 2027.**

- **Why:** from that day on Soniox refuses a WebSocket connection that sends
  the API key in its first message, as upstream 0.3.1 does.
- **What:** the key goes with the connection, in its `Authorization` header.
  There is nothing to set.
- **Install:** in HACS, add `https://github.com/SixFive7/ha-soniox` as the
  custom repository instead of the upstream URL. HACS installs a release or the
  default branch.

**5. The times of a spoken reply can go out over MQTT while it plays.**

- **Why:** a display beside a voice satellite may want to light up the words
  of a reply as they are spoken. Home Assistant hands over the text of the
  reply, but not when each word sounds.
- **What:** with *Publish reply timings over MQTT* on (off by default), the
  Text-to-Speech entity asks Soniox, for each reply it speaks, when each
  character starts and ends in the audio (`return_timestamps`), and publishes
  that through Home Assistant's own MQTT integration, on the topic set in
  *MQTT topic for the reply timings* (default `soniox/reply`). Each reply
  publishes JSON messages like these:

  ```json
  {"type": "start", "id": "3f9c2a1b", "seq": 0, "entity_id": "tts.soniox_text_to_speech", "satellite": "assist_satellite.example", "language": "nl", "voice": "Dominic", "format": "mp3"}
  {"type": "times", "id": "3f9c2a1b", "seq": 1, "from": 0, "chars": "Goed", "start": [0.111, 0.141, 0.196, 0.226], "end": [0.141, 0.171, 0.226, 0.256]}
  {"type": "end", "id": "3f9c2a1b", "seq": 9, "complete": true, "reason": "finished", "audio": 4.152, "streams": 1, "chars": 67}
  ```

  - The times are seconds on one clock per reply: 0 is the first sample of
    the reply's audio as the integration hands it to Home Assistant. A long
    reply can take several Soniox streams, whose audio is joined into one; each
    stream's times are moved by the length of the audio before it, counted from
    the audio itself (MPEG frames for `mp3`, samples for `wav` and
    `pcm_s16le`). When the voice device starts to play is not in the messages.
  - A `times` message carries the characters that follow those of the messages
    before it, as Soniox spells them, with one start and one end per
    character. `from` is the index of its first character in the reply. A
    `times` message goes out at most every 100 ms; what arrives within those
    100 ms goes out with the next one. A start never goes back; two characters
    may share one.
  - `satellite` is the Assist satellite whose pipeline run the reply answers,
    or `null` when there is none, as for a browser, or when Home Assistant does
    not show it. Home Assistant does not tell a text-to-speech entity for
    which device it speaks, so the integration looks for the run that speaks
    through this entity in the reply's conversation at the moment the reply
    starts. Only the run's first request is its reply: what a tool of the
    agent has spoken meanwhile, such as `tts.speak` or an announcement on
    another device, gets `null`. A known gap: a run's first request counts as
    its reply only while reply timings are active (option on, MQTT set up,
    model `tts-rt-v2`), so when they become active while a run's reply plays,
    what a tool says next in that run is taken for the run's reply. When Home
    Assistant's pipeline runs look different from what the integration knows,
    the log says so once.
  - An `end` follows the `start` when the reply ends, also when it fails or is
    cancelled, and, as far as MQTT still works then, when the integration is
    unloaded or reloaded or Home Assistant stops. Any message can be lost
    (QoS 0), so a receiver must not wait for the `end`. `complete` is true
    only when all of the reply sounded and every time could be put on the
    clock. Otherwise `reason` says what went wrong, in a few fixed words such
    as `cancelled`, `failed`, `unloaded` or `error`, never with text of the
    reply, of Soniox or of an error; when the clock itself cannot be trusted
    any more (audio that cannot be counted, or times that go back or run past
    their audio) no more times go out and the `end` follows at once. `audio`
    is the length of the audio counted, in seconds, up to and with the stream
    that was playing when the reply ended, `streams` the number of Soniox
    streams that sounded and `chars` the number of characters published.
  - `id` is random for each reply, and `seq` counts its messages from 0.
  - Only with Soniox's model `tts-rt-v2`, the one tried; with another model
    Soniox is not asked for the times, nothing is published and the log says
    so once. Only for `mp3`, `wav` and `pcm_s16le`; for another format Soniox
    is not asked for the times and nothing is published. Neither for a reply
    that Home Assistant plays from its cache, since that reply never reaches
    the integration.
  - The messages are sent with QoS 0 and without the retain flag. They carry
    text only, never audio. Nothing is published while MQTT is not set up, and
    then Soniox gets the same requests as without this option. A broker that
    fails or hangs never delays or fails the reply.
  - Every client that the broker lets subscribe to the topic can read the
    replies. *Live words and reply timings only for these voice devices*
    applies here too: with satellites chosen, only their replies are
    published, and nothing at all for a reply whose device Home Assistant does
    not show.

See [CHANGELOG.md](CHANGELOG.md) (`0.3.1-mirror657.1` to `0.3.1-mirror657.6`, then `0.3.1.7`)
for the details.

---

A custom Home Assistant integration maintained by **Tom Grozev** that exposes
[Soniox](https://soniox.com) as both a **speech-to-text** and a
**text-to-speech** provider for the Assist voice pipeline.

> **Disclaimer**: This is an unofficial project and is not affiliated with,
> endorsed by, or maintained by Soniox. The Soniox name and logo are used
> with permission for the purpose of this community integration.

## About this fork

This fork continues [Francesco Masaia's original ha-soniox](https://github.com/FrancescoMasaia/ha-soniox)
and carries significant changes on top of it. Compared with the original, this
fork:

- Ends an Assist turn as soon as Soniox endpoint detection fires, so the
  pipeline stops listening right after you finish speaking instead of waiting
  for Home Assistant's silence detection. Two options tune the detector.
- Optionally sends entity names, aliases, area and floor names to Soniox as
  context terms, so phrases such as "turn on the kitchen lights" recognise
  your devices. Off by default because it sends home data to Soniox.
- Offers a diagnostics download from the config entry for bug reports, with
  the API key redacted.
- Streams TTS sentence by sentence, so audio starts while the reply is still
  being generated and short openers followed by a tool call no longer stay
  silent.
- Keeps a warm-up TTS connection for the Assist pipeline only when the
  pipeline actually pairs the Soniox STT entity with the Soniox TTS entity.
- Adds a reauthentication flow when Soniox rejects the stored API key.
- Retries setup automatically when Soniox is unreachable at startup.
- Defaults new installs to Soniox STT v6 (`stt-rt-v6`, `stt-async-v6`).
- Declares the preferred sample rate, channel and bitrate options, so voice
  satellites such as Voice PE receive audio without Home Assistant's ffmpeg
  conversion step.

See [CHANGELOG.md](CHANGELOG.md) for the full history.

## How it works

```mermaid
flowchart LR
    M[Microphone / voice satellite] --> A[Home Assistant Assist pipeline]
    A -->|"realtime STT over WebSocket"| S[Soniox]
    S -->|transcript| C[Conversation agent]
    C -->|reply text| A
    A -->|"TTS over WebSocket, streamed sentence by sentence"| S
    S -->|audio chunks| SP[Speaker / satellite]
```

- **STT (realtime)**: `stt-rt-v6` over WebSocket. Supports 60+ languages and
  sends low-latency final tokens as the user speaks.
- **STT (async)**: `stt-async-v6` via the Files + Transcriptions REST API.
  Buffers the utterance, uploads it, and polls for a higher-accuracy
  transcript.
- **TTS** (`tts-rt-v2` voices). Assist and `tts.speak` both use the Soniox
  WebSocket, so audio chunks (WAV/PCM) start playing before the sentence is
  finished. When the reply pauses (for example while the assistant runs a
  tool), the stream ends at the sentence boundary and the next text continues
  on a new one, so slow replies are not cut off and the audio plays as one
  response.

## Installation

### Via HACS (recommended)

1. Open **HACS → Integrations** in Home Assistant.
2. Click the **⋮** menu → **Custom repositories**.
3. Add `https://github.com/TomGrozev/ha-soniox` with category **Integration**.
4. Search for **Soniox**, install, then restart Home Assistant.
5. **Settings → Devices & Services → Add Integration → Soniox**.
6. Paste an API key from [console.soniox.com](https://console.soniox.com)
   and choose the **regional endpoint** that matches the project (US, EU, or Japan).

### Manual

Copy `custom_components/soniox/` into your Home Assistant `config/custom_components/`
directory, restart, and follow steps 5–6 above.

## Configuration

The API key and regional endpoint are set when you add the integration
(and can be changed later via **Reconfigure**). The key must belong to a
project in that region: an EU key will not authenticate against the US API,
and vice versa.

| Region           | REST / WebSocket domains                                              |
| ---------------- | --------------------------------------------------------------------- |
| United States    | `api.soniox.com`, `stt-rt.soniox.com`, `tts-rt.soniox.com`            |
| European Union   | `api.eu.soniox.com`, `stt-rt.eu.soniox.com`, `tts-rt.eu.soniox.com`   |
| Japan            | `api.jp.soniox.com`, `stt-rt.jp.soniox.com`, `tts-rt.jp.soniox.com`   |

Open the integration's **Configure** screen to set model, STT and voice
defaults:

| Option | Default | Notes |
| --- | --- | --- |
| Realtime STT model | `stt-rt-v6` | WebSocket streaming. Used by the `Speech-to-Text` entity. |
| Async STT model | `stt-async-v6` | File upload + poll. Used by the `Speech-to-Text (Async)` entity. |
| Extra STT language hints | *(none)* | Languages Soniox should also expect. Added after the pipeline language, so the pipeline language keeps priority. |
| Identify the spoken language | off | Lets Soniox detect the spoken language. |
| STT endpoint max delay (ms) | `2000` | 500–3000 ms. How long endpoint detection waits after the last audio chunk before it ends the turn. |
| STT endpoint latency adjustment level | `0` | 0–3. A higher level ends the turn sooner. |
| Let Soniox end the turn | on | Realtime STT. Home Assistant 2026.5 and newer then runs no silence detection of its own, so Soniox endpoint detection alone ends the turn. Off: Home Assistant's silence detection ends the turn as well, whichever comes first. |
| Maximum command length (s) | `15` | 5–60 s. While Soniox ends the turn, the turn ends with what was heard after this much audio. |
| Keep listening after a wake-word leftover | on | While Soniox ends the turn, an endpoint after one short word that ends within the first 1.5 s (often the tail of the wake word) does not end the turn. If nothing more is said within the endpoint max delay, the turn ends with that word. One word that answers a question of the assistant ends the turn at once; it counts as an answer when the assistant's last words in the conversation, at most five minutes ago, end in a question mark. |
| Send home names to Soniox | off | Sends exposed entity names, aliases, area and floor names as context terms. Because it sends home data to Soniox, it stays off until you enable it. |
| Publish live words over MQTT | off | Realtime STT. While the user speaks, publishes the words Soniox hears so far through Home Assistant's MQTT integration (format in the fork section above). Text only, QoS 0, not retained. Every client allowed to subscribe to the topic can read the words. |
| Live words and reply timings only for these voice devices | *(everybody)* | The Assist satellites whose words and replies may be published. For every other satellite, browser or phone, and for a command or reply whose device Home Assistant does not show, nothing goes out at all. |
| MQTT topic for the live words | `soniox/live` | The topic of those messages. It may not contain the wildcards `+` and `#` or start with `$`. An empty field saves `soniox/live`. |
| TTS model | `tts-rt-v2` | Soniox real-time TTS model. |
| Default TTS voice | `Maya` | Any voice from the Soniox catalog (see below). |
| Default TTS language | `en` | Two-letter ISO code. |
| TTS audio format | `mp3` | `mp3`, `wav`, or `pcm_s16le`. |
| TTS sample rate | `24000` | Used only for raw/wav formats. |
| Default speaking speed | `1.0` | Shown only for models that support speed adjustment. |
| Shorter pauses between the words | off | Soniox's `reduce_silence`. Shown only for models that support it. |
| Publish reply timings over MQTT | off | Streaming TTS. While a reply is spoken, publishes when each character sounds through Home Assistant's MQTT integration (format in the fork section above). With the model `tts-rt-v2`, for `mp3`, `wav` and `pcm_s16le` only. Text only, QoS 0, not retained. Every client allowed to subscribe to the topic can read the replies. |
| MQTT topic for the reply timings | `soniox/reply` | The topic of those messages, with the same rules as the topic of the live words, and not the same topic. An empty field saves `soniox/reply`. |
| STT end-of-speech sensitivity | `0` | -1 to 1. How easily Soniox takes a pause for the end of what you say: higher ends the turn sooner, below 0 waits longer. Soniox advises against a value below 0 while the latency adjustment level is above 0. |

Eleven of these are also entities, see the fork section above.

Per-service-call overrides:

- `voice`: any voice name (Maya, Adrian, Kenji, Sofia, …).
- `preferred_format`: `mp3`, `wav`, or `pcm_s16le` (Assist pipelines request their output format through this option).
- `reduce_silence`: `true` or `false`, for a model that supports it.

## Use it in the Assist pipeline

**Settings → Voice assistants → Assistant → Add assistant**, then pick the
`Soniox Speech-to-Text` (or `Speech-to-Text (Async)`) entity and the
`Soniox` TTS entity. Use realtime STT for Assist; async STT is slower but
typically more accurate on a complete recording.

> **Note**: To use the browser mic icon on your laptop, Home Assistant must be
> served over HTTPS (browsers block microphone access on plain HTTP from
> non-localhost origins). The Home Assistant mobile apps don't have this
> restriction.

## Supported voices

`Maya`, `Daniel`, `Noah`, `Nina`, `Emma`, `Jack`, `Adrian`, `Claire`,
`Grace`, `Owen`, `Mina`, `Kenji`, `Rafael`, `Mateo`, `Lucia`, `Sofia`,
`Oliver`, `Arthur`, `Isla`, `Victoria`, `Cooper`, `Mason`, `Ruby`,
`Elise`, `Arjun`, `Rohan`, `Priya`, `Meera`. All voices speak all
supported languages.

## Diagnostics

Open the integration entry and choose **Download diagnostics**. The file
contains the configured options, the region, and the model and voice counts
of the TTS catalog. The API key is redacted. Attach it to bug reports.

## Troubleshooting

Enable debug logging to see per-session detail:

```yaml
logger:
  logs:
    custom_components.soniox: debug
```

With debug logging on, a realtime STT session logs the time from the last
audio chunk to the transcript as
`Soniox STT transcript … ms after the last audio chunk (endpoint detected)`
when Soniox's endpoint detection ended the turn, or
`(audio stream ended)` when Home Assistant closed the stream first. While
Soniox ends the turn, `(max command length reached)` and
`(no more speech after a wake-word leftover)` mean the session ended the audio
itself, and `Soniox STT endpoint after '…' ignored as a possible wake-word
leftover` shows where the guard kept listening. A
streaming TTS reply that ends early at a sentence boundary logs
`text paused at a sentence end; text_end on stream …`, and the
`first audio frame … after first text` line shows how long the first audio
took to arrive. When MQTT refuses a live-words message, the session logs
`Soniox live words not published on …` once, at debug level, and a reply
logs `Soniox reply timings not published on …` in the same way. A reply
without a satellite under *Live words and reply timings only for these voice
devices* logs `Soniox reply timings: Home Assistant does not show for which
voice device this reply is: …` with the reason, at debug level; a warning
says once when Home Assistant's pipeline runs look different, or when the
model is not known to give the times. If Soniox is
unreachable at startup, setup asks Home Assistant to retry automatically; if
Soniox rejects the stored API key (401),
the integration starts a reauthentication flow so you can enter a new key
without removing and re-adding the entry.

## Issues

Please file bugs and feature requests at
[github.com/TomGrozev/ha-soniox/issues](https://github.com/TomGrozev/ha-soniox/issues).

## License

MIT (see [LICENSE](LICENSE)).
