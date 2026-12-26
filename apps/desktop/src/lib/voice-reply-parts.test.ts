import { describe, expect, it } from 'vitest'

import { sanitizeTextForSpeech } from './speech-text'
import { replySentences } from './voice-live-reply'
import {
  closingAsk,
  CONTINUE_DEDUPE_MS,
  handOffBatches,
  handOffGroups,
  isContinueReply,
  isDeclineReply,
  KEEP_GOING_PROMPT,
  LONG_REPLY_PAUSE_WORDS,
  PAUSE_MIN_REST_WORDS,
  replySegments,
  sayableSentences,
  SPOKEN_HANDOFF_WORDS,
  SpokenParts
} from './voice-reply-parts'

const words = (text: string) => text.split(/\s+/).filter(Boolean)
const count = (sentences: readonly string[]) => sentences.reduce((sum, s) => sum + words(s).length, 0)

/** A sentence of `n` distinct words, so a lost or repeated word shows. */
let seed = 0
const tag = (k: number): string => (k < 26 ? String.fromCharCode(97 + k) : tag(Math.floor(k / 26) - 1) + tag(k % 26))
const sentence = (n: number) => `${Array.from({ length: n }, () => `w${tag(seed++)}`).join(' ')}.`
const sentences = (k: number, n = 10) => Array.from({ length: k }, () => sentence(n)).join(' ')

