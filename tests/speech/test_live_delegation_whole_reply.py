"""Live-voice results said whole (``speech.voice.live_delegation``): the cleaned reply word for
word, in sentence-sized hand-offs a barge-in can stop between, with no pointer to the chat. Only a
very long reply (or one past ``voice.max_spoken_words``) pauses on ``KEEP_GOING_PROMPT``; the rest
is then said verbatim after the user's yes, with no new Hermes turn."""

from __future__ import annotations

import json

import pytest

from speech.voice import live_delegation as ld
from speech.voice.live_delegation import (
    KEEP_GOING_PROMPT,
    LONG_REPLY_PAUSE_WORDS,
    PAUSE_MIN_REST_WORDS,
    SPOKEN_HANDOFF_WORDS,
    LiveDelegationController,
    closing_ask,
    is_continue_reply,
    is_decline_reply,
    max_spoken_words,
    spoken_handoffs,
    spoken_reply,
    spoken_segments,
    spoken_text,
)


class _Session:
    alive = True
    last_response_spoke = True

    def __init__(self, config=None):
        self.outputs: list[tuple[str, dict, bool]] = []
        self.spoken: list[str] = []
        self.notes: list[str] = []
        if config is not None:
            self.config = config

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
        return len(texts)


class _Config:
    def __init__(self, voice):
        self.voice = voice


def _sentences(count: int, word: str = "Bike") -> str:
    # 11 words each.
    return " ".join(f"{word} {i} has a range of {i}0 miles on flat roads." for i in range(1, count + 1))


def _long_reply() -> str:
    """About 450 words in three sections with a closing question."""
    return (f"## Range\n\n{_sentences(14)}\n\n## Weight\n\n{_sentences(14, 'Frame')}\n\n"
            f"## Price\n\n{_sentences(12, 'Model')}\n\nWhich one would you like?")


def _words(text: str) -> list[str]:
    return text.split()


def _ask(ctrl, request="compare e-bikes"):
    ctrl.on_function_call("ask_hermes", "c1", json.dumps({"request": request}))


@pytest.fixture(autouse=True)
def _no_dedupe(monkeypatch):
    """Each yes in a test is a new yes (the real dedupe window is covered by its own test)."""
    monkeypatch.setattr(ld, "CONTINUE_DEDUPE_S", 0.0)


# --- the reply as said ---------------------------------------------------------------------------

def test_a_short_reply_is_said_whole_and_unchanged():
    reply = "Your next meeting is at 3 PM with the design team."
    assert spoken_reply(reply) == reply
    assert spoken_segments(reply) == [[reply]]


def test_a_150_word_reply_is_said_whole_with_no_pause_and_no_chat_pointer():
    reply = f"{_sentences(15)} Want me to book a test ride?"
    assert len(_words(reply)) >= 150
    said = spoken_reply(reply)
    assert said == " ".join(_words(reply))
    assert "chat" not in said.lower() and KEEP_GOING_PROMPT not in said


