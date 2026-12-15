"""Where a turn comes from: which voice device, and whether it is an answer.

Home Assistant does not tell a speech-to-text entity who speaks, nor what was
said before, and it does not tell a text-to-speech entity for whom it speaks.
It does keep the conversation in the context of the running task, the events of
the last pipeline runs, and what was said in each conversation. The first event
of a run names its conversation and, when an Assist satellite started the run,
that satellite; a run of a browser or of the phone app has none.

These are inner parts of Home Assistant, which any release can change. So nothing
is guessed here: what does not look as expected raises LooksDifferent, a kind
of UnknownOrigin.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection

from homeassistant.core import HomeAssistant

# How many runs that asked for their own reply are remembered. Home Assistant
# keeps the events of the last 10 runs of each pipeline, and a run counts only
# while it speaks.
CLAIMED_RUNS = 32
# Kept by Home Assistant, not by an entity: a reload of the entry makes a new
# entity while a run may still be speaking. A plain key, since HassKey is one of
# Home Assistant's inner parts, which this file imports only where it uses them.
_CLAIMED_RUNS = "soniox_claimed_runs"


class UnknownOrigin(Exception):
    """Home Assistant does not show where a turn comes from."""


class LooksDifferent(UnknownOrigin):
    """Home Assistant's inner parts do not look as this integration expects."""


def answers_a_question(hass: HomeAssistant) -> bool:
    """Return True when the assistant's last words in this conversation ask something.

    To be called in the task that asks for speech-to-text. Home Assistant opens
    the microphone again by the same rule, without a wake word.
    """
    try:
        # Imported here, so that the integration still loads when Home Assistant
        # drops one of them.
        from homeassistant.helpers.chat_session import current_session

        if (session := current_session.get()) is None:
            return False
        from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

        # Home Assistant has no log before the first words of a conversation.
        chat_log = hass.data.get(DATA_CHAT_LOGS, {}).get(session.conversation_id)
        return chat_log is not None and chat_log.continue_conversation is True
    except Exception as err:  # whatever Home Assistant changed
        raise LooksDifferent(f"its conversations look different ({err!r})") from err


def speaking_satellite(hass: HomeAssistant, wanted: Collection[str]) -> str | None:
    """Return the satellite whose pipeline run asks for speech-to-text now.

    To be called in the task that asks. None stands for a request that surely
    comes from none of the wanted satellites, such as that of a browser.
    """
    try:
        # Imported here, so that the integration still loads when Home Assistant
        # drops one of them.
        from homeassistant.components.assist_pipeline.pipeline import (
            KEY_ASSIST_PIPELINE,
        )
        from homeassistant.helpers.chat_session import current_session

        session = current_session.get()
        # The conversation and the satellite of every run that is listening.
        listening: list[tuple[str, str | None]] = []
        for runs in hass.data[KEY_ASSIST_PIPELINE].pipeline_debug.values():
            for run in runs.values():
                events = {event.type: event.data for event in run.events}
                if "stt-start" in events and not events.keys() & {"stt-end", "run-end"}:
                    start = events["run-start"]
                    listening.append(
                        (start["conversation_id"], start.get("satellite_id"))
                    )
        speaking = {
            satellite
            for conversation, satellite in listening
            if session is not None and conversation == session.conversation_id
        }
    except Exception as err:  # whatever Home Assistant changed
        raise LooksDifferent(f"its pipeline runs look different ({err!r})") from err

    if len(speaking) > 1:
        raise UnknownOrigin("several devices speak in the same conversation")
    satellite = next(iter(speaking), None)
    if satellite is not None:
        return satellite
    # No satellite, as it seems. The state of a satellite is public, so it can
    # check that: a wanted one that is listening must belong to another run.
    others = {satellite for _, satellite in listening} if speaking else set()
    for satellite in wanted:
        state = hass.states.get(satellite)
        if state is not None and state.state == "listening" and satellite not in others:
            raise UnknownOrigin(f"{satellite} is listening, but not found in a run")
    return None


def claimed_runs(hass: HomeAssistant) -> deque[tuple[str, str]]:
    """Return the pipeline runs that asked for their own reply."""
    runs: deque[tuple[str, str]] = hass.data.setdefault(
        _CLAIMED_RUNS, deque(maxlen=CLAIMED_RUNS)
    )
    return runs


def replying_satellite(
    hass: HomeAssistant, engine: str | None, claimed: deque[tuple[str, str]]
) -> str | None:
    """Return the satellite of the pipeline run whose own reply is asked for now.

    To be called where the text-to-speech entity `engine` is asked for audio.
    Home Assistant asks in a task that the pipeline run starts when it hands
    over the reply's text, and a new task begins with the context of the task
    that starts it, so the run's conversation is the current one there too. The
    run has then begun to speak (tts-start, or intent-progress with
    tts_start_streaming when the reply streams while the agent still writes),
    has not ended its speech or itself (tts-end, run-end), and speaks through
    `engine`. None stands for such a run without a satellite, such as that of a
    browser.

    A streamed reply begins while the agent still works, and a tool of the agent
    may then ask for speech in the same conversation (tts.speak, or an
    announcement on another device). The run asks for its own reply before
    that, so the first request claims the run, in `claimed` (claimed_runs),
    and every later request while the run speaks is unknown.
    """
    if "assist_pipeline" not in hass.config.components:
        raise UnknownOrigin("Home Assistant runs no Assist pipelines")
    try:
        # Imported here, so that the integration still loads when Home Assistant
        # drops one of them.
        from homeassistant.components.assist_pipeline import async_get_pipeline
        from homeassistant.components.assist_pipeline.pipeline import (
            KEY_ASSIST_PIPELINE,
        )
        from homeassistant.helpers.chat_session import current_session

        session = current_session.get()
        replying: list[tuple[tuple[str, str], str | None]] = []
        debug = hass.data[KEY_ASSIST_PIPELINE].pipeline_debug
        for pipeline_id, runs in debug.items():
            for run_id, run in runs.items():
                start: dict | None = None
                speaker: str | None = None
                speaks = done = False
                # Every event counts: a run has many intent-progress events.
                for event in run.events:
                    if event.type == "run-start":
                        start = event.data
                    elif event.type == "tts-start":
                        speaks = True
                        speaker = event.data["engine"]
                    elif event.type == "intent-progress" and (event.data or {}).get(
                        "tts_start_streaming"
                    ):
                        speaks = True
                    elif event.type in ("tts-end", "run-end"):
                        done = True
                if (
                    not speaks
                    or done
                    or session is None
                    or start is None
                    or start["conversation_id"] != session.conversation_id
                ):
                    continue
                if speaker is None:
                    # A streamed reply starts before tts-start names the engine.
                    speaker = async_get_pipeline(hass, pipeline_id).tts_engine
                if speaker == engine:
                    replying.append(((pipeline_id, run_id), start.get("satellite_id")))
    except Exception as err:  # whatever Home Assistant changed
        raise LooksDifferent(f"its pipeline runs look different ({err!r})") from err

    if session is None:
        raise UnknownOrigin("the reply belongs to no conversation")
    if not replying:
        raise UnknownOrigin("no run of this conversation speaks through this engine")
    if len(replying) > 1:
        raise UnknownOrigin("several devices speak in the same conversation")
    run, satellite = replying[0]
    if run in claimed:
        raise UnknownOrigin("the run asked for its own reply already")
    claimed.append(run)
    return satellite