describe('replySegments', () => {
  it('says a short reply whole, unchanged: one segment, no pause', () => {
    const reply = 'Your next meeting is at three with Dana. Shall I move it?'

    expect(replySegments(reply)).toEqual([['Your next meeting is at three with Dana.', 'Shall I move it?']])
  })

  it('says a reply up to the pause limit whole', () => {
    const reply = sentences(LONG_REPLY_PAUSE_WORDS / 10)

    expect(words(reply)).toHaveLength(LONG_REPLY_PAUSE_WORDS)
    expect(replySegments(reply)).toHaveLength(1)
  })

  it('pauses a very long reply once, and loses or repeats no word', () => {
    const reply = sentences(40) // 400 words
    const segments = replySegments(reply)

    expect(segments).toHaveLength(2)
    expect(count(segments[0])).toBe(LONG_REPLY_PAUSE_WORDS)
    expect(segments.flat().join(' ')).toBe(replySentences(reply, { final: true, sealed: true }).join(' '))
  })

  it('pauses at a section break past most of the limit rather than mid-section', () => {
    const first = sentences(18) // 180 words: past 60% of the limit
    const reply = `${first}\n\n${sentences(15)}`
    const segments = replySegments(reply)

    expect(segments).toHaveLength(2)
    expect(segments[0].join(' ')).toBe(first)
  })

  it('does not pause when too little would be left to ask about', () => {
    const reply = sentences(LONG_REPLY_PAUSE_WORDS / 10 + 3) // 30 words over

    expect(PAUSE_MIN_REST_WORDS).toBeGreaterThan(30)
    expect(replySegments(reply)).toHaveLength(1)
  })

  it('with voice.max_spoken_words, pauses before every that-many words', () => {
    const reply = sentences(20) // 200 words
    const segments = replySegments(reply, 60)

    expect(segments.length).toBeGreaterThanOrEqual(3)
    expect(segments.slice(0, -1).every(segment => count(segment) >= 60 && count(segment) < 70)).toBe(true)
    expect(segments.flat().join(' ')).toBe(replySentences(reply, { final: true, sealed: true }).join(' '))
  })

  it('speaks no URL or file path and no markdown (the existing speech cleaning)', () => {
    const reply = `## Plan\n\nSee [the doc](https://example.com/x) and /srv/data/a.txt for **all** of it. ${sentences(30)}`
    const said = replySegments(reply).flat().join(' ')

    expect(said).not.toMatch(/https?:|example\.com|\/srv\/|a\.txt|\*\*|##/)
    expect(said.startsWith('Plan See the doc and for all of it.')).toBe(true)
    expect(sanitizeTextForSpeech(reply)).toContain('See the doc')
  })
})

describe('sayableSentences', () => {
  it('holds a streaming long reply at its first possible pause until it is whole', () => {
    const reply = sentences(30) // 300 words, still streaming

    expect(sayableSentences(reply, false)).toBe(LONG_REPLY_PAUSE_WORDS / 10)
    expect(sayableSentences(reply, true)).toBe(LONG_REPLY_PAUSE_WORDS / 10)
  })

  it('lets a streaming short reply through', () => {
    expect(sayableSentences(sentences(5), false)).toBe(Number.POSITIVE_INFINITY)
  })
})

describe('handOffGroups', () => {
  it('hands whole sentences over in batches a barge-in can stop between, every word once', () => {
    const said = replySentences(sentences(9, 8), { final: true, sealed: true })
    const groups = handOffGroups(said)

    expect(groups.length).toBeGreaterThan(1)
    expect(groups.every(group => count(group) <= SPOKEN_HANDOFF_WORDS)).toBe(true)
    expect(groups.flat()).toEqual(said)
    expect(handOffBatches(said).join(' ')).toBe(said.join(' '))
  })
})

describe('closingAsk', () => {
  it('finds the closing question or request', () => {
    expect(closingAsk(`${sentences(3)} Shall I book it?`)).toBe('Shall I book it?')
    expect(closingAsk(`${sentences(3)} Let me know which one.`)).toBe('Let me know which one.')
    expect(closingAsk(sentences(3))).toBe('')
  })
})

describe('isContinueReply / isDeclineReply', () => {
  it.each(['yes', 'Yeah, go on.', 'next', 'keep going', 'sure, continue', 'Go ahead please'])('%s is a yes', text => {
    expect(isContinueReply(text)).toBe(true)
    expect(isDeclineReply(text)).toBe(false)
  })

  it.each(['no', "No thanks, that's fine", 'stop', 'nope'])('%s is a no', text => {
    expect(isDeclineReply(text)).toBe(true)
    expect(isContinueReply(text)).toBe(false)
  })

  it('a new request is neither', () => {
    expect(isContinueReply('yes, and book the flight to Denver for Tuesday morning')).toBe(false)
    expect(isDeclineReply('what is on my calendar tomorrow')).toBe(false)
  })
})

describe('SpokenParts', () => {
  it('says the rest after a yes, then nothing more', () => {
    const parts = new SpokenParts()
    parts.hold('d1', [['Second part.']], '')

    expect(parts.pending).toBe(true)
    expect(parts.take(0)).toEqual(['Second part.'])
    expect(parts.pending).toBe(false)
    expect(parts.take(CONTINUE_DEDUPE_MS + 1)).toBeNull()
  })

  it('ends a segment with more to come on the prompt', () => {
    const parts = new SpokenParts()
    parts.hold('d1', [['Two.'], ['Three.']], '')

    expect(parts.take(0)).toEqual(['Two.', KEEP_GOING_PROMPT])
    expect(parts.take(CONTINUE_DEDUPE_MS + 1)).toEqual(['Three.'])
  })

  it('the same yes heard twice (transcript, then hand-off) says the rest once', () => {
    const parts = new SpokenParts()
    parts.hold('d1', [['Two.'], ['Three.']], '')

    expect(parts.take(1_000)).toEqual(['Two.', KEEP_GOING_PROMPT])
    expect(parts.take(1_500)).toEqual([])
    expect(parts.answers(1_500)).toBe(true)
  })

  it('a no drops the rest and still gives the closing question', () => {
    const parts = new SpokenParts()
    parts.hold('d1', [['More detail.', 'Shall I book it?']], 'Shall I book it?')

    expect(parts.decline()).toBe('Shall I book it?')
    expect(parts.pending).toBe(false)
    expect(parts.take(CONTINUE_DEDUPE_MS + 1)).toBeNull()
  })

  it('a new request, steer or cancel (clear) drops every unsaid segment', () => {
    const parts = new SpokenParts()
    parts.hold('d1', [['Two.'], ['Three.']], 'Three?')
    parts.clear()

    expect(parts.pending).toBe(false)
    expect(parts.delegationId).toBeNull()
    expect(parts.take(0)).toBeNull()
    expect(parts.decline()).toBe('')
  })
})