def test_a_reply_up_to_the_pause_limit_is_never_paused():
    reply = _sentences(LONG_REPLY_PAUSE_WORDS // 11)
    assert LONG_REPLY_PAUSE_WORDS - 11 < len(_words(reply)) <= LONG_REPLY_PAUSE_WORDS
    assert len(spoken_segments(reply)) == 1


def test_markdown_and_code_are_not_said_but_every_fact_is():
    reply = "**Bike 1** costs $1,200.\n\n```python\nprint('x')\n```\n\n- It weighs 50 pounds."
    said = spoken_text(reply)
    assert "**" not in said and "print" not in said and "```" not in said
    assert "$1,200" in said and "50 pounds" in said


def test_handoffs_are_whole_sentences_of_bounded_size_with_every_word_once():
    sentences = [s for seg in spoken_segments(_sentences(20)) for s in seg]
    handoffs = spoken_handoffs(sentences)
    assert len(handoffs) > 1
    assert _words(" ".join(handoffs)) == _words(" ".join(sentences))
    for handoff in handoffs:
        assert len(_words(handoff)) <= SPOKEN_HANDOFF_WORDS
        assert handoff.endswith(".")


def test_a_sentence_longer_than_a_handoff_is_a_handoff_of_its_own():
    long_sentence = " ".join(["word"] * (SPOKEN_HANDOFF_WORDS + 7)) + "."
    handoffs = spoken_handoffs(["Short one.", long_sentence, "Another."])
    assert handoffs == ["Short one.", long_sentence, "Another."]


# --- the one pause on a very long reply ----------------------------------------------------------

def test_a_very_long_reply_pauses_once_at_a_section_break():
    reply = _long_reply()
    segments = spoken_segments(reply)
    assert len(segments) == 2
    assert segments[1][0] in {"Weight.", "Price."}  # the pause sits at a heading, not mid-section
    assert sum(len(_words(s)) for s in segments[1]) >= PAUSE_MIN_REST_WORDS


def test_the_segments_are_an_exact_slice_of_the_reply_no_word_lost_or_repeated():
    for reply in (_long_reply(), _sentences(60), f"{_sentences(30)}\n\n{_sentences(30, 'Frame')}"):
        for cap in (0, 40, 60, 100):
            joined = " ".join(s for seg in spoken_segments(reply, cap) for s in seg)
            assert _words(joined) == _words(spoken_text(reply)), (cap, reply[:30])


def test_the_first_thing_said_ends_on_the_keep_going_question():
    said = spoken_reply(_long_reply())
    assert said.endswith(KEEP_GOING_PROMPT)
    assert "chat" not in said.lower()


def test_no_section_break_pauses_at_the_first_sentence_end_past_the_limit():
    segments = spoken_segments(_sentences(40))  # 440 words, one paragraph
    first = sum(len(_words(s)) for s in segments[0])
    assert len(segments) == 2 and LONG_REPLY_PAUSE_WORDS <= first < LONG_REPLY_PAUSE_WORDS + 11


def test_a_pause_that_would_leave_only_a_sentence_or_two_is_skipped():
    reply = _sentences(LONG_REPLY_PAUSE_WORDS // 11 + 3)  # about 30 words over: too little to ask about
    assert len(spoken_segments(reply)) == 1


def test_max_spoken_words_pauses_before_every_caps_worth():
    segments = spoken_segments(_sentences(30), 60)
    sizes = [sum(len(_words(s)) for s in seg) for seg in segments]
    assert len(segments) >= 3 and all(60 <= size < 60 + 11 for size in sizes[:-1])


@pytest.mark.parametrize("voice,expected", [
    ({}, 0), ({"max_spoken_words": 0}, 0), ({"max_spoken_words": 120}, 120),
    ({"max_spoken_words": "80"}, 80), ({"max_spoken_words": "lots"}, 0),
    ({"max_spoken_words": -5}, 0), (None, 0),
])
def test_max_spoken_words_reads_the_voice_config(voice, expected):
    assert max_spoken_words(voice) == expected


def test_the_closing_question_is_found():
    assert closing_ask(_long_reply()) == "Which one would you like?"
    assert closing_ask("Done. Tell me which you prefer.") == "Tell me which you prefer."
    assert closing_ask("That is all.") == ""


# --- the controller ------------------------------------------------------------------------------

def test_controller_says_a_150_word_result_whole_in_handoffs():
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    reply = f"{_sentences(15)} Which one would you like?"
    assert ctrl.on_turn_complete("compare e-bikes", reply)
    assert len(session.spoken) > 1
    assert " ".join(session.spoken) == " ".join(_words(reply))
    assert not ctrl.rest_pending
    assert "result was just said" in session.notes[-1]


def test_controller_pauses_a_very_long_result_and_says_the_rest_only_after_yes():
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    reply = _long_reply()
    assert ctrl.on_turn_complete("compare e-bikes", reply)
    first = list(session.spoken)
    assert first[-1].endswith(KEEP_GOING_PROMPT) and ctrl.rest_pending
    assert not ctrl.on_user_transcript("hmm what was bike three again")  # not an answer: nothing said
    assert session.spoken == first
    assert ctrl.on_user_transcript("Yes, go on.")
    rest = session.spoken[len(first):]
    assert rest and not ctrl.rest_pending and runner.submitted == ["compare e-bikes"]  # no new turn
    said = " ".join(first + rest).replace(f" {KEEP_GOING_PROMPT}", "")
    assert _words(said) == _words(spoken_text(reply))
    assert rest[-1].endswith("Which one would you like?")
    assert "whole result has now been said" in session.notes[-1]


def test_a_yes_handed_off_by_the_voice_says_the_rest_with_no_hermes_turn():
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _long_reply())
    before = len(session.spoken)
    ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "keep going"}))
    assert session.outputs[-1] == ("c2", {"status": "said"}, False)
    assert len(session.spoken) > before and runner.submitted == ["compare e-bikes"]


