"""Where a turn comes from: which voice device, and whether it is an answer.

Home Assistant does not tell a speech-to-text entity who speaks, nor what was
said before. It does keep the conversation in the context of the running task,
the events of the last pipeline runs, and what was said in each conversation.
The first event of a run names its conversation and, when an Assist satellite
started the run, that satellite; a run of a browser or of the phone app has none.

These are inner parts of Home Assistant, which any release can change. So nothing
is guessed here: what does not look as expected raises UnknownOrigin.
"""

from __future__ import annotations

from collections.abc import Collection

from homeassistant.core import HomeAssistant


class UnknownOrigin(Exception):
    """Home Assistant does not show where a turn comes from."""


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
        raise UnknownOrigin(f"its conversations look different ({err!r})") from err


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
        raise UnknownOrigin(f"its pipeline runs look different ({err!r})") from err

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
