"""Long live-voice results as a dialogue (``speech.voice.live_delegation``): split at sentence
breaks into parts of about ``SPOKEN_PART_WORDS`` words, each an exact slice of the cleaned reply,
the next part said only after the user's yes and with no new Hermes turn."""

from __future__ import annotations

import json

import pytest

from speech.voice import live_delegation as ld
from speech.voice.live_delegation import (
    LAST_PART_LEAD,
    NEXT_PART_PROMPT,
    SPOKEN_PART_WORDS,
    SPOKEN_WORD_CAP,
    LiveDelegationController,
    is_continue_reply,
    is_decline_reply,
    spoken_parts,
    spoken_reply,
)


class _Session:
    alive = True
    last_response_spoke = True

    def __init__(self):
        self.outputs: list[tuple[str, dict, bool]] = []
        self.spoken: list[str] = []
        self.notes: list[str] = []

    def send_function_output(self, call_id, output, *, respond=True):
        self.outputs.append((call_id, output, respond))

    def speak_verbatim(self, text):
        self.spoken.append(text)
        return True

    def system_note(self, text):
        self.notes.append(text)
        return True


class _Runner:
    def __init__(self):
        self.submitted: list[str] = []
        self.interrupts = 0
        self.withdrawn: list[str] = []

    def submit(self, task):
        self.submitted.append(task)
        return True

    def interrupt(self):
        self.interrupts += 1

    def is_busy(self):
        return False

    def is_queue_empty(self):
        return True

    def withdraw(self, texts):
        self.withdrawn.extend(texts)


def _bikes(n: int, question: bool = True) -> str:
    body = " ".join(f"Bike {i} has a range of {i}0 miles and weighs {i}5 pounds." for i in range(1, n + 1))
    return f"{body} Which one would you like?" if question else body


@pytest.fixture
def clock(monkeypatch):
    """A controllable monotonic clock: each yes lands well after the previous part started."""
    now = [1000.0]
    monkeypatch.setattr(ld.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def done(clock):
    """A controller whose task just finished with a 173-word result (three parts)."""
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    ctrl.on_function_call("ask_hermes", "c1", json.dumps({"request": "compare the e-bikes"}))
    assert ctrl.on_turn_complete("compare the e-bikes", _bikes(14))
    return ctrl, session, runner, clock


def _later(clock, seconds: float = 30.0) -> None:
    clock[0] += seconds


# --- splitting ------------------------------------------------------------------------------


def test_a_short_reply_is_left_unchanged():
    reply = "There are **two** files: `a.txt` and b.md. Want me to open one?"
    assert spoken_parts(reply) == ["There are two files: a.txt and b.md. Want me to open one?"]
    assert spoken_reply(reply) == "There are two files: a.txt and b.md. Want me to open one?"
    assert NEXT_PART_PROMPT not in spoken_reply(reply) and LAST_PART_LEAD not in spoken_reply(reply)


def test_a_reply_up_to_the_cap_is_one_part():
    reply = " ".join(["word"] * (SPOKEN_WORD_CAP - 1)) + " end."
    assert len(spoken_parts(reply)) == 1


@pytest.mark.parametrize("n", [8, 14, 25, 40])
def test_parts_are_about_sixty_words_and_split_at_sentence_breaks(n):
    parts = spoken_parts(_bikes(n))
    assert len(parts) >= 2
    for part in parts:
        assert len(part.split()) <= SPOKEN_WORD_CAP
        assert part.endswith((".", "?", "!"))  # never mid-sentence
    for part in parts[:-1]:
        assert SPOKEN_PART_WORDS * 2 // 3 <= len(part.split()) <= SPOKEN_PART_WORDS


@pytest.mark.parametrize("reply", [
    _bikes(14),
    _bikes(30, question=False),
    "## Plan\n\n- **First** step costs $3.50 today.\n- Second step.\n\n" + _bikes(12),
    " ".join(f"item{i}," for i in range(200)) + " and that is the list.",
    "One. " * 120,
])
def test_parts_lose_and_repeat_no_word(reply):
    parts = spoken_parts(reply)
    assert " ".join(parts).split() == ld._speech_text(reply).split()


def test_one_long_run_on_sentence_is_split_into_capped_pieces():
    reply = " ".join(f"item{i}," for i in range(200)) + " end."
    parts = spoken_parts(reply)
    assert len(parts) >= 3
    assert all(len(p.split()) <= SPOKEN_WORD_CAP for p in parts)


def test_the_closing_question_is_kept_in_the_last_part():
    parts = spoken_parts(_bikes(14))
    assert parts[-1].endswith("Which one would you like?")


def test_a_short_tail_joins_the_part_before_it():
    reply = _bikes(6) + " " + _bikes(1, question=False).replace("Bike 1", "Bike 7")  # 72 + 12 words
    reply += " " + " ".join(f"Note {i} is here." for i in range(1, 4))
    parts = spoken_parts(reply)
    assert all(len(p.split()) >= SPOKEN_PART_WORDS // 2 for p in parts)


def test_markdown_stripping_still_applies_to_every_part():
    reply = "**Bold** start. " + _bikes(14) + " See `notes.md` for the [details](https://example.com/x)."
    parts = spoken_parts(reply)
    assert not any("**" in p or "`" in p or "](" in p or "https://" in p for p in parts)


# --- the yes/no answer ----------------------------------------------------------------------


@pytest.mark.parametrize("said", ["Yes.", "yes please", "Next", "Go on.", "Yeah, go ahead.", "Sure",
                                  "keep going", "Next part, please.", "OK", "continue"])
def test_a_yes_to_the_next_part(said):
    assert is_continue_reply(said) and not is_decline_reply(said)


@pytest.mark.parametrize("said", ["No.", "no thanks", "Nope, that's fine.", "That's enough", "stop"])
def test_a_no_to_the_next_part(said):
    assert is_decline_reply(said) and not is_continue_reply(said)


@pytest.mark.parametrize("said", ["What's the weather in Austin?", "yes, and also book a table",
                                  "Go to the store and buy milk", "", "the next one is Friday then"])
def test_other_utterances_are_neither(said):
    assert not is_continue_reply(said)


# --- the dialogue ---------------------------------------------------------------------------


def test_part_one_ends_on_the_question_and_part_two_waits_for_a_yes(done):
    ctrl, session, runner, clock = done
    parts = spoken_parts(_bikes(14))
    assert session.spoken == [f"{parts[0]} {NEXT_PART_PROMPT}"]
    assert ctrl.parts_pending
    _later(clock)
    assert len(session.spoken) == 1  # time alone says nothing more

    assert ctrl.on_user_transcript("Yes.")
    assert session.spoken[-1] == f"{parts[1]} {NEXT_PART_PROMPT}"
    _later(clock)
    assert ctrl.on_user_transcript("go on")
    assert session.spoken[-1] == f"{LAST_PART_LEAD} {parts[2]}"
    assert not ctrl.parts_pending
    assert runner.submitted == ["compare the e-bikes"]  # no new Hermes turn for any part
    assert "the whole result has now been said" in session.notes[-1]


def test_every_spoken_part_is_an_exact_slice_of_the_reply(done):
    ctrl, session, _runner, clock = done
    while ctrl.parts_pending:
        _later(clock)
        assert ctrl.on_user_transcript("next")
    said = " ".join(session.spoken).replace(NEXT_PART_PROMPT, " ").replace(LAST_PART_LEAD, " ")
    assert said.split() == ld._speech_text(_bikes(14)).split()


def test_a_yes_handed_off_by_the_voice_says_the_next_part_without_a_hermes_turn(done):
    ctrl, session, runner, clock = done
    _later(clock)
    ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "next part"}))
    assert runner.submitted == ["compare the e-bikes"]
    assert session.outputs[-1] == ("c2", {"status": "said"}, False)
    assert len(session.spoken) == 2 and session.spoken[-1].endswith(NEXT_PART_PROMPT)


