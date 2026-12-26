/**
 * A live-voice answer is said whole, word for word, the way other voice assistants talk: the user
 * stops or redirects it by talking over it, so nothing is cut and nothing points to the chat. The
 * reply's speakable sentences (`replySentences`) are handed to the voice in sentence-sized batches,
 * so a barge-in stops it cleanly at a sentence.
 *
 * Only a very long answer (past `LONG_REPLY_PAUSE_WORDS`) pauses, once, at a section break, on
 * `KEEP_GOING_PROMPT`; the rest is said verbatim after the user's yes, with no new Hermes turn.
 * `voice.max_spoken_words` (`maxWords`; 0: no cap) pauses before every that-many words instead. A
 * new request, a steer, a cancel or a no drops what is not yet said; a no still says the reply's
 * closing question. The pause point depends only on the text before it, so a streaming reply is
 * held there until it is whole.
 *
 * Mirrors `speech/voice/live_delegation.py` (`spoken_segments`, `is_continue_reply`), which does the
 * same for the Python live-voice surfaces (CLI, Discord).
 */

import { replySentences } from './voice-live-reply'

/** A reply of up to this many spoken words is never paused (with no `maxWords` cap). */
export const LONG_REPLY_PAUSE_WORDS = 250
/** A pause must leave at least this many words to ask about. */
export const PAUSE_MIN_REST_WORDS = 50
/** A section break this far into the limit is a better pause than a sentence end past it. */
export const PAUSE_SECTION_SHARE = 0.6
/** Words handed to the voice at a time: whole sentences, so a barge-in stops at a sentence. */
export const SPOKEN_HANDOFF_WORDS = 30
export const KEEP_GOING_PROMPT = "That's the first part. Want me to keep going?"

const words = (text: string): string[] => text.split(/\s+/).filter(Boolean)

export interface ReplyUnit {
  sentence: string
  /** A section (paragraph, heading) ends with this sentence. */
  sectionEnd: boolean
}

/** The reply's speakable sentences with their section breaks. `final`: the reply is whole; a
 *  streaming one gives its complete sentences only, and its last paragraph is still open. */
export function replyUnits(text: string, final = true): ReplyUnit[] {
  const paragraphs = (text ?? '').split(/\n{2,}/)
  const last = paragraphs.length - 1

  return paragraphs.flatMap((paragraph, index) => {
    const open = !final && index === last
    const sentences = replySentences(paragraph, { final: !open, sealed: !open })

    return sentences.map((sentence, i) => ({ sentence, sectionEnd: !open && i === sentences.length - 1 }))
  })
}

/** The first sentence count at which a segment may pause (null: none yet). */
function pauseCandidate(units: readonly ReplyUnit[], limit: number): null | number {
  let said = 0

  for (let i = 0; i < units.length - 1; i++) {
    said += words(units[i].sentence).length

    if ((units[i].sectionEnd && said >= limit * PAUSE_SECTION_SHARE) || said >= limit) {
      return i + 1
    }
  }

  return null
}

/** Where a whole segment pauses: the count of sentences said before it, or null to say them all. */
function pauseIndex(units: readonly ReplyUnit[], limit: number): null | number {
  const total = units.reduce((sum, unit) => sum + words(unit.sentence).length, 0)

  if (total <= limit) {
    return null
  }

  const cut = pauseCandidate(units, limit)

  if (cut === null) {
    return null
  }

  const said = units.slice(0, cut).reduce((sum, unit) => sum + words(unit.sentence).length, 0)

  return total - said >= PAUSE_MIN_REST_WORDS ? cut : null
}

const pauseLimit = (maxWords: number): number => (maxWords > 0 ? maxWords : LONG_REPLY_PAUSE_WORDS)

/** The whole reply as the segments the voice says, each a list of whole sentences, with a pause on
 *  KEEP_GOING_PROMPT between two segments. The segments are exact slices: their sentences, joined,
 *  are the reply's speakable sentences word for word. */
export function replySegments(text: string, maxWords = 0): string[][] {
  let units = replyUnits(text, true)
  const limit = pauseLimit(maxWords)
  const segments: string[][] = []

  while (units.length > 0) {
    const cut = pauseIndex(units, limit)

    if (cut === null) {
      segments.push(units.map(unit => unit.sentence))

      break
    }

    segments.push(units.slice(0, cut).map(unit => unit.sentence))
    units = units.slice(cut)

    if (maxWords <= 0) {
      // No cap: one pause only, the rest said whole after the yes.
      segments.push(units.map(unit => unit.sentence))

      break
    }
  }

  return segments
}

/** How many of the reply's sentences the voice may say now. A streaming reply is held at its first
 *  possible pause until it is whole (only then is it known whether enough follows to ask about); a
 *  whole one says its first segment. */
export function sayableSentences(text: string, final: boolean, maxWords = 0): number {
  if (final) {
    return replySegments(text, maxWords)[0]?.length ?? 0
  }

  return pauseCandidate(replyUnits(text, false), pauseLimit(maxWords)) ?? Number.POSITIVE_INFINITY
}

/** Whole sentences, in order, in groups of up to SPOKEN_HANDOFF_WORDS words (a longer sentence is
 *  a group of its own). Every sentence is in exactly one group. */
