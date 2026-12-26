"""Hand-offs from a live voice to Hermes, for surfaces that run the voice in Python.

The live voice (``speech.voice.grok_live_client``) calls the shared hand-off tools
(``speech.voice.live_policy.LIVE_TOOLS``: ``ask_hermes`` / ``steer_hermes`` / ``cancel_hermes``);
this controller turns each call into Hermes turns through a surface-supplied ``TurnRunner`` (the
CLI input queue, the Discord gateway pipeline) and speaks Hermes' answer back word for word, as
the engine's persona promises. It is the Python twin of the Desktop renderer's delegation loop
(``apps/desktop/src/lib/voice-live.ts``): the same tool vocabulary, the same rules.

* A tool call is answered at once (``{"status": "working"}``); the voice gets a turn to restate
  the task only when it handed off without a word.
* A finished turn is spoken verbatim and whole (cleaned for speech), handed to the voice a few
  sentences at a time (about ``SPOKEN_HANDOFF_WORDS`` words, whole sentences only), so a barge-in
  stops it at what the user heard and drops the sentences not yet said. Then the voice gets a
  silent note that the task is done and what it said, so "how far along?" is answered honestly.
* Nothing is cut and nothing points to the chat. A very long result (over
  ``LONG_REPLY_PAUSE_WORDS``) pauses once, at a section break, on ``KEEP_GOING_PROMPT``; the rest is
  said, verbatim and with no new Hermes turn, only when the user answers yes
  (``on_user_transcript``, or a hand-off whose request is just that yes). ``voice.max_spoken_words``
  (0 or absent: no cap) pauses the same way before every that-many words instead. A new task, a
  steer, a cancel or a no drops what is not yet said; a no still says the reply's closing question.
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
# A result is said whole, a few sentences per hand-off (whole sentences, up to about this many
# words): a barge-in stops it at what the user heard and drops the hand-offs not yet said.
SPOKEN_HANDOFF_WORDS = 30
# Only a result longer than this (with no ``voice.max_spoken_words`` cap) pauses, once, at a
# section break, to ask whether to keep going; a capped one pauses before every cap's worth.
LONG_REPLY_PAUSE_WORDS = 250
# A pause leaves at least this much to say: asking "keep going?" for a sentence or two is noise.
PAUSE_MIN_REST_WORDS = 50
# The pause sits at the first section break past this share of the limit, else at the first
# sentence end that reaches the limit. Both depend only on the text before them, so a reply that
# is still streaming never has its pause move behind what was already said.
PAUSE_SECTION_SHARE = 0.6
KEEP_GOING_PROMPT = "That's the first part. Want me to keep going?"
# A second yes this soon after the rest started is the same yes heard twice (the transcript and the
# voice model's own hand-off of it), never a request for the part after: a part takes longer.
CONTINUE_DEDUPE_S = 6.0
# A sentence ends at . ! or ? (and any closing quote or bracket) followed by a space or the end; a
# dot inside a token (``a.txt``, ``3.5``, ``e.g``) is not an end. A line break always is.
_SENTENCE_BREAK = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"')\]]))\s+|\n+")
_SECTION_BREAK = re.compile(r"\n[ \t]*\n")
_ASKS = re.compile(r"(?:\?[\"')\]]*$)|^(?:please\s+)?(?:let me know|tell me|confirm|choose|pick|select|decide|reply with)\b", re.IGNORECASE)
# The user's whole answer to KEEP_GOING_PROMPT, word by word: a yes holds one _CONTINUE word and
# nothing outside _CONTINUE_FILLER; a no holds one _DECLINE word and nothing outside _DECLINE_FILLER.
_CONTINUE = frozenset({"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "next", "continue", "more",
                       "go", "keep", "proceed"})
_CONTINUE_FILLER = frozenset({"please", "on", "ahead", "going", "part", "the", "with", "it", "and",
                              "hermes", "hey", "tell", "me", "sounds", "good", "do", "a", "one", "rest"})
_DECLINE = frozenset({"no", "nope", "nah", "stop", "enough", "skip"})
_DECLINE_FILLER = frozenset({"thanks", "thank", "you", "that's", "thats", "that", "is", "it", "hermes",
                             "hey", "fine", "i'm", "im", "good", "please", "need", "don't", "dont", "i"})
# A hand-off the voice model made of that yes ("Keep going with the rest."): short, and about the
# rest of the answer rather than new work.
_NEXT_PART_REQUEST = re.compile(r"\b(next part|the rest|rest of (it|the)|keep going|go on|continue)\b", re.IGNORECASE)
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


def _speech_sections(text: str) -> list[list[str]]:
    """Hermes' reply as the voice says it, as sections (paragraphs, headings) of whole sentences:
    markdown and non-spoken blocks removed, whitespace collapsed."""
    # Markdown and non-spoken blocks only: the identifier pass of ``prepare_spoken_text`` drops
    # file names and paths, and a spoken result must keep every fact it states.
    from speech.synthesis.text_normalize import _HEAD, strip_markdown_for_tts, strip_nonspoken_blocks

    clean = strip_markdown_for_tts(strip_nonspoken_blocks(text or ""))
    # A heading is its own section, said as a sentence of its own (never run into the next one).
    clean = re.sub(r"([.!?])?" + re.escape(_HEAD), lambda m: (m.group(1) or ".") + "\n\n", clean)
    sections = []
    for block in _SECTION_BREAK.split(clean):
        sentences = [" ".join(s.split()) for s in _SENTENCE_BREAK.split(block)]
        sentences = [s for s in sentences if s]
        if sentences:
            sections.append(sentences)
    return sections


def _words(text: str) -> int:
    return len(text.split())


def spoken_text(text: str) -> str:
    """The whole reply as the voice says it, in one line."""
    return " ".join(s for section in _speech_sections(text) for s in section)


def spoken_handoffs(sentences: list[str]) -> list[str]:
    """Whole sentences, in order, grouped into hand-offs of up to ``SPOKEN_HANDOFF_WORDS`` words
    (a longer sentence is a hand-off of its own). Every word is in exactly one hand-off."""
    handoffs: list[list[str]] = []
    for sentence in sentences:
        if handoffs and _words(" ".join(handoffs[-1])) + _words(sentence) <= SPOKEN_HANDOFF_WORDS:
            handoffs[-1].append(sentence)
        else:
            handoffs.append([sentence])
    return [" ".join(group) for group in handoffs]


def _pause_index(units: list[tuple[str, bool]], limit: int) -> Optional[int]:
    """Where a segment of ``units`` (each a sentence and whether a section break follows it) pauses:
    the count of sentences said before the pause, or None to say them all."""
    total = sum(_words(sentence) for sentence, _ in units)
    if total <= limit:
        return None
    said = 0
    for index, (sentence, section_end) in enumerate(units[:-1], start=1):
        said += _words(sentence)
        if (section_end and said >= limit * PAUSE_SECTION_SHARE) or said >= limit:
            return index if total - said >= PAUSE_MIN_REST_WORDS else None
    return None


def spoken_segments(text: str, max_words: int = 0) -> list[list[str]]:
    """The reply as the segments the voice says, each a list of whole sentences; a pause on
    ``KEEP_GOING_PROMPT`` sits between two segments. ``max_words`` (``voice.max_spoken_words``):
    0 says the reply whole, pausing once only when it runs past ``LONG_REPLY_PAUSE_WORDS``; a cap
    pauses before every cap's worth. The segments are exact slices: their sentences, joined, are
    the cleaned reply word for word."""
    units = [(sentence, i == len(section) - 1)
             for section in _speech_sections(text) for i, sentence in enumerate(section)]
    limit = max_words if max_words > 0 else LONG_REPLY_PAUSE_WORDS
    segments: list[list[str]] = []
    while units:
        cut = _pause_index(units, limit)
        if cut is None:
            segments.append([sentence for sentence, _ in units])
            break
        segments.append([sentence for sentence, _ in units[:cut]])
        units = units[cut:]
        if max_words <= 0:  # no cap: one pause only, the rest said whole
            segments.append([sentence for sentence, _ in units])
            break
    return segments


def closing_ask(text: str) -> str:
    """The reply's closing sentence when it asks the user something ('' if not): always said."""
    sections = _speech_sections(text)
    last = sections[-1][-1] if sections else ""
    return last if _ASKS.search(last) else ""


