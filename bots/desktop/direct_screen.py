"""Install the standalone `?screen=1` remote-desktop viewer onto a prebuilt Webapp bundle.

When a prebuilt `dist-webapp` tree is packaged into a desktop container image without rebuilding the
Node workspace, running `python -m bots.desktop.direct_screen` wires the same `?screen=1` standalone
RFB viewer that `apps/desktop/src/entry.ts` + `apps/desktop/src/direct-screen.ts` provide in source
builds, including:
  - Authenticated same-origin gateway + display WebSocket ticket exchange;
  - Lease-gated Take over / Hand back controls;
  - A visible masked header paste input (`#pastebox`) outside `[data-remote-screen]` plus a capture-phase
    `Ctrl+V` / `Cmd+V` bridge that stops noVNC's canvas keyboard grab from swallowing desktop paste
    shortcuts and releases held X11 Control/Meta modifiers before streaming paced keystrokes.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re

DEFAULT_WEBAPP_DIST = Path("/opt/hermes/apps/desktop/dist-webapp")
DIRECT_ASSET_NAME = "direct-screen.js"

_ENTRY_SCRIPT_RE = re.compile(
    r'<script type="module" crossorigin src="\./assets/([\w-]+\.js)(?:\?v=[\w-]+)?"></script>'
)
_FORWARDED_INDEX_RE = re.compile(r"await import\('\./(index-[\w-]+\.js)'\)")

_VIEWER_TEMPLATE = r"""
if (new URLSearchParams(location.search).get('screen') !== '1') {
  await import('./__ENTRY__')
} else {
  const MAX_CUT_TEXT = 262144
  document.title = 'Remote desktop'
  document.body.style.cssText = 'margin:0;background:#111;color:white;height:100dvh;display:flex;flex-direction:column'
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
  for (const b of document.querySelectorAll('button')) b.style.cssText='background:white;color:#123;padding:8px 12px;border-radius:6px;font-weight:600;cursor:pointer'
  const status = document.querySelector('[role=status]')
  const control = document.querySelector('#control')
  const sendBtn = document.querySelector('#sendtext')
  const input = document.querySelector('#pastebox')
  const screen = document.querySelector('[data-remote-screen]')
  let client, gateway, stream, timer, viewer, stopped = false, id = 0, typing = false
  const pending = new Map()
  function fail() {
    if (stopped) return
    stopped = true
    clearTimeout(timer)
    control.disabled = sendBtn.disabled = input.disabled = true
    status.textContent += ' failed. Tap Reconnect.'
    stream?.close(1000)
    gateway?.close(1000)
  }
  function stage(label) {
    if (stopped) throw Error()
    status.textContent = label
    clearTimeout(timer)
    timer = setTimeout(fail, 16000)
  }
  function socket(path, name, ticket) {
    if (!ticket || stopped) throw Error()
    const url = new URL(path, location.href)
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    url.searchParams.set(name, ticket)
    const ws = new WebSocket(url)
    ws.addEventListener('close', fail)
    return ws
  }
  function rpc(method, params={}) {
    return new Promise((resolve,reject) => {
      pending.set(++id,{resolve,reject})
      gateway.send(JSON.stringify({jsonrpc:'2.0',id,method,params:{...params,profile:'default'}}))
    })
  }
  function setControl(held) {
    if (stopped) return
    clearTimeout(timer)
    client.viewOnly = !held
    control.disabled = false
    sendBtn.disabled = !held
    input.disabled = !held
    input.style.opacity = held ? '1' : '0.5'
    control.textContent = held ? 'Hand back' : 'Take over'
    status.textContent = held ? 'You have control · Click remote field, then paste in top box' : 'Live · View only (click Take over)'
    if (!held) { input.value = ''; input.blur() }
  }
  async function typeIntoRemote(raw) {
    const chars = String(raw || '')
    input.value = ''
    if (!chars || input.disabled || !client || client.viewOnly || typing) return
    typing = true
    try {
      for (const [ks, cd] of [[0xffe3,'ControlLeft'],[0xffe4,'ControlRight'],[0xffe7,'MetaLeft'],[0xffe8,'MetaRight']]) {
        client.sendKey(ks, cd, false)
      }
      if (chars.length <= MAX_CUT_TEXT) {
        client.clipboardPasteFrom?.(chars)
      }
      for (const ch of chars) {
        const code = ch.codePointAt(0)
        if (code === 10 || code === 13) continue
        client.sendKey(code < 256 ? code : 0x1000000 + code)
        await new Promise(r => setTimeout(r, 12))
      }
      status.textContent = `Typed ${chars.length} chars into remote field`
      client.focus?.()
    } finally {
      typing = false
    }
  }
  document.querySelector('#retry').onclick = () => location.reload()
  input.addEventListener('paste', e => {
    e.preventDefault()
    e.stopPropagation()
    const pasted = e.clipboardData?.getData('text') || ''
    if (pasted) void typeIntoRemote(pasted)
  })
  sendBtn.onclick = () => {
    if (input.value) void typeIntoRemote(input.value)
    else input.focus()
  }
  input.addEventListener('keydown', e => {
    e.stopPropagation()
    if (e.key === 'Enter' && input.value) {
      e.preventDefault()
      void typeIntoRemote(input.value)
    }
  })
  window.addEventListener('paste', e => {
    if (document.activeElement === input || !client || client.viewOnly) return
    const pasted = e.clipboardData?.getData('text') || ''
    if (pasted) {
      e.preventDefault()
      void typeIntoRemote(pasted)
    }
  }, true)
  screen.addEventListener('keydown', e => {
    if (!client || client.viewOnly) return
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'v' || e.key === 'V')) {
      e.stopImmediatePropagation()
      input.focus()
    }
  }, true)
  control.onclick = async () => {
    const take = client.viewOnly
    control.disabled = true
    stage(take ? 'Taking control' : 'Returning control')
    try {
      const {lease} = await rpc(take ? 'display.lease.acquire' : 'display.lease.release',{viewer_id:viewer})
      setControl(take && lease.holder === 'human')
    } catch { fail() }
  }
  addEventListener('pagehide', () => { stream?.close(1000); gateway?.close(1000) })
  try {
    stage('Loading viewer')
    const {default:RFB} = await import('./__RFB_FILE__')
    stage('Checking sign-in')
    const response = await fetch('/api/webapp/socket-ticket?socket=gateway',{method:'POST',credentials:'same-origin'})
    if (!response.ok) throw Error()
    stage('Connecting to gateway')
    gateway = socket('/api/ws?native_dial=browser','ticket',(await response.json()).ticket)
    gateway.onmessage = event => {
      const msg = JSON.parse(event.data)
      const request = pending.get(msg.id)
      if (request) {
        pending.delete(msg.id)
        if (msg.error) request.reject()
        else request.resolve(msg.result)
      }
      if (msg.method === 'display.lease' && client && msg.params?.lease?.holder === 'agent') setControl(false)
    }
    await new Promise(resolve => gateway.onopen = resolve)
    stage('Checking desktop')
    if (!(await rpc('display.status')).running) {
      stage('Starting desktop')
      await rpc('display.start')
    }
    stage('Requesting screen')
    const observe = await rpc('display.observe')
    viewer = observe.viewer_id
    stage('Opening screen stream')
    stream = socket('/api/display/ws','display_ticket',observe.ticket)
    stream.binaryType = 'arraybuffer'
    stream.addEventListener('open', () => stage('Waiting for desktop image'))
    client = new RFB(screen,stream,{shared:true})
    client.viewOnly = true
    client.scaleViewport = true
    client.resizeSession = false
    client.addEventListener('connect', () => setControl(false))
    client.addEventListener('disconnect', fail)
  } catch { fail() }
}
"""


def install_direct_screen(
    dist_root: Path | None = None,
    *,
    asset_name: str = DIRECT_ASSET_NAME,
) -> dict[str, str]:
    root = Path(dist_root or os.environ.get("HERMES_WEBAPP_DIST") or DEFAULT_WEBAPP_DIST)
    assets = root / "assets"
    index = root / "index.html"
    html = re.sub(r'<script type="module" src="\./assets/[\w-]*screen[^"]*"></script>', "", index.read_text(encoding="utf-8"))
    matches = _ENTRY_SCRIPT_RE.findall(html)
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one module entry script in {index}, found {len(matches)}")
    current_entry = matches[0]
    if not current_entry.startswith("index-"):
        forwarded = _FORWARDED_INDEX_RE.findall((assets / current_entry).read_text(encoding="utf-8"))
        if len(forwarded) != 1:
            raise ValueError(f"Could not recover original index-*.js entry from {assets / current_entry}")
        entry = forwarded[0]
    else:
        entry = current_entry

    rfb_candidates = sorted(assets.glob("rfb-*.js"))
    if len(rfb_candidates) != 1:
        raise ValueError(f"Expected exactly one rfb-*.js bundle in {assets}, found {len(rfb_candidates)}")
    rfb = rfb_candidates[0]

    rendered = _VIEWER_TEMPLATE.replace("__ENTRY__", entry).replace("__RFB_FILE__", rfb.name)
    version = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:8]

    target = assets / asset_name
    tmp_asset = target.with_suffix(".js.new")
    tmp_asset.write_text(rendered, encoding="utf-8")
    tmp_asset.chmod(0o644)
    tmp_asset.replace(target)

    tag_src = f"./assets/{asset_name}?v={version}"
    updated_html = _ENTRY_SCRIPT_RE.sub(
        f'<script type="module" crossorigin src="{tag_src}"></script>',
        html,
        count=1,
    )
    tmp_index = index.with_suffix(".html.new")
    tmp_index.write_text(updated_html, encoding="utf-8")
    tmp_index.chmod(0o644)
    tmp_index.replace(index)
    return {
        "asset": str(target),
        "entry": entry,
        "rfb": rfb.name,
        "version": version,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Install standalone ?screen=1 remote desktop viewer onto dist-webapp.")
    parser.add_argument("--webapp-dist", type=Path, default=None, help="Path to built dist-webapp directory.")
    parser.add_argument("--asset-name", default=DIRECT_ASSET_NAME, help="Generated asset filename inside assets/.")
    args = parser.parse_args()
    install_direct_screen(args.webapp_dist, asset_name=args.asset_name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
