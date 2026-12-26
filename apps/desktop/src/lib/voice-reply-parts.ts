/**
 * A long live-voice answer is a dialogue, not a cut. The voice says the start of the reply
 * (`capSpokenReply`), then "Want the next part?"; the rest of the reply is split at sentence breaks
 * into parts of about `SPOKEN_PART_WORDS` words, and each is said word for word, with no new Hermes
 * turn, only after the user's yes. The last part opens with `LAST_PART_LEAD`. A new request, a
 * steer, a cancel or a no drops the parts not yet said; the whole reply stays in the chat.
 *
 * Mirrors `speech/voice/live_delegation.py` (`spoken_parts`, `is_continue_reply`), which does the
 * same for the Python live-voice surfaces (CLI, Discord).
 */

import { sanitizeTextForSpeech } from './speech-text'
import { replySentences } from './voice-live-reply'

/** A reply of up to this many spoken words is said whole. */
export const SPOKEN_WORD_CAP = 90
/** Words in each later part. */
export const SPOKEN_PART_WORDS = 60
export const NEXT_PART_PROMPT = 'Want the next part?'
export const LAST_PART_LEAD = 'Last part.'

const words = (text: string): string[] => text.split(/\s+/).filter(Boolean)
const CLAUSE_END_RE = /[,;:]$/

/** One sentence past the cap (a long list) in pieces of about SPOKEN_PART_WORDS, each ending at a
 *  clause break when one falls in the piece's back third. */
function splitLongSentence(sentence: string): string[] {
  let rest = words(sentence)
  const pieces: string[] = []

  while (rest.length > SPOKEN_WORD_CAP) {
    let cut = SPOKEN_PART_WORDS

    for (let k = SPOKEN_PART_WORDS; k > Math.floor((SPOKEN_PART_WORDS * 2) / 3); k--) {
      if (CLAUSE_END_RE.test(rest[k - 1])) {
        cut = k

        break
      }
    }

    pieces.push(rest.slice(0, cut).join(' '))
    rest = rest.slice(cut)
  }

  pieces.push(rest.join(' '))

  return pieces
}

/** Speakable sentences, in order, grouped into parts of about SPOKEN_PART_WORDS words. Every word
 *  of every sentence is in exactly one part, in order: the parts are exact slices. */
export function groupParts(sentences: readonly string[]): string[] {
  const units = sentences.map(s => s.trim()).filter(Boolean).flatMap(splitLongSentence)
  const parts: string[][] = []

  for (const unit of units) {
    const current = parts.at(-1)
    const size = current ? words(current.join(' ')).length : 0

    if (!current || (current.length > 0 && size + words(unit).length > SPOKEN_PART_WORDS)) {
      parts.push([unit])
    } else {
      current.push(unit)
    }
  }

  const joined = parts.map(part => part.join(' '))
  const last = joined.at(-1)
  const before = joined.at(-2)

  // A short tail is not worth its own yes: it joins the part before while the two fit the cap.
  if (
    last !== undefined &&
    before !== undefined &&
    words(last).length < SPOKEN_PART_WORDS / 2 &&
    words(before).length + words(last).length <= SPOKEN_WORD_CAP
  ) {
    joined.splice(-2, 2, `${before} ${last}`)
  }

  return joined
}

/** What the voice says for a later part: the part itself, ending on the next-part question while
 *  more remain, opened by the last-part lead on the last. */
export function partUtterance(part: string, isLast: boolean): string {
  return isLast ? `${LAST_PART_LEAD} ${part}` : `${part} ${NEXT_PART_PROMPT}`
}

