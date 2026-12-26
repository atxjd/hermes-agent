"""Hand-offs from a live voice to Hermes, for surfaces that run the voice in Python.

The live voice (``speech.voice.grok_live_client``) calls the shared hand-off tools
(``speech.voice.live_policy.LIVE_TOOLS``: ``ask_hermes`` / ``steer_hermes`` / ``cancel_hermes``);
this controller turns each call into Hermes turns through a surface-supplied ``TurnRunner`` (the
CLI input queue, the Discord gateway pipeline) and speaks Hermes' answer back word for word, as
the engine's persona promises. It is the Python twin of the Desktop renderer's delegation loop
(``apps/desktop/src/lib/voice-live.ts``): the same tool vocabulary, the same rules.

* A tool call is answered at once (``{"status": "working"}``); the voice gets a turn to restate
  the task only when it handed off without a word.
* A finished turn is spoken verbatim (cleaned for speech), then the voice gets a silent note that
  the task is done and what it said, so "how far along?" is answered honestly.
* A long result is a dialogue, not a cut: it is split at sentence breaks into parts of about
  ``SPOKEN_PART_WORDS`` words, each an exact slice of the cleaned reply. A part with more to come
  ends on ``NEXT_PART_PROMPT``; the next part is said, verbatim and with no new Hermes turn, only
  when the user answers yes (``on_user_transcript``, or a hand-off whose request is just that
  yes). The last part opens with ``LAST_PART_LEAD``. A new task, a steer, a cancel or a no drops
  the parts not yet said; the whole reply stays in the surface's chat transcript.
* Tool progress reaches the voice as silent status notes, never as spoken lines.

From Jaaneek's supervisor controller in #163685, moved onto the shared hand-off tools.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from speech.voice.live_policy import LIVE_TOOLS

logger = logging.getLogger(__name__)

ASK_TOOL, STEER_TOOL, CANCEL_TOOL = (name for name, _description, _args in LIVE_TOOLS)
_TOOL_ARGUMENT = {name: next(iter(args), None) for name, _description, args in LIVE_TOOLS}

# A tracked task whose turn is provably dead (runner idle, queue empty) must be older than this
# before it is dropped; rules out the enqueue → run window.
STALE_TASK_MIN_AGE_S = 30.0
STATUS_NOTE_INTERVAL_S = 12.0
# A reply of up to SPOKEN_WORD_CAP words is spoken whole (a short list plus a question); a longer
# one is spoken as parts of about SPOKEN_PART_WORDS words, split at sentence breaks, the next part
# only after the user says yes. No part runs past SPOKEN_WORD_CAP.
SPOKEN_WORD_CAP = 90
SPOKEN_PART_WORDS = 60
NEXT_PART_PROMPT = "Want the next part?"
LAST_PART_LEAD = "Last part."
# A second yes this soon after a part started is the same yes heard twice (the transcript and the
# voice model's own hand-off of it), never a request for the part after: a part takes longer.
CONTINUE_DEDUPE_S = 6.0
_SENTENCE = re.compile(r"[^.!?\n]+(?:[.!?]+[\"')\]]*|\n+|$)")
_CLAUSE_END = re.compile(r"[,;:]$")
# The user's whole answer to NEXT_PART_PROMPT, word by word: a yes holds one _CONTINUE word and
# nothing outside _CONTINUE_FILLER; a no holds one _DECLINE word and nothing outside _DECLINE_FILLER.
_CONTINUE = frozenset({"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "next", "continue", "more",
                       "go", "keep", "proceed"})
_CONTINUE_FILLER = frozenset({"please", "on", "ahead", "going", "part", "the", "with", "it", "and",
                              "hermes", "hey", "tell", "me", "sounds", "good", "do", "a", "one"})
_DECLINE = frozenset({"no", "nope", "nah", "stop", "enough", "skip"})
_DECLINE_FILLER = frozenset({"thanks", "thank", "you", "that's", "thats", "that", "is", "it", "hermes",
                             "hey", "fine", "i'm", "im", "good", "please", "need", "don't", "dont", "i"})
# A hand-off the voice model made of that yes ("Continue with the next part."): short, and about
# the rest of the answer rather than new work.
_NEXT_PART_REQUEST = re.compile(r"\b(next part|the rest|rest of (it|the)|keep going|go on|continue)\b", re.I)
_NEXT_PART_REQUEST_MAX_WORDS = 10


class TurnRunner(Protocol):
    """The surface's agent-turn seam."""

    def submit(self, task: str) -> bool:
        """Queue ``task`` as a normal agent turn. True if it was accepted."""

    def interrupt(self) -> None:
        """Interrupt the running turn."""

    def is_busy(self) -> bool:
        """True while an agent turn runs."""

    def is_queue_empty(self) -> bool:
        """True when no turn is queued."""

    def withdraw(self, texts: list[str]) -> None:
        """Drop queued, not-yet-started turns submitted with any of ``texts``."""


