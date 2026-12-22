/**
 * Standalone `?screen=1` remote-desktop viewer for browser-hosted gateways.
 *
 * Connects directly over same-origin gateway and display WebSocket tickets,
 * starts in view-only mode until the viewer acquires the display lease, and
 * provides a visible masked header paste input (`#pastebox`) plus capture-phase
 * `Ctrl+V` / `Cmd+V` forwarding so desktop browsers can paste credentials into
 * remote X11 fields without noVNC's canvas keydown handler swallowing paste.
 */

type DirectRfb = {
  viewOnly: boolean
  scaleViewport: boolean
  resizeSession: boolean
  addEventListener: (type: string, listener: () => void) => void
  sendKey: (keysym: number, code?: string | null, down?: boolean) => void
  clipboardPasteFrom?: (text: string) => void
  focus?: () => void
}

type DirectRfbCtor = new (
  target: HTMLElement,
  urlOrChannel: WebSocket,
  options?: { shared?: boolean }
) => DirectRfb

const MAX_CUT_TEXT = 262_144
const STAGE_TIMEOUT_MS = 16_000
const KEYSTROKE_PACE_MS = 12

const MODIFIER_RELEASES: ReadonlyArray<readonly [number, string]> = [
  [0xffe3, 'ControlLeft'],
  [0xffe4, 'ControlRight'],
  [0xffe7, 'MetaLeft'],
  [0xffe8, 'MetaRight']
]