const CONTINUE = new Set(['yes', 'yeah', 'yep', 'yup', 'sure', 'ok', 'okay', 'next', 'continue', 'more', 'go', 'keep', 'proceed'])
const CONTINUE_FILLER = new Set([
  'please', 'on', 'ahead', 'going', 'part', 'the', 'with', 'it', 'and', 'hermes', 'hey', 'tell', 'me',
  'sounds', 'good', 'do', 'a', 'one'
])
const DECLINE = new Set(['no', 'nope', 'nah', 'stop', 'enough', 'skip'])
const DECLINE_FILLER = new Set([
  'thanks', 'thank', 'you', "that's", 'thats', 'that', 'is', 'it', 'hermes', 'hey', 'fine', "i'm", 'im',
  'good', 'please', 'need', "don't", 'dont', 'i'
])
// The voice's own hand-off of that yes ("Continue with the next part."): short, about the rest.
const NEXT_PART_REQUEST_RE = /\b(?:next part|the rest|rest of (?:it|the)|keep going|go on|continue)\b/i
const NEXT_PART_REQUEST_MAX_WORDS = 10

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

/** The user's whole utterance (or the voice's hand-off of it) is a yes to NEXT_PART_PROMPT. */
export function isContinueReply(text: string): boolean {
  return (
    wholeAnswer(text, CONTINUE, CONTINUE_FILLER) ||
    (words(text ?? '').length <= NEXT_PART_REQUEST_MAX_WORDS && NEXT_PART_REQUEST_RE.test(text ?? ''))
  )
}

/** The user's whole utterance is a no to NEXT_PART_PROMPT. */
export function isDeclineReply(text: string): boolean {
  return wholeAnswer(text, DECLINE, DECLINE_FILLER)
}

/** The parts of a cut reply after the start the voice already said (`spokenStart`, the raw prefix
 *  `capSpokenReply` returned): its speakable sentences, exactly as the voice would read them,
 *  grouped into parts. Empty when nothing speakable follows (a code block only). */
export function laterParts(raw: string, spokenStart: string): string[] {
  // Only a reply over the spoken cap is a dialogue; a shorter one keeps its own closing.
  if (words(sanitizeTextForSpeech(raw)).length <= SPOKEN_WORD_CAP) {
    return []
  }

  const tail = raw.startsWith(spokenStart) ? raw.slice(spokenStart.length) : ''

  return groupParts(replySentences(tail, { final: true, sealed: true }))
}

/** The same yes can arrive twice (the user's transcript, then the voice's hand-off of it): one
 *  arriving this soon after a part started is that yes again, never a skip to the part after. */
export const CONTINUE_DEDUPE_MS = 6_000

/** The unsaid parts of the last long answer, said one per yes, and the delegation they belong to. */
export class SpokenParts {
  private parts: string[] = []
  private next = 0
  private owner: null | string = null
  private lastTakenAt = Number.NEGATIVE_INFINITY

  get pending(): boolean {
    return this.next < this.parts.length
  }

  get delegationId(): null | string {
    return this.owner
  }

  /** The parts after the start just said (replacing any earlier answer's). */
  hold(delegationId: null | string, parts: readonly string[]): void {
    this.parts = [...parts]
    this.next = 0
    this.owner = delegationId
    this.lastTakenAt = Number.NEGATIVE_INFINITY
  }

  /** A yes, `now`: the next part's utterance; `''` for the same yes heard again; null when no
   *  part waits. */
  take(now: number): null | string {
    if (now - this.lastTakenAt < CONTINUE_DEDUPE_MS) {
      return this.pending || this.owner !== null ? '' : null
    }

    if (!this.pending) {
      return null
    }

    const part = this.parts[this.next++]
    this.lastTakenAt = now

    return partUtterance(part, !this.pending)
  }

  /** A yes `now` is answered here (a part said, or the same yes again): not a new request. */
  answers(now: number): boolean {
    return this.pending || (this.owner !== null && now - this.lastTakenAt < CONTINUE_DEDUPE_MS)
  }

  clear(): void {
    this.parts = []
    this.next = 0
    this.owner = null
    this.lastTakenAt = Number.NEGATIVE_INFINITY
  }
}
