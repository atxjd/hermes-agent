// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

type MockRfbInstance = {
  addEventListener: (type: string, listener: () => void) => void
  clipboardCalls: string[]
  clipboardPasteFrom: (text: string) => void
  emit: (type: string) => void
  focus: () => void
  focused: number
  keyCalls: Array<{ code?: string | null; down?: boolean; keysym: number }>
  resizeSession: boolean
  scaleViewport: boolean
  sendKey: (keysym: number, code?: string | null, down?: boolean) => void
  viewOnly: boolean
}

const rfbInstances: MockRfbInstance[] = []

vi.mock('@novnc/novnc', () => ({
  default: class FakeRFB {
    clipboardCalls: string[] = []
    focused = 0
    keyCalls: Array<{ code?: string | null; down?: boolean; keysym: number }> = []
    listeners = new Map<string, Array<() => void>>()
    resizeSession = true
    scaleViewport = false
    viewOnly = false

    constructor() {
      rfbInstances.push(this)
    }

    addEventListener(type: string, listener: () => void): void {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }

    clipboardPasteFrom(text: string): void {
      this.clipboardCalls.push(text)
    }

    emit(type: string): void {
      for (const fn of this.listeners.get(type) ?? []) {
        fn()
      }
    }

    focus(): void {
      this.focused += 1
    }

    sendKey(keysym: number, code?: string | null, down?: boolean): void {
      this.keyCalls.push({ code, down, keysym })
    }
  }
}))

class FakeWebSocket {
  binaryType = 'blob'
  listeners = new Map<string, Array<() => void>>()
  onmessage: ((event: { data: string }) => void) | null = null
  onopen: (() => void) | null = null
  sent: string[] = []
  url: string

  constructor(url: URL | string) {
    this.url = String(url)
    queueMicrotask(() => {
      this.onopen?.()
      for (const fn of this.listeners.get('open') ?? []) {
        fn()
      }
    })
  }

  addEventListener(type: string, listener: () => void): void {
    const list = this.listeners.get(type) ?? []
    list.push(listener)
    this.listeners.set(type, list)
  }

  close(): void {}

  send(raw: string): void {
    this.sent.push(raw)
    const req = JSON.parse(raw) as { id: number; method: string }
    let result: Record<string, unknown> = {}
    if (req.method === 'display.status') {
      result = { running: true }
    } else if (req.method === 'display.observe') {
      result = { ticket: 'disp-1', viewer_id: 'viewer-1' }
    } else if (req.method === 'display.lease.acquire') {
      result = { lease: { holder: 'human' } }
    } else if (req.method === 'display.lease.release') {
      result = { lease: { holder: 'none' } }
    }
    queueMicrotask(() => {
      this.onmessage?.({ data: JSON.stringify({ id: req.id, jsonrpc: '2.0', result }) })
    })
  }
}

afterEach(() => {
  rfbInstances.length = 0
  document.body.replaceChildren()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('bootDirectScreen', () => {
  it('acquires control, intercepts Ctrl+V before canvas grab, releases modifiers, and types pasted secrets', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        json: async () => ({ ticket: 'gw-1' }),
        ok: true
      }))
    )
    vi.stubGlobal('WebSocket', FakeWebSocket)

    const { bootDirectScreen } = await import('./direct-screen')
    await bootDirectScreen()

    expect(rfbInstances).toHaveLength(1)
    const rfb = rfbInstances[0]!
    rfb.emit('connect')

    const control = document.querySelector<HTMLButtonElement>('#control')!
    const pastebox = document.querySelector<HTMLInputElement>('#pastebox')!
    const screenEl = document.querySelector<HTMLElement>('[data-remote-screen]')!

    expect(rfb.viewOnly).toBe(true)
    expect(pastebox.disabled).toBe(true)
    expect(control.textContent).toBe('Take over')

    control.click()
    await vi.waitFor(() => {
      expect(rfb.viewOnly).toBe(false)
    })
    expect(pastebox.disabled).toBe(false)
    expect(control.textContent).toBe('Hand back')

    let bubbleReachedCanvas = false
    const canvas = document.createElement('canvas')
    canvas.addEventListener('keydown', () => {
      bubbleReachedCanvas = true
    })
    screenEl.append(canvas)

    const ctrlV = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ctrlKey: true, key: 'v' })
    canvas.dispatchEvent(ctrlV)
    expect(bubbleReachedCanvas).toBe(false)
    expect(document.activeElement).toBe(pastebox)

    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: { getData: (kind: string) => (kind === 'text' ? 'Ab!' : '') }
    })
    pastebox.dispatchEvent(pasteEvent)

    await vi.waitFor(() => {
      expect(rfb.focused).toBe(1)
    })
    expect(rfb.clipboardCalls).toEqual(['Ab!'])
    expect(rfb.keyCalls.slice(0, 4)).toEqual([
      { code: 'ControlLeft', down: false, keysym: 0xffe3 },
      { code: 'ControlRight', down: false, keysym: 0xffe4 },
      { code: 'MetaLeft', down: false, keysym: 0xffe7 },
      { code: 'MetaRight', down: false, keysym: 0xffe8 }
    ])
    expect(rfb.keyCalls.slice(4).map(k => k.keysym)).toEqual([65, 98, 33])

    control.click()
    await vi.waitFor(() => {
      expect(rfb.viewOnly).toBe(true)
    })
    expect(pastebox.disabled).toBe(true)
    expect(control.textContent).toBe('Take over')
  })
})