def _speech_text(text: str) -> str:
    """Hermes' reply as the voice says it: markdown and non-spoken blocks removed, whitespace
    collapsed."""
    # Markdown and non-spoken blocks only: the identifier pass of ``prepare_spoken_text`` drops
    # file names and paths, and a spoken result must keep every fact it states.
    from speech.synthesis.text_normalize import strip_markdown_for_tts, strip_nonspoken_blocks

    return " ".join(strip_markdown_for_tts(strip_nonspoken_blocks(text or "")).split())


def _split_long_sentence(sentence: str) -> list[str]:
    """One sentence past ``SPOKEN_WORD_CAP`` words (a long list) in pieces of about
    ``SPOKEN_PART_WORDS``, each ending at a clause break (comma, semicolon, colon) when one falls
    in the piece's back third."""
    words = sentence.split()
    pieces: list[str] = []
    while len(words) > SPOKEN_WORD_CAP:
        cut = SPOKEN_PART_WORDS
        for k in range(SPOKEN_PART_WORDS, SPOKEN_PART_WORDS * 2 // 3, -1):
            if _CLAUSE_END.search(words[k - 1]):
                cut = k
                break
        pieces.append(" ".join(words[:cut]))
        words = words[cut:]
    pieces.append(" ".join(words))
    return pieces


def spoken_parts(text: str) -> list[str]:
    """Hermes' reply as the parts the voice says, in order: one part when it has at most
    ``SPOKEN_WORD_CAP`` spoken words, else sentence-aligned parts of about ``SPOKEN_PART_WORDS``.
    The parts are exact slices: ``" ".join(parts)`` is the cleaned reply, word for word."""
    spoken = _speech_text(text)
    if len(spoken.split()) <= SPOKEN_WORD_CAP:
        return [spoken] if spoken else []
    units: list[str] = []
    for sentence in (s.strip() for s in _SENTENCE.findall(spoken)):
        if sentence:
            units.extend(_split_long_sentence(sentence))
    parts: list[list[str]] = [[]]
    for unit in units:
        current = parts[-1]
        if current and len(" ".join(current).split()) + len(unit.split()) > SPOKEN_PART_WORDS:
            parts.append([unit])
        else:
            current.append(unit)
    joined = [" ".join(part) for part in parts]
    # A short tail is not worth its own yes: it joins the part before while the two fit the cap.
    if (len(joined) > 1 and len(joined[-1].split()) < SPOKEN_PART_WORDS // 2
            and len(joined[-2].split()) + len(joined[-1].split()) <= SPOKEN_WORD_CAP):
        joined[-2:] = [f"{joined[-2]} {joined[-1]}"]
    if " ".join(joined).split() != spoken.split():  # never say a word twice or drop one
        logger.warning("spoken parts lost the reply's words; speaking it whole")
        return [spoken]
    return joined


def spoken_utterance(part: str, index: int, total: int) -> str:
    """What the voice says for part ``index`` (0-based) of ``total``: the part itself, verbatim,
    ending on the next-part question while more remain, opened by the last-part lead on the last."""
    if total <= 1:
        return part
    if index >= total - 1:
        return f"{LAST_PART_LEAD} {part}"
    return f"{part} {NEXT_PART_PROMPT}"


def spoken_reply(text: str) -> str:
    """The first thing the voice says for Hermes' reply: the whole reply when short, else its
    first part ending on ``NEXT_PART_PROMPT``."""
    parts = spoken_parts(text)
    return spoken_utterance(parts[0], 0, len(parts)) if parts else ""


def _answer_words(transcript: str) -> list[str]:
    return re.sub(r"[^a-z' ]+", " ", (transcript or "").lower().replace("\u2019", "'")).split()


def is_continue_reply(transcript: str) -> bool:
    """True when the user's whole utterance is a yes to ``NEXT_PART_PROMPT`` (yes, next, go on)."""
    words = _answer_words(transcript)
    return (0 < len(words) <= 6 and any(w in _CONTINUE for w in words)
            and all(w in _CONTINUE or w in _CONTINUE_FILLER for w in words))


def is_decline_reply(transcript: str) -> bool:
    """True when the user's whole utterance is a no to ``NEXT_PART_PROMPT``."""
    words = _answer_words(transcript)
    return (0 < len(words) <= 6 and any(w in _DECLINE for w in words)
            and all(w in _DECLINE or w in _DECLINE_FILLER for w in words))


def _owns_turn_text(task: str, message: str) -> bool:
    """Equality, or line equality for queued text the surface coalesced (``task\\n\\nsteer``);
    never substring containment (``ls`` must not match ``please list files``)."""
    return message == task or any(line.strip() == task for line in message.splitlines())


@dataclass
class _Task:
    call_id: str
    texts: list[str]  # every text the task ran under: the request, then each steer
    at: float = field(default_factory=time.monotonic)
    cancelled: bool = False
    started: bool = False  # a turn of this task began (``claim_turn``): only then interrupt it


class LiveDelegationController:
    """The hand-off lifecycle between a live voice session and a surface."""

    def __init__(self, session: Any, runner: TurnRunner, *,
                 on_event: Optional[Callable[[str, str], None]] = None):
        self._session = session
        self._runner = runner
        self._on_event = on_event
        self._task: Optional[_Task] = None
        self._last_status = 0.0
        # A long result's parts (``spoken_parts``) and the index of the next one to say: the
        # remainder is said a part at a time, each only after the user's yes.
        self._parts: list[str] = []
        self._next_part = 0
        self._last_continue = 0.0
        # Calls arrive on the session's receive thread, completions on the surface's turn thread;
        # the lock keeps a failed steer's revert from clobbering a task that replaced it.
        self._lock = threading.Lock()
        self._handlers = {ASK_TOOL: self._on_ask, STEER_TOOL: self._on_steer, CANCEL_TOOL: self._on_cancel}

    @property
    def session(self) -> Any:
        return self._session

    @property
    def consult_active(self) -> bool:
        """True while a handed-off task runs (surfaces keep their own speech off it)."""
        task = self._task
        return task is not None and not task.cancelled

    @property
    def parts_pending(self) -> bool:
        """True while a long result has parts not yet said (the voice asked "want the next part?")."""
        return self._next_part < len(self._parts)

    def reset(self) -> None:
        with self._lock:
            self._task = None
            self._clear_parts()

    def fail_active_consult(self, reason: str) -> None:
        """Drop the running task (session restart) and tell the voice it is gone."""
        with self._lock:
            task, self._task = self._task, None
            self._clear_parts()
        if task is not None and not task.cancelled and self._session.alive:
            self._session.system_note(f"Status (do not read out): {reason}")

    def _clear_parts(self) -> None:
        """Drop the parts of the last result not yet said. Caller holds the lock."""
        self._parts, self._next_part = [], 0

    def _say_next_part(self) -> bool:
        """Say the next part of the result verbatim (no Hermes turn). Caller holds the lock."""
        if not self.parts_pending:
            return False
        index, total = self._next_part, len(self._parts)
        spoken = spoken_utterance(self._parts[index], index, total)
        if not self._session.speak_verbatim(spoken):
            self._clear_parts()
            return False
        self._next_part += 1
        self._last_continue = time.monotonic()
        if self.parts_pending:
            lead = "the task is finished and its result is long, so " if index == 0 else ""
            note = (f"Status (do not read out): {lead}part {index + 1} of {total} of the result was just "
                    f"said to the user, ending on \"{NEXT_PART_PROMPT}\". If they say yes, the next part "
                    f"is said for you: call {ASK_TOOL} with \"next part\" and say nothing else. If they "
                    f"say no, say \"Okay.\": {spoken[:600]}")
        else:
            self._clear_parts()
            note = (f"Status (do not read out): the last part ({index + 1} of {total}) of the result was "
                    f"just said to the user; the whole result has now been said: {spoken[:600]}")
        self._session.system_note(note)
        self._emit("part", f"{index + 1}/{total}")
        return True

    def _is_continue_request(self, text: str) -> bool:
        """A hand-off's text that only asks for the rest of the result being said, while parts
        remain or just after the last one (the same yes, heard through the transcript first)."""
        if not (self.parts_pending or time.monotonic() - self._last_continue < CONTINUE_DEDUPE_S):
            return False
        text = text or ""
        return is_continue_reply(text) or (len(text.split()) <= _NEXT_PART_REQUEST_MAX_WORDS
                                           and bool(_NEXT_PART_REQUEST.search(text)))

    def continue_reply(self) -> bool:
        """Say the next part of a long result now (the user said yes). True when one was said."""
        with self._lock:
            return self._continue_locked()

    def _continue_locked(self) -> bool:
        if not self.parts_pending:
            return False
        if time.monotonic() - self._last_continue < CONTINUE_DEDUPE_S:
            return True  # the same yes, heard again (its transcript and its hand-off)
        return self._say_next_part()

    def on_user_transcript(self, transcript: str) -> bool:
        """The user's finished utterance. While a long result waits on "want the next part?", a yes
        says the next part and a no drops the rest; True when the utterance was that answer. Any
        other utterance leaves the parts alone: a new request or a steer clears them through its
        own hand-off."""
        with self._lock:
            if not self.parts_pending:
                return False
            if is_continue_reply(transcript):
                return self._continue_locked()
            if is_decline_reply(transcript):
                self._clear_parts()
                self._emit("parts-declined", "")
                return True
            return False

    def _emit(self, kind: str, text: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(kind, text)
            except Exception:
                logger.debug("live delegation event callback failed", exc_info=True)

    def on_function_call(self, name: str, call_id: str, args_json: str) -> None:
        try:
            args = json.loads(args_json) or {}
        except (ValueError, TypeError):
            args = {}
        handler = self._handlers.get(name)
        if handler is None:
            self._session.send_function_output(call_id, {"error": f"Unknown tool: {name}"})
            return
        argument = _TOOL_ARGUMENT.get(name)
        text = str(args.get(argument) or "").strip() if argument and isinstance(args, dict) else ""
        with self._lock:
            handler(call_id, text)

    def _submit(self, text: str) -> bool:
        try:
            return bool(self._runner.submit(text))
        except Exception:
            logger.debug("live delegation submit failed", exc_info=True)
            return False

    def _on_ask(self, call_id: str, request: str) -> None:
        """Caller holds the lock."""
        if not request:
            self._session.send_function_output(call_id, {"error": "No request provided."})
            return
        if self._is_continue_request(request):
            # The voice handed off the user's yes to "want the next part?": no new Hermes turn.
            self._session.send_function_output(call_id, {"status": "said"}, respond=False)
            self._continue_locked()
            return
        self._clear_parts()  # a new task: the old result's unsaid parts are dropped
        self._drop_stale_task()
        if self.consult_active:
            self._session.send_function_output(call_id, {
                "status": "busy",
                "note": "The task already running was NOT replaced and this request was NOT started. "
                        "If it changes the running task call steer_hermes; otherwise wait for it to finish.",
            })
            return
        # Tracked before the submit: the surface may start the turn (and ask owns_turn) at once.
        self._task = _Task(call_id, [request])
        if not self._submit(request):
            self._task = None
            self._session.send_function_output(call_id, {"error": "Could not start that task."})
            return
        # The voice often hands off without a word: give it a turn to restate the task.
        self._session.send_function_output(call_id, {"status": "working"},
                                           respond=not self._session.last_response_spoke)
        self._emit("ask", request)

    def _on_steer(self, call_id: str, message: str) -> None:
        """Interrupt the running turn and continue with the change. Caller holds the lock."""
        if not message:
            self._session.send_function_output(call_id, {"error": "No change provided."})
            return
        if self._is_continue_request(message):
            self._session.send_function_output(call_id, {"status": "said"}, respond=False)
            self._continue_locked()
            return
        self._clear_parts()
        task = self._task if self.consult_active else None
        if task is None:
            self._session.send_function_output(call_id, {"error": "No task is running; call ask_hermes to start one."})
            return
        self._emit("steer", message)
        task.texts.append(message)
        task.at = time.monotonic()
        try:
            if task.started and self._runner.is_busy():
                self._runner.interrupt()
        except Exception:  # the steer still queues; the old turn just runs on
            logger.warning("live delegation steer interrupt failed", exc_info=True)
        if not self._submit(message):
            task.texts.pop()
            self._session.send_function_output(call_id, {"error": "Could not apply the change."})
            return
        self._session.send_function_output(call_id, {"status": "steered"})

    def _on_cancel(self, call_id: str, _text: str) -> None:
        """Caller holds the lock. The task's queued turns are withdrawn; a turn of it that already
        runs is interrupted (never an unrelated turn ahead of it in the queue), and the task stays
        tracked (cancelled) so that interrupted turn is swallowed instead of reaching the surface's
        own speech or text. The unsaid parts of a long result are dropped too."""
        self._clear_parts()
        task = self._task if self.consult_active else None
        if task is not None:
            task.cancelled = True
            try:
                self._runner.withdraw(list(task.texts))
                if task.started:
                    self._runner.interrupt()
                else:
                    self._task = None  # nothing of it ran: no interrupted turn will come back
            except Exception:
                logger.warning("live delegation cancel failed", exc_info=True)
            self._emit("cancel", "")
        self._session.send_function_output(call_id, {"status": "cancelled"})

    def _drop_stale_task(self) -> None:
        """Caller holds the lock."""
        task = self._task
        if (task is None or self._runner.is_busy() or not self._runner.is_queue_empty()
                or time.monotonic() - task.at < STALE_TASK_MIN_AGE_S):
            return
        self._task = None

    def owns_turn(self, message: Any) -> bool:
        """True when ``message`` is the tracked task's turn (any text it ran under); surfaces keep
        their own TTS silent for it."""
        task = self._task
        if task is None or not isinstance(message, str):
            return False
        return any(_owns_turn_text(text, message) for text in task.texts)

    def claim_turn(self, message: Any) -> bool:
        """``owns_turn`` for a turn that is starting now: from here on a cancel interrupts it."""
        with self._lock:
            task = self._task
            if task is None or not self.owns_turn(message):
                return False
            task.started = True
            return True

    def on_turn_complete(self, message: Any, response: str, *, interrupted: bool = False) -> bool:
        """A turn finished. True → it was the task's turn and is consumed (the surface must not
        speak or post it). An interrupted turn of a live task is the steer's predecessor: its
        partial output is never the result, so the task stays tracked."""
        with self._lock:
            task = self._task
            if task is None or not self.owns_turn(message) or (interrupted and not task.cancelled):
                return False
            self._task = None
        if task.cancelled:
            return True
        if not self._session.alive:
            return False
        parts = spoken_parts(response) or ["That's done."]
        with self._lock:
            # A new task begun meanwhile owns the dialogue: this result is said whole, unsplit.
            if self._task is not None and not self._task.cancelled:
                parts = [" ".join(parts)]
            if len(parts) > 1:
                self._parts, self._next_part = parts, 0
                # False: the session ended; the surface delivers the answer its own way.
                return self._say_next_part()
            self._clear_parts()
        spoken = parts[0]
        if not self._session.speak_verbatim(spoken):
            return False  # the session ended: the surface delivers the answer its own way
        self._session.system_note(
            "Status (do not read out): the task is finished and its result was just said to the user: "
            f"{spoken[:600]}")
        return True

    def narrate_tool(self, function_name: str) -> None:
        """A silent status note while a task runs (rate-limited), so "how's it going?" gets a true
        answer. Never spoken by itself."""
        if not function_name or not self.consult_active or not self._session.alive:
            return
        now = time.monotonic()
        if now - self._last_status < STATUS_NOTE_INTERVAL_S:
            return
        self._last_status = now
        self._session.system_note(
            "Status (do not read out): still working, nothing is finished yet; "
            f"now running {function_name.replace('_', ' ')}.")

    def notify(self, text: str) -> None:
        """Say a blocking prompt aloud (an approval waiting on screen) while a task runs."""
        if self.consult_active:
            self._session.speak_verbatim(text)


__all__ = [
    "LiveDelegationController", "TurnRunner", "is_continue_reply", "is_decline_reply", "spoken_parts",
    "spoken_reply", "spoken_utterance",
]
