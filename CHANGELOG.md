# Changelog

## 0.3.1.7 (2026-12-15)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.6`.

### Changed

- The fork's versions are numbered `0.3.1.N` from this release on. Home
  Assistant's version library does not order versions of the form
  `0.3.1-mirror657.N`, so a new fork release never showed as an update in
  Home Assistant, and an update routine that installs what Home Assistant
  offers never installed one. `0.3.1.7` is ordered above
  `0.3.1-mirror657.6`, and each later `0.3.1.N` above the one before, so
  from now on a new release shows as an update. The code is that of
  `0.3.1-mirror657.6`.

## 0.3.1-mirror657.6 (2026-12-15)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.5`.

### Fixed

- Reply timings over MQTT:
  - a `timestamps` object without times, such as an empty one, holds no
    times; it no longer ends the reply's times with `error`. One that gives
    characters without their times ends them with `timestamps with lists of
    different lengths`, in place of `error`;
  - which pipeline run has asked for its own reply is kept by Home
    Assistant, no longer by the Text-to-Speech entity, so that a reload of
    the integration while a run speaks does not make what a tool of the
    agent says next count as the run's reply;
  - a stream that fails in the middle of an MPEG frame, a sample or a wav
    header ends the times with `a stream failed`, as any other failed
    stream, and no longer with `the audio ends inside an MPEG frame` (or
    inside a sample, or inside its wav header). An MPEG frame counts only
    once all of it has come, so `audio` no longer counts a frame that was
    cut off, after a failure or an early end;
  - half of a UTF-16 surrogate pair in Soniox's times is no character: it
    ends the times with `a timestamp that is not for one character`, as any
    other such timestamp. Before, it passed, and the `times` message that
    carried it could not be sent, since it is no UTF-8, with only a debug
    line in the log.

### Known

- Reply timings over MQTT: a pipeline run's first request counts as its
  reply only while reply timings are active (option on, MQTT set up, model
  `tts-rt-v2`). When they become active while a run's reply plays, what a
  tool of the agent says next in that run is taken for the run's reply.

## 0.3.1-mirror657.5 (2026-12-15)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.4`.

### Added

- Reply timings over MQTT: while the Text-to-Speech entity speaks a reply, it
  can publish when each character of the reply sounds, so that a display
  beside a voice satellite can light up the words as they are spoken. Off by
  default; see the fork section of the README for the messages.
  - *Publish reply timings over MQTT* (off) and *MQTT topic for the reply
    timings* (`soniox/reply`) on the **Configure** screen, and a *Reply
    timings* switch among the setting entities. A change counts from the next
    reply, without a reload. The form refuses the topic of the live words for
    the reply timings.
  - With it on and MQTT set up, every stream of a reply asks Soniox for
    `return_timestamps`, but only with the model `tts-rt-v2`, the one tried:
    another model might refuse such a request, so with another model nothing
    is asked or published, and the log says so once. Soniox's times count
    from the start of each stream; the integration puts them on one clock for
    the whole reply, whose audio can be joined from several streams, by
    counting the audio of each stream itself: its MPEG frames for `mp3`, its
    samples for `wav` and `pcm_s16le`. An ID3 tag is no audio, nor is a Xing
    or Info frame that opens the reply; one that opens a later stream plays
    in the joined audio and counts. Soniox sends times also in frames without
    audio, and in the frame that ends a stream; both count.
  - Each reply publishes a `start` with the voice device the reply is for,
    `times` messages at most every 100 ms, and an `end`, which says whether
    every character was put on the clock and, in fixed words, why not. The
    `end` also goes out, as far as MQTT still works, when the integration is
    unloaded or Home Assistant stops in the middle of a reply; a receiver must
    not wait for it. Text only, QoS 0, not retained, from a task of its own,
    so that a slow broker or a strange frame never delays or fails the reply.
  - The choice of voice devices of the live words now applies to the replies
    too, and is called *Live words and reply timings only for these voice
    devices*. Home Assistant does not tell a text-to-speech entity for which
    device it speaks; the integration takes the satellite of the pipeline run
    that speaks through the entity in the reply's conversation at the moment
    the reply starts. Only the run's first request counts as its reply, so
    that what a tool of the agent has spoken meanwhile, such as `tts.speak` or
    an announcement on another device, is not taken for it. When that is not
    clear it publishes `null`, or nothing at all while voice devices are
    chosen, and a warning says once when Home Assistant's pipeline runs look
    different from what the integration knows.
  - For another audio format or model, without MQTT, for a reply to a device
    that is not chosen, and with the option off, Soniox gets the same
    requests as before. A reply that Home Assistant plays from its cache
    publishes nothing.