def test_the_same_yes_heard_twice_says_one_part(done):
    ctrl, session, runner, clock = done
    _later(clock)
    assert ctrl.on_user_transcript("Yes, go on.")  # the transcript
    _later(clock, 1.0)
    ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "Continue with the next part."}))
    assert len(session.spoken) == 2 and runner.submitted == ["compare the e-bikes"]


def test_a_no_drops_the_rest(done):
    ctrl, session, _runner, clock = done
    _later(clock)
    assert ctrl.on_user_transcript("No thanks.")
    assert not ctrl.parts_pending
    _later(clock)
    assert not ctrl.on_user_transcript("yes")
    assert len(session.spoken) == 1


def test_a_new_task_clears_the_remainder(done):
    ctrl, session, runner, clock = done
    _later(clock)
    ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "what's the weather in Austin"}))
    assert not ctrl.parts_pending
    assert runner.submitted[-1] == "what's the weather in Austin"
    _later(clock)
    assert not ctrl.on_user_transcript("yes")
    assert len(session.spoken) == 1


def test_a_cancel_clears_the_remainder(done):
    ctrl, session, _runner, clock = done
    _later(clock)
    ctrl.on_function_call("cancel_hermes", "c2", "{}")
    assert not ctrl.parts_pending
    assert session.outputs[-1] == ("c2", {"status": "cancelled"}, True)
    _later(clock)
    assert not ctrl.on_user_transcript("next")
    assert len(session.spoken) == 1


def test_a_steer_clears_the_remainder(done):
    ctrl, _session, _runner, clock = done
    _later(clock)
    ctrl.on_function_call("steer_hermes", "c2", json.dumps({"message": "only the ones under 50 pounds"}))
    assert not ctrl.parts_pending


def test_a_session_reset_clears_the_remainder(done):
    ctrl, _session, _runner, _clock = done
    ctrl.reset()
    assert not ctrl.parts_pending


def test_an_unrelated_utterance_keeps_the_remainder(done):
    ctrl, session, _runner, clock = done
    _later(clock)
    assert not ctrl.on_user_transcript("Hmm, interesting.")
    assert ctrl.parts_pending and len(session.spoken) == 1


def test_a_short_result_sets_no_remainder(clock):
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    ctrl.on_function_call("ask_hermes", "c1", json.dumps({"request": "list the files"}))
    assert ctrl.on_turn_complete("list the files", "Two files: a and b.")
    assert session.spoken == ["Two files: a and b."] and not ctrl.parts_pending
    _later(clock)
    assert not ctrl.on_user_transcript("yes")


def test_a_part_the_ended_session_cannot_say_drops_the_rest(done):
    ctrl, session, _runner, clock = done
    session.speak_verbatim = lambda text: False
    _later(clock)
    assert not ctrl.continue_reply()
    assert not ctrl.parts_pending


def test_an_ended_session_hands_a_long_result_back_to_the_surface(clock):
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    ctrl.on_function_call("ask_hermes", "c1", json.dumps({"request": "compare the e-bikes"}))
    session.speak_verbatim = lambda text: False
    assert not ctrl.on_turn_complete("compare the e-bikes", _bikes(14))
    assert not ctrl.parts_pending