export async function bootDirectScreen(): Promise<void> {
  document.title = 'Remote desktop'
  document.body.style.cssText =
    'margin:0;background:#111;color:white;height:100dvh;display:flex;flex-direction:column'
  document.body.innerHTML = `<header style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:6px 10px;background:#15343b;font:14px sans-serif">
    <span style="flex:1;min-width:160px" role="status"></span>
    <input id="pastebox" type="password" autocomplete="off" spellcheck="false" disabled
      placeholder="1. Click remote field  2. Paste here (Ctrl+V / right-click)"
      aria-label="Paste password or text into active remote field"
      style="width:330px;max-width:48vw;padding:8px 10px;border-radius:6px;border:1px solid #67e8f9;background:#0b1f24;color:#fff;font:13px sans-serif;opacity:0.5">
    <button id="sendtext" disabled>Type</button>
    <button id="control" disabled>Take over</button>
    <button id="retry">Reconnect</button>
    </header><div data-remote-screen style="min-height:0;flex:1;overflow:hidden"></div>`

  for (const btn of Array.from(document.querySelectorAll('button'))) {
    btn.style.cssText =
      'background:white;color:#123;padding:8px 12px;border-radius:6px;font-weight:600;cursor:pointer'
  }

  const status = document.querySelector<HTMLElement>('[role=status]')!
  const control = document.querySelector<HTMLButtonElement>('#control')!
  const sendBtn = document.querySelector<HTMLButtonElement>('#sendtext')!
  const input = document.querySelector<HTMLInputElement>('#pastebox')!
  const screen = document.querySelector<HTMLElement>('[data-remote-screen]')!

  let client: DirectRfb | undefined
  let gateway: WebSocket | undefined
  let stream: WebSocket | undefined
  let timer: ReturnType<typeof setTimeout> | undefined
  let viewer = ''
  let stopped = false
  let rpcId = 0
  let typing = false
  const pending = new Map<number, { resolve: (value: Record<string, unknown>) => void; reject: () => void }>()

  const fail = (): void => {
    if (stopped) {
      return
    }
    stopped = true
    clearTimeout(timer)
    control.disabled = true
    sendBtn.disabled = true
    input.disabled = true
    status.textContent = `${status.textContent ?? ''} failed. Tap Reconnect.`
    stream?.close(1000)
    gateway?.close(1000)
  }

  const stage = (label: string): void => {
    if (stopped) {
      throw new Error('direct_screen_stopped')
    }
    status.textContent = label
    clearTimeout(timer)
    timer = setTimeout(fail, STAGE_TIMEOUT_MS)
  }

  const openSocket = (path: string, paramName: string, ticket: string): WebSocket => {
    if (!ticket || stopped) {
      throw new Error('direct_screen_missing_ticket')
    }
    const url = new URL(path, window.location.href)
    url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    url.searchParams.set(paramName, ticket)
    const ws = new WebSocket(url)
    ws.addEventListener('close', fail)
    return ws
  }

  const rpc = (method: string, params: Record<string, unknown> = {}): Promise<Record<string, unknown>> =>
    new Promise((resolve, reject) => {
      rpcId += 1
      pending.set(rpcId, { resolve, reject })
      gateway?.send(JSON.stringify({ jsonrpc: '2.0', id: rpcId, method, params: { ...params, profile: 'default' } }))
    })

  const setControl = (held: boolean): void => {
    if (stopped || !client) {
      return
    }
    clearTimeout(timer)
    client.viewOnly = !held
    control.disabled = false
    sendBtn.disabled = !held
    input.disabled = !held
    input.style.opacity = held ? '1' : '0.5'
    control.textContent = held ? 'Hand back' : 'Take over'
    status.textContent = held
      ? 'You have control · Click remote field, then paste in top box'
      : 'Live · View only (click Take over)'
    if (!held) {
      input.value = ''
      input.blur()
    }
  }

  const typeIntoRemote = async (raw: string): Promise<void> => {
    const chars = String(raw || '')
    input.value = ''
    if (!chars || input.disabled || !client || client.viewOnly || typing) {
      return
    }
    typing = true
    try {
      for (const [keysym, code] of MODIFIER_RELEASES) {
        client.sendKey(keysym, code, false)
      }
      if (chars.length <= MAX_CUT_TEXT) {
        client.clipboardPasteFrom?.(chars)
      }
      for (const ch of chars) {
        const code = ch.codePointAt(0) ?? 0
        if (code === 10 || code === 13) {
          continue
        }
        client.sendKey(code < 256 ? code : 0x1000000 + code)
        await new Promise(resolve => setTimeout(resolve, KEYSTROKE_PACE_MS))
      }
      status.textContent = `Typed ${chars.length} chars into remote field`
      client.focus?.()
    } finally {
      typing = false
    }
  }

  document.querySelector<HTMLButtonElement>('#retry')!.onclick = () => window.location.reload()

  input.addEventListener('paste', event => {
    event.preventDefault()
    event.stopPropagation()
    const pasted = event.clipboardData?.getData('text') ?? ''
    if (pasted) {
      void typeIntoRemote(pasted)
    }
  })

  sendBtn.onclick = () => {
    if (input.value) {
      void typeIntoRemote(input.value)
    } else {
      input.focus()
    }
  }

  input.addEventListener('keydown', event => {
    event.stopPropagation()
    if (event.key === 'Enter' && input.value) {
      event.preventDefault()
      void typeIntoRemote(input.value)
    }
  })

  window.addEventListener(
    'paste',
    event => {
      if (document.activeElement === input || !client || client.viewOnly) {
        return
      }
      const pasted = event.clipboardData?.getData('text') ?? ''
      if (pasted) {
        event.preventDefault()
        void typeIntoRemote(pasted)
      }
    },
    true
  )

  screen.addEventListener(
    'keydown',
    event => {
      if (!client || client.viewOnly) {
        return
      }
      if ((event.ctrlKey || event.metaKey) && !event.altKey && (event.key === 'v' || event.key === 'V')) {
        event.stopImmediatePropagation()
        input.focus()
      }
    },
    true
  )

  control.onclick = async () => {
    if (!client) {
      return
    }
    const take = client.viewOnly
    control.disabled = true
    stage(take ? 'Taking control' : 'Returning control')
    try {
      const result = await rpc(take ? 'display.lease.acquire' : 'display.lease.release', { viewer_id: viewer })
      const lease = (result.lease ?? {}) as { holder?: string }
      setControl(take && lease.holder === 'human')
    } catch {
      fail()
    }
  }

  window.addEventListener('pagehide', () => {
    stream?.close(1000)
    gateway?.close(1000)
  })

  try {
    stage('Loading viewer')
    const rfbMod = (await import('@novnc/novnc')) as unknown as { default: DirectRfbCtor }
    const RFB = rfbMod.default
    stage('Checking sign-in')
    const response = await fetch('/api/webapp/socket-ticket?socket=gateway', {
      method: 'POST',
      credentials: 'same-origin'
    })
    if (!response.ok) {
      throw new Error('ticket_refused')
    }
    const ticketBody = (await response.json()) as { ticket?: string }
    stage('Connecting to gateway')
    gateway = openSocket('/api/ws?native_dial=browser', 'ticket', ticketBody.ticket ?? '')
    gateway.onmessage = event => {
      const msg = JSON.parse(String(event.data)) as {
        id?: number
        error?: unknown
        result?: Record<string, unknown>
        method?: string
        params?: { lease?: { holder?: string } }
      }
      if (typeof msg.id === 'number') {
        const request = pending.get(msg.id)
        if (request) {
          pending.delete(msg.id)
          if (msg.error) {
            request.reject()
          } else {
            request.resolve(msg.result ?? {})
          }
        }
      }
      if (msg.method === 'display.lease' && client && msg.params?.lease?.holder === 'agent') {
        setControl(false)
      }
    }
    await new Promise<void>(resolve => {
      gateway!.onopen = () => resolve()
    })
    stage('Checking desktop')
    const displayStatus = (await rpc('display.status')) as { running?: boolean }
    if (!displayStatus.running) {
      stage('Starting desktop')
      await rpc('display.start')
    }
    stage('Requesting screen')
    const observe = (await rpc('display.observe')) as { viewer_id?: string; ticket?: string }
    viewer = observe.viewer_id ?? ''
    stage('Opening screen stream')
    stream = openSocket('/api/display/ws', 'display_ticket', observe.ticket ?? '')
    stream.binaryType = 'arraybuffer'
    stream.addEventListener('open', () => stage('Waiting for desktop image'))
    client = new RFB(screen, stream, { shared: true })
    client.viewOnly = true
    client.scaleViewport = true
    client.resizeSession = false
    client.addEventListener('connect', () => setControl(false))
    client.addEventListener('disconnect', fail)
  } catch {
    fail()
  }
}