## 0.3.1-mirror657.4 (2026-12-15)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.3`.

### Added

- A warning in Home Assistant's log when a spoken reply may have been cut
  short. When Soniox has spoken all the text of a stream, it ends the stream
  with `audio_end`. Any other end can leave part of the reply unspoken, and
  until now it left no trace above debug level, while all the voice device
  noticed was that the audio stopped. There is now a warning when:
  - a stream of the reply ends with an error: an error from Soniox, also the
    one Soniox sends when a stream reaches its limit of two minutes of audio,
    or a lost connection. The warning names the error;
  - Soniox retires a stream with a request time-out (408) after the stream
    had spoken. Text that went to that stream may be unspoken, and it is not
    sent again, because what was already spoken would then be heard twice. A
    stream that Soniox retires before it spoke still logs only a debug line,
    since its text is sent again on a new stream;
  - Soniox ends a stream with `terminated` before `audio_end`, while that
    stream had received text. A stream that got no text had nothing to lose
    and gives no warning;
  - a request fails, for example when Soniox retires the same text twice
    before any of it was spoken. The warning names the reason.
- No warning holds the text of the reply. The first three tell how far the
  stream got, in sizes and flags only: the bytes of audio received, the
  characters of text sent and whether `text_end` was sent, plus Soniox's
  `request_id` when Soniox sent one.
- Only the log changes: with the same options Soniox gets the same requests
  as from `0.3.1-mirror657.3`.

## 0.3.1-mirror657.3 (2026-12-13)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.2`.

### Added

- Ten settings are now also entities on the integration's device, in the
  category "configuration". The **Configure** screen is for administrators
  only; an entity can be read and set by every user who may control entities,
  from a panel on the wall for example, and by an automation.
  - Speech output: *Voice* (select), *Speaking speed* (number, within the
    range of the model) and *Shorter pauses* (switch).
  - Speech input: *Longest wait after speech*, *Faster end of speech*,
    *End-of-speech sensitivity* and *Maximum command length* (numbers),
    *Identify the spoken language*, *Keep listening after a wake-word
    leftover* and *Live words* (switches).
  - The options of the config entry stay the only place where a setting is
    kept, so the screen and the entities always show the same values.
  - The state of *Voice* is the voice's id. Its attribute `voices` gives the
    name, gender, accent, character, description and a ready label for each
    id. A saved voice that Soniox no longer lists stays the state, marked
    `"available": false`.
  - *Speaking speed* and *Shorter pauses* are unavailable while the chosen
    model does not support them.
  - The names are in English and Dutch.
- `stt_mqtt_satellites`, *Live words only from these voice devices* (empty by
  default). With one or more Assist satellites chosen, only what is spoken to
  them is published. For another satellite, a browser or a phone nothing goes
  out at all, not even a `start` or an `end`. Empty means everybody, as before.
  - Home Assistant does not tell a speech-to-text entity who speaks. The
    integration finds it in inner parts of Home Assistant: the conversation of
    the running task and the events of the last pipeline runs. When a release
    changes those, nothing is published, the log says why, once, and the
    command goes on as always.
  - A chosen satellite stays chosen when its entity id changes.
- `tts_reduce_silence` (off by default): Soniox's `reduce_silence`, shorter
  pauses between the words. It is sent only when Soniox's list of models says
  that the chosen model supports it, because Soniox refuses the request
  otherwise. A single text-to-speech request can ask for it with the option
  `reduce_silence`.
- `endpoint_sensitivity` (-1 to 1, default 0): how easily Soniox takes a pause
  for the end of speech. 0 is Soniox's own default and is not sent.

### Changed