def spoken_reply(text: str, max_words: int = 0) -> str:
    """The first thing the voice says for Hermes' reply: the whole reply, or its first segment
    ending on ``KEEP_GOING_PROMPT`` when it pauses."""
    segments = spoken_segments(text, max_words)
    if not segments:
        return ""
    first = " ".join(segments[0])
    return f"{first} {KEEP_GOING_PROMPT}" if len(segments) > 1 else first


def _answer_words(transcript: str) -> list[str]:
    return re.sub(r"[^a-z' ]+", " ", (transcript or "").lower().replace("\u2019", "'")).split()


def is_continue_reply(transcript: str) -> bool:
    """True when the user's whole utterance is a yes to ``KEEP_GOING_PROMPT`` (yes, go on)."""
    words = _answer_words(transcript)
    return (0 < len(words) <= 6 and any(w in _CONTINUE for w in words)
            and all(w in _CONTINUE or w in _CONTINUE_FILLER for w in words))


def is_decline_reply(transcript: str) -> bool:
    """True when the user's whole utterance is a no to ``KEEP_GOING_PROMPT``."""
    words = _answer_words(transcript)
    return (0 < len(words) <= 6 and any(w in _DECLINE for w in words)
            and all(w in _DECLINE or w in _DECLINE_FILLER for w in words))