def test_the_same_yes_heard_twice_says_the_rest_once(monkeypatch):
    monkeypatch.setattr(ld, "CONTINUE_DEDUPE_S", 60.0)
    clock = [1_000.0]
    monkeypatch.setattr(ld.time, "monotonic", lambda: clock[0])
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner, max_words=60)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _sentences(30))
    clock[0] += 120.0  # the user answers well after the first part
    assert ctrl.on_user_transcript("yes")
    after_yes = len(session.spoken)
    ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "keep going"}))  # same yes
    assert len(session.spoken) == after_yes and runner.submitted == ["compare e-bikes"]


def test_a_no_drops_the_rest_but_still_says_the_closing_question():
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _long_reply())
    assert ctrl.on_user_transcript("no thanks")
    assert not ctrl.rest_pending and session.spoken[-1] == "Which one would you like?"


@pytest.mark.parametrize("clear", ["new task", "steer", "cancel", "reset"])
def test_a_new_task_steer_cancel_or_reset_clears_the_rest(clear):
    session, runner = _Session(), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _long_reply())
    assert ctrl.rest_pending
    if clear == "new task":
        ctrl.on_function_call("ask_hermes", "c2", json.dumps({"request": "what is the weather tomorrow"}))
        assert runner.submitted[-1] == "what is the weather tomorrow"
    elif clear == "steer":
        ctrl.on_function_call("steer_hermes", "c2", json.dumps({"message": "only the cheap ones"}))
    elif clear == "cancel":
        ctrl.on_function_call("cancel_hermes", "c2", "{}")
    else:
        ctrl.reset()
    assert not ctrl.rest_pending
    spoken = len(session.spoken)
    assert not ctrl.on_user_transcript("yes")
    assert len(session.spoken) == spoken


def test_the_controller_reads_max_spoken_words_from_the_session_config():
    session, runner = _Session(_Config({"max_spoken_words": 60})), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _sentences(20))  # 220 words: under the default limit
    assert ctrl.rest_pending and session.spoken[-1].endswith(KEEP_GOING_PROMPT)


def test_no_cap_in_config_says_a_220_word_reply_whole():
    session, runner = _Session(_Config({"max_spoken_words": 0})), _Runner()
    ctrl = LiveDelegationController(session, runner)
    _ask(ctrl)
    ctrl.on_turn_complete("compare e-bikes", _sentences(20))
    assert not ctrl.rest_pending and KEEP_GOING_PROMPT not in " ".join(session.spoken)


@pytest.mark.parametrize("text", ["yes", "Yeah, go on.", "next", "keep going", "sure, continue please",
                                  "go ahead", "OK"])
def test_continue_replies(text):
    assert is_continue_reply(text)


@pytest.mark.parametrize("text", ["yes but only the cheap ones", "what is the weather", "no", "",
                                  "go to the store and buy milk"])
def test_not_continue_replies(text):
    assert not is_continue_reply(text)


@pytest.mark.parametrize("text", ["no", "No thanks.", "nope, that's fine", "stop", "skip it"])
def test_decline_replies(text):
    assert is_decline_reply(text)


def test_no_phrase_points_to_the_chat_anywhere_in_the_module():
    source = open(ld.__file__, encoding="utf-8").read()
    assert "full answer is in the chat" not in source.lower()
    assert "Want the next part?" not in source