- The API key goes with the WebSocket connection, in its `Authorization`
  header, and no longer in the first message. From **15 January 2027** Soniox
  [refuses a connection that sends the key the old way](https://docs.soniox.com/authentication/migrate-websocket-authentication)
  with error 401. From that day on `0.3.1-mirror657.2` and older neither hear
  nor speak.
- When Soniox refuses a connection for speech output, because of the key or
  because too many connections are open, the reply fails with Soniox's reason.
  Before, the log could only say that the connection was closed.
- One word that answers a question of the assistant, such as "Ja." or "No.",
  ends the turn at once; *Keep listening after a wake-word leftover* no longer
  waits for more after it. The turn counts as an answer when the assistant's
  last words in that conversation end in a question mark, the rule by which Home
  Assistant opens the microphone again without a wake word.
- A changed setting no longer reloads the integration; it counts from the next
  request on. Before, every change took the speech entities away for a moment
  and cut off a reply that was being spoken. A voice turn or a reply that is
  running keeps the values it started with. Only another model still takes a
  reload, and a voice that Soniox added since the integration was loaded.
- The **Configure** screen no longer undoes a change that was made elsewhere
  while it was open: a field that was left alone keeps the newest value.
- An endpoint delay, latency level or maximum command length that was stored
  outside its range, by hand, counts as the nearest value inside it.
- An update changes no stored option, and with the same options Soniox gets
  the same requests as from `0.3.1-mirror657.2`, apart from the place of the
  API key.

### Fixed

- A reply could stay silent, without an error, when Soniox closed its speech
  stream (a time-out) in the moment in which the text of the reply ended. The
  text is now spoken on a new stream, as when that happens earlier in a reply.
  Upstream's 0.3.1 has this fault too.

## 0.3.1-mirror657.2 (2026-12-12)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of `0.3.1-mirror657.1`.

### Added

- Live words over MQTT. With the new `stt_mqtt_live_words` option (off by
  default), the realtime Speech-to-Text entity publishes the words Soniox
  hears so far while the user speaks, through Home Assistant's own MQTT
  integration, on the topic of the new `stt_mqtt_topic` option (default
  `soniox/live`). A display can then show the words from the session Home
  Assistant already runs, instead of opening a second Soniox session with a
  key of its own and paying for the same audio twice.
  - Each session publishes small JSON messages: a `start`, its current text
    and an `end`. The text holds the final tokens plus the current non-final
    ones, joined as the transcript is, and goes out at most every 100 ms; a
    change inside that window still goes out when it closes. The `end` comes
    on every exit path, also on an error or a cancelled turn, and carries the
    transcript the session returns and the reason it ended. The README's fork
    section gives the format.
  - The messages use QoS 0 and no retain flag. They carry text only, never
    audio.
  - Nothing is published while MQTT is not set up, and the async entity never
    publishes. A broker that fails or hangs never delays or fails the turn:
    one background task per session publishes, and a refused message logs one
    debug line, `Soniox live words not published on …`.
- The options form refuses a topic with the wildcards `+` or `#`, or one that
  starts with `$`, and saves `soniox/live` for an empty topic.

### Changed

- `manifest.json` lists `mqtt` in `after_dependencies`, so where MQTT is set
  up it is loaded before this integration. The integration still works
  without MQTT.

## 0.3.1-mirror657.1 (2026-12-12)

> Fork release of [SixFive7/ha-soniox](https://github.com/SixFive7/ha-soniox),
> branch `mirror657`, on top of TomGrozev/ha-soniox 0.3.1.

### Added

- Soniox alone can now decide when the user has finished speaking. With the
  new `stt_soniox_ends_turn` option (default on), the realtime Speech-to-Text
  entity reports `requires_external_vad=False` in its `audio_processing`, so
  Home Assistant 2026.5 and newer runs no silence detection of its own for it.
  Before, Home Assistant's VAD kept running beside Soniox's endpoint detection
  and ended the turn after 0.7 s of silence by default; whichever fired first
  won, so a pause mid-sentence cut the user off. The async entity, and a
  realtime entity set to an async model, keep Home Assistant's VAD. Turning
  the option off restores the 0.3.1 behaviour; older Home Assistant versions
  ignore the flag.
- `stt_max_command_seconds` (5–60 s, default 15, the timeout of Home
  Assistant's own VAD): while Soniox ends the turn, the session ends the audio
  after this much audio, so a turn that never reaches an endpoint (a TV
  talking, for example) still ends, with the words Soniox heard. If Soniox
  then does not finish within 10 s, the turn ends with the words it had
  already finalized instead of an error.
- `stt_wake_word_guard` (default on): while Soniox ends the turn, an endpoint
  whose whole transcript is one word of at most four letters or digits, ending
  within the first 1.5 s of audio (typically the tail of the wake word, such
  as "Ja."), does not end the turn; an endpoint before any word does not
  either. If nothing more is said within the STT endpoint max delay, the turn
  ends with that word, so a one-word reply still works. The word stays in the
  transcript. See
  [kororos/ha-soniox#1](https://github.com/kororos/ha-soniox/issues/1).
- The end-of-speech debug line names two new reasons,
  `(max command length reached)` and
  `(no more speech after a wake-word leftover)`, and an ignored endpoint logs
  one debug line.

## 0.3.1 (2026-11-21)

### Fixed

- The integration manifest no longer carries an unrecognised `homeassistant`
  key, which made hassfest reject the repository. The minimum Home Assistant
  version stays declared in `hacs.json`.

## 0.3.0 (2026-11-21)

> This repository is Tom Grozev's fork of
> [FrancescoMasaia/ha-soniox](https://github.com/FrancescoMasaia/ha-soniox),
> continued with significant changes. Entries below the 0.1.x history are
> from this fork.

### Added

- An Assist turn now ends as soon as Soniox endpoint detection sends `<end>`,
  instead of waiting for Home Assistant's VAD to close the audio stream. Two
  new options tune the detector: `max_endpoint_delay_ms` (500–3000 ms, default
  2000) and `endpoint_latency_adjustment_level` (0–3, default 0). With debug
  logging on, each realtime STT session logs the time from the last audio
  chunk to the transcript as `Soniox STT transcript … ms after the last audio
  chunk (endpoint detected)` or `(audio stream ended)`.
- Realtime STT can now send the names and aliases of entities exposed to
  Assist, plus area and floor names, to Soniox as context terms so commands
  such as "turn on the kitchen lights" recognise them. The `stt_home_context`
  option is off by default because it sends home data to Soniox.
- The config entry now offers a diagnostics download for bug reports. It
  contains the options, the region and the model and voice counts of the TTS
  catalog, with the API key redacted.

### Changed

- Voice satellites such as Voice PE keep their replies out of Home Assistant's
  ffmpeg step: the TTS entity now declares the preferred sample channel, sample
  size and bitrate options, and sends the sample rate to Soniox for every
  format, not only wav and pcm. An MP3 or AAC client's requested bitrate is
  forwarded too. Soniox output stays mono 16-bit, so a stereo request still
  gets mono.
- New installs and migrated legacy entries now use Soniox STT v6
  (`stt-rt-v6`, `stt-async-v6`); v5 is deprecated and removed on
  December 15, 2026. Existing entries keep their saved STT model, and Soniox
  routes v5 requests to v6 after that date.
- The TTS model dropdown no longer offers `tts-rt-v1`, which Soniox removed
  on August 31, 2026. Entries still saved on it keep working and are not
  changed.
- Setup now fetches the TTS model and voice catalogs concurrently, so a
  restart costs one round trip instead of two.

### Fixed

- A pipeline that replies with a TTS engine other than Soniox no longer opens
  a Soniox TTS connection when its Soniox speech-to-text starts. The
  speculative warm-up now runs only when an Assist pipeline pairs the Soniox
  speech-to-text entity with the Soniox text-to-speech entity of the same
  config entry, so a reply from another engine leaves no unused socket open.
- A Soniox realtime STT session that keeps its socket open without sending a
  final reply no longer hangs the Assist turn. The wait after the audio ends is
  now capped at 10 seconds; a stalled session returns an STT error and logs one
  line that names the Soniox STT session.
- Streaming TTS no longer stays silent until the whole LLM reply is in. Soniox's
  tts-rt-v2 model holds back text under about 80 characters until more text or
  `text_end` arrives, so a short opening sentence ("Let me check the garage
  sensor for you.") followed by a tool call played nothing until the answer was
  complete. When the text pauses for 250 ms at a sentence end (`.`, `!`, `?` or
  `…`, optionally followed by closing quotes or brackets), the integration now
  ends that Soniox stream and opens a fresh one for the next text. Text that
  arrives faster stays on one stream. With debug logging on, each early end
  logs `text paused at a sentence end; text_end on stream …`, and the
  `first audio frame … after first text` line shows the shorter wait.
- When Soniox is unreachable at startup, setup now asks Home Assistant to
  retry instead of leaving STT and TTS unavailable until the user reloads the
  integration. Once Soniox answers, the scheduled retry loads the entry.
- A 401 from Soniox at setup now starts a reauthentication flow, so the user
  can enter a new API key without removing and re-adding the entry.