def max_spoken_words(voice: Any) -> int:
    """``voice.max_spoken_words``: words said before each pause on ``KEEP_GOING_PROMPT``; 0, absent
    or unreadable means no cap (only a reply past ``LONG_REPLY_PAUSE_WORDS`` pauses, once)."""
    value = voice.get("max_spoken_words") if isinstance(voice, dict) else None
    try:
        words = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(words, 0)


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
                 on_event: Optional[Callable[[str, str], None]] = None,
                 max_words: Optional[int] = None):
        self._session = session
        self._runner = runner
        self._on_event = on_event
        if max_words is None:  # the session's own profile config (``voice.max_spoken_words``)
            cfg = getattr(session, "_cfg", None) or getattr(session, "config", None)
            max_words = max_spoken_words(getattr(cfg, "voice", None))
        self._max_words = max(int(max_words or 0), 0)
        self._task: Optional[_Task] = None
        self._last_status = 0.0
        # A paused result: the segments not yet said (``spoken_segments``), said one per yes, and
        # the closing question a no still says when it is among them.
        self._rest: list[list[str]] = []
        self._ask = ""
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
    def rest_pending(self) -> bool:
        """True while a long result waits on ``KEEP_GOING_PROMPT`` with more to say."""
        return bool(self._rest)

    def reset(self) -> None:
        with self._lock:
            self._task = None
            self._clear_rest()

    def fail_active_consult(self, reason: str) -> None:
        """Drop the running task (session restart) and tell the voice it is gone."""
        with self._lock:
            task, self._task = self._task, None
            self._clear_rest()
        if task is not None and not task.cancelled and self._session.alive:
            self._session.system_note(f"Status (do not read out): {reason}")

    def _clear_rest(self) -> None:
        """Drop what of the last result is not yet said. Caller holds the lock."""
        self._rest, self._ask = [], ""

    def _say(self, sentences: list[str], closing: str = "") -> Optional[str]:
        """Hand ``sentences`` to the voice a few at a time (``spoken_handoffs``), ``closing`` (the
        pause question) after the last; the text said, or None when the session ended."""
        handoffs = spoken_handoffs(sentences)
        if closing:
            handoffs = [*handoffs[:-1], f"{handoffs[-1]} {closing}"] if handoffs else [closing]
        for handoff in handoffs:
            if not self._session.speak_verbatim(handoff):
                return None
        return " ".join(handoffs)

    def _say_segment(self, segment: list[str], *, first: bool) -> bool:
        """Say one segment of the result verbatim (no Hermes turn), pausing on ``KEEP_GOING_PROMPT``
        while more remain. Caller holds the lock."""
        more = bool(self._rest)
        said = self._say(segment, KEEP_GOING_PROMPT if more else "")
        if said is None:
            self._clear_rest()
            return False
        self._last_continue = time.monotonic()
        if more:
            note = (f"Status (do not read out): {'the task is finished; ' if first else ''}part of its "
                    f"result was just said to the user, ending on \"{KEEP_GOING_PROMPT}\" If they say yes, "
                    f"the rest is said for you: call {ASK_TOOL} with \"keep going\" and say nothing else. "
                    f"If they say no, say \"Okay.\": {said[:600]}")
        else:
            self._clear_rest()
            what = ("the task is finished and its result was just said to the user" if first else
                    "the rest of the result was just said; the whole result has now been said")
            note = f"Status (do not read out): {what}: {said[:600]}"
        self._session.system_note(note)
        if not first:
            self._emit("rest", "")
        return True

    def _is_continue_request(self, text: str) -> bool:
        """A hand-off's text that only asks for the rest of the result being said, while a pause
        waits or just after the rest began (the same yes, heard through the transcript first)."""
        if not (self.rest_pending or time.monotonic() - self._last_continue < CONTINUE_DEDUPE_S):
            return False
        text = text or ""
        return is_continue_reply(text) or (len(text.split()) <= _NEXT_PART_REQUEST_MAX_WORDS
                                           and bool(_NEXT_PART_REQUEST.search(text)))

    def continue_reply(self) -> bool:
        """Say the rest of a paused result now (the user said yes). True when it was said."""
        with self._lock:
            return self._continue_locked()

    def _continue_locked(self) -> bool:
        if not self.rest_pending:
            return False
        if time.monotonic() - self._last_continue < CONTINUE_DEDUPE_S:
            return True  # the same yes, heard again (its transcript and its hand-off)
        return self._say_segment(self._rest.pop(0), first=False)

    def _decline_locked(self) -> None:
        """A no: drop the rest, but still say the closing question it holds (the user must answer it)."""
        ask = self._ask
        self._clear_rest()
        if ask:
            self._say([ask])
        self._emit("rest-declined", "")

    def on_user_transcript(self, transcript: str) -> bool:
        """The user's finished utterance. While a long result waits on ``KEEP_GOING_PROMPT``, a yes
        says the rest and a no drops it; True when the utterance was that answer. Any other
        utterance leaves the rest alone: a new request or a steer clears it through its own hand-off."""
        with self._lock:
            if not self.rest_pending:
                return False
            if is_continue_reply(transcript):
                return self._continue_locked()
            if is_decline_reply(transcript):
                self._decline_locked()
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
            # The voice handed off the user's yes to "keep going?": no new Hermes turn.
            self._session.send_function_output(call_id, {"status": "said"}, respond=False)
            self._continue_locked()
            return
        self._clear_rest()  # a new task: the old result's unsaid rest is dropped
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
        self._clear_rest()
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
        self._clear_rest()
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
        segments = spoken_segments(response, self._max_words) or [["That's done."]]
        with self._lock:
            # A new task begun meanwhile owns the dialogue: this result is said whole, unpaused.
            if self._task is not None and not self._task.cancelled:
                segments = [[sentence for segment in segments for sentence in segment]]
            self._clear_rest()
            self._rest = segments[1:]
            ask = closing_ask(response)
            self._ask = ask if self._rest and ask in self._rest[-1] else ""
            # False: the session ended; the surface delivers the answer its own way.
            return self._say_segment(segments[0], first=True)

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
    "KEEP_GOING_PROMPT", "LiveDelegationController", "TurnRunner", "closing_ask", "is_continue_reply",
    "is_decline_reply", "max_spoken_words", "spoken_handoffs", "spoken_reply", "spoken_segments",
    "spoken_text",
]