export function handOffGroups(sentences: readonly string[]): string[][] {
  const batches: string[][] = []
  let size = 0

  for (const sentence of sentences) {
    const n = words(sentence).length
    const current = batches.at(-1)

    if (current && size + n <= SPOKEN_HANDOFF_WORDS) {
      current.push(sentence)
      size += n
    } else {
      batches.push([sentence])
      size = n
    }
  }

  return batches
}

/** The same groups, each as the one line handed to the voice. */
export function handOffBatches(sentences: readonly string[]): string[] {
  return handOffGroups(sentences).map(group => group.join(' '))
}

// A closing question, or a direct request for a decision that does not end in "?".
const QUESTION_END_RE = /[?？؟]["'”’)\]]*$/
const REQUEST_RE = /^(?:please\s+)?(?:let me know|tell me|confirm|choose|pick|select|decide|reply with)\b/i

/** The reply's closing sentence when it asks the user something ('' if not): always said. */
export function closingAsk(text: string): string {
  const last = replyUnits(text, true).at(-1)?.sentence ?? ''

  return QUESTION_END_RE.test(last) || REQUEST_RE.test(last) ? last : ''
}

const CONTINUE = new Set(['yes', 'yeah', 'yep', 'yup', 'sure', 'ok', 'okay', 'next', 'continue', 'more', 'go', 'keep', 'proceed'])
const CONTINUE_FILLER = new Set([
  'please', 'on', 'ahead', 'going', 'part', 'the', 'with', 'it', 'and', 'hermes', 'hey', 'tell', 'me',
  'sounds', 'good', 'do', 'a', 'one', 'rest'
])
const DECLINE = new Set(['no', 'nope', 'nah', 'stop', 'enough', 'skip'])
const DECLINE_FILLER = new Set([
  'thanks', 'thank', 'you', "that's", 'thats', 'that', 'is', 'it', 'hermes', 'hey', 'fine', "i'm", 'im',
  'good', 'please', 'need', "don't", 'dont', 'i'
])
// The voice's own hand-off of that yes ("keep going"): short, about the rest.
const KEEP_GOING_REQUEST_RE = /\b(?:next part|the rest|rest of (?:it|the)|keep going|go on|continue)\b/i
const KEEP_GOING_REQUEST_MAX_WORDS = 10

const answerWords = (text: string): string[] =>
  words(
    (text ?? '')
      .toLowerCase()
      .replace(/\u2019/g, "'")
      .replace(/[^a-z' ]+/g, ' ')
  )

function wholeAnswer(text: string, keys: Set<string>, filler: Set<string>): boolean {
  const said = answerWords(text)

  return said.length > 0 && said.length <= 6 && said.some(w => keys.has(w)) && said.every(w => keys.has(w) || filler.has(w))
}

/** The user's whole utterance (or the voice's hand-off of it) is a yes to KEEP_GOING_PROMPT. */
export function isContinueReply(text: string): boolean {
  return (
    wholeAnswer(text, CONTINUE, CONTINUE_FILLER) ||
    (words(text ?? '').length <= KEEP_GOING_REQUEST_MAX_WORDS && KEEP_GOING_REQUEST_RE.test(text ?? ''))
  )
}

/** The user's whole utterance is a no to KEEP_GOING_PROMPT. */
export function isDeclineReply(text: string): boolean {
  return wholeAnswer(text, DECLINE, DECLINE_FILLER)
}

/** The same yes can arrive twice (the user's transcript, then the voice's hand-off of it): one
 *  arriving this soon after the rest started is that yes again, never a skip past a segment. */
export const CONTINUE_DEDUPE_MS = 6_000

/** The unsaid segments of the last paused answer, one per yes, and the delegation they belong to. */
export class SpokenParts {
  private segments: string[][] = []
  private next = 0
  private owner: null | string = null
  private ask = ''
  private lastTakenAt = Number.NEGATIVE_INFINITY

  get pending(): boolean {
    return this.next < this.segments.length
  }

  get delegationId(): null | string {
    return this.owner
  }

  /** The segments after the one just said (replacing any earlier answer's), and the reply's
   *  closing question (`closingAsk`), said even on a no. */
  hold(delegationId: null | string, segments: readonly (readonly string[])[], ask = ''): void {
    this.segments = segments.map(segment => [...segment]).filter(segment => segment.length > 0)
    this.next = 0
    this.owner = delegationId
    this.ask = ask
    this.lastTakenAt = Number.NEGATIVE_INFINITY
  }

  /** A yes, `now`: the next segment's sentences, ending on KEEP_GOING_PROMPT while more remain;
   *  `[]` for the same yes heard again; null when nothing waits. */
  take(now: number): null | string[] {
    if (now - this.lastTakenAt < CONTINUE_DEDUPE_MS) {
      return this.pending || this.owner !== null ? [] : null
    }

    if (!this.pending) {
      return null
    }

    const segment = this.segments[this.next++]
    this.lastTakenAt = now

    return this.pending ? [...segment, KEEP_GOING_PROMPT] : segment
  }

  /** A yes `now` is answered here (a segment said, or the same yes again): not a new request. */
  answers(now: number): boolean {
    return this.pending || (this.owner !== null && now - this.lastTakenAt < CONTINUE_DEDUPE_MS)
  }

  /** A no: the rest is dropped; returns the closing question to say when it was still unsaid. */
  decline(): string {
    const ask = this.pending ? this.ask : ''
    this.clear()

    return ask
  }

  clear(): void {
    this.segments = []
    this.next = 0
    this.owner = null
    this.ask = ''
    this.lastTakenAt = Number.NEGATIVE_INFINITY
  }
}
