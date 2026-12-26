import { describe, expect, it } from 'vitest'

import { capSpokenReply } from './voice-reply-length'
import {
  CONTINUE_DEDUPE_MS,
  groupParts,
  isContinueReply,
  isDeclineReply,
  LAST_PART_LEAD,
  laterParts,
  NEXT_PART_PROMPT,
  partUtterance,
  SPOKEN_PART_WORDS,
  SPOKEN_WORD_CAP,
  SpokenParts
} from './voice-reply-parts'

const words = (text: string) => text.split(/\s+/).filter(Boolean)

/** A sentence of `n` distinct words, so a lost or repeated word shows. */
let seed = 0
const tag = (k: number): string => (k < 26 ? String.fromCharCode(97 + k) : tag(Math.floor(k / 26) - 1) + tag(k % 26))
const sentence = (n: number) => `${Array.from({ length: n }, () => `w${tag(seed++)}`).join(' ')}.`

describe('groupParts', () => {
  it('splits a long reply at sentence breaks into parts of about 60 words, none over the cap', () => {
    const sentences = Array.from({ length: 20 }, () => sentence(12))
    const parts = groupParts(sentences)

    expect(parts.length).toBeGreaterThan(2)
    for (const part of parts) {
      expect(words(part).length).toBeLessThanOrEqual(SPOKEN_WORD_CAP)
      expect(part.endsWith('.')).toBe(true)
    }
    // Every part but the last fills to about SPOKEN_PART_WORDS.
    for (const part of parts.slice(0, -1)) {
      expect(words(part).length).toBeGreaterThan(SPOKEN_PART_WORDS - 12)
    }
  })

  it('loses and repeats no word: the parts are exact slices of the sentences, in order', () => {
    const sentences = Array.from({ length: 17 }, (_, i) => sentence(5 + (i % 9)))
    const parts = groupParts(sentences)

    expect(parts.join(' ')).toBe(sentences.join(' '))
  })

  it('splits a run-on sentence past the cap at a clause break', () => {
    const list = `${Array.from({ length: 150 }, (_, i) => `item${tag(i)},`).join(' ')} done.`
    const parts = groupParts([list])

    expect(parts.length).toBeGreaterThan(1)
    expect(parts.join(' ')).toBe(list)
    for (const part of parts) {
      expect(words(part).length).toBeLessThanOrEqual(SPOKEN_WORD_CAP)
    }
  })

  it('folds a short tail into the part before it while both fit the cap', () => {
    const parts = groupParts([sentence(50), sentence(12), sentence(10)])

    expect(parts).toHaveLength(1)
  })
})

describe('laterParts', () => {
  it('gives the rest of a cut reply after the start capSpokenReply said, keeping its closing question', () => {
    const body = Array.from({ length: 14 }, () => sentence(12)).join(' ')
    const raw = `${body} Which one would you like?`
    const capped = capSpokenReply(raw)

    expect(capped.cut).toBe(true)
    const parts = laterParts(raw, capped.text)

    expect(parts.length).toBeGreaterThanOrEqual(2)
    expect(parts.at(-1)?.endsWith('Which one would you like?')).toBe(true)
    // Start plus parts is the whole reply: nothing lost, nothing said twice.
    expect(`${capped.text} ${parts.join(' ')}`).toBe(raw)
  })

  it('a short reply is not cut and has no later parts', () => {
    const raw = 'Lisbon is warmest at 24 degrees. Madrid is 12.'

    expect(capSpokenReply(raw).cut).toBe(false)
    expect(laterParts(raw, raw)).toEqual([])
  })

  it('speaks no URL or file path from the rest of the reply', () => {
    const raw = `${sentence(70)} See https://example.com/x and /srv/data/file.txt for more. ${sentence(40)}`
    const capped = capSpokenReply(raw)
    const said = laterParts(raw, capped.text).join(' ')

    expect(said).not.toContain('https://')
    expect(said).not.toContain('/srv/data')
  })
})

describe('partUtterance', () => {
  it('ends a part with more to come on the question and opens the last with its lead', () => {
    expect(partUtterance('A b c.', false)).toBe(`A b c. ${NEXT_PART_PROMPT}`)
    expect(partUtterance('A b c.', true)).toBe(`${LAST_PART_LEAD} A b c.`)
  })
})

describe('isContinueReply / isDeclineReply', () => {
  it.each(['Yes.', 'yeah', 'Go on.', 'Next.', 'Sure, go ahead.', 'Next part please', 'Keep going', 'Continue.'])(
    '%s is a yes',
    text => {
      expect(isContinueReply(text)).toBe(true)
      expect(isDeclineReply(text)).toBe(false)
    }
  )

  it.each(['No.', 'No thanks.', "Nah, that's fine.", "That's enough."])('%s is a no', text => {
    expect(isDeclineReply(text)).toBe(true)
    expect(isContinueReply(text)).toBe(false)
  })

  it.each(['Yes, and book the 7 pm table at Hestia for four people tonight please', 'What is the weather in Paris?'])(
    '%s is a request, not an answer',
    text => {
      expect(isContinueReply(text)).toBe(false)
      expect(isDeclineReply(text)).toBe(false)
    }
  )
})

describe('SpokenParts', () => {
  it('says one part per yes, the last opened by its lead, then nothing', () => {
    const parts = new SpokenParts()
    parts.hold('d1', ['One.', 'Two.', 'Three.'])

    expect(parts.take(0)).toBe(`One. ${NEXT_PART_PROMPT}`)
    expect(parts.take(CONTINUE_DEDUPE_MS)).toBe(`Two. ${NEXT_PART_PROMPT}`)
    expect(parts.take(CONTINUE_DEDUPE_MS * 2)).toBe(`${LAST_PART_LEAD} Three.`)
    expect(parts.pending).toBe(false)
    expect(parts.take(CONTINUE_DEDUPE_MS * 4)).toBeNull()
  })

  it('the same yes heard twice (transcript, then hand-off) says the part once', () => {
    const parts = new SpokenParts()
    parts.hold('d1', ['One.', 'Two.'])

    expect(parts.take(1_000)).toBe(`One. ${NEXT_PART_PROMPT}`)
    expect(parts.answers(1_500)).toBe(true)
    expect(parts.take(1_500)).toBe('')
    expect(parts.take(1_000 + CONTINUE_DEDUPE_MS)).toBe(`${LAST_PART_LEAD} Two.`)
    // The hand-off of that last yes is still answered here, not a new request.
    expect(parts.answers(1_200 + CONTINUE_DEDUPE_MS)).toBe(true)
  })

  it('clear drops every unsaid part', () => {
    const parts = new SpokenParts()
    parts.hold('d1', ['One.', 'Two.'])
    parts.clear()

    expect(parts.pending).toBe(false)
    expect(parts.answers(0)).toBe(false)
    expect(parts.take(0)).toBeNull()
  })
})
