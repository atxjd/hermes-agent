"""Tests for standalone `?screen=1` viewer installation and desktop password-paste bridge."""

from __future__ import annotations

from pathlib import Path
import pytest

from bots.desktop.direct_screen import DIRECT_ASSET_NAME, install_direct_screen
from bots.desktop.rfb_filter import _MAX_CUT_TEXT


def test_install_direct_screen_is_idempotent_and_includes_desktop_paste_bridge(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    index = tmp_path / "index.html"
    index.write_text('<script type="module" crossorigin src="./assets/index-abc123.js"></script>\n', encoding="utf-8")
    rfb = assets / "rfb-xyz987.js"
    rfb.write_text("export default class RFB {}\n", encoding="utf-8")

    first = install_direct_screen(tmp_path)
    second = install_direct_screen(tmp_path)
    assert first == second

    custom = install_direct_screen(tmp_path, asset_name="custom-direct.js")
    assert custom["entry"] == "index-abc123.js"
    restored = install_direct_screen(tmp_path)
    assert restored == first

    html = index.read_text(encoding="utf-8")
    assert html.count(DIRECT_ASSET_NAME) == 1
    assert f'./assets/{DIRECT_ASSET_NAME}?v={first["version"]}' in html

    js = (assets / DIRECT_ASSET_NAME).read_text(encoding="utf-8")
    assert "get('screen') !== '1'" in js
    assert "await import('./index-abc123.js')" in js
    assert "await import('./rfb-xyz987.js')" in js
    assert "socket-ticket?socket=gateway" in js
    assert "display.observe" in js
    assert "/api/display/ws" in js and "display_ticket" in js
    assert "display.lease.acquire" in js and "display.lease.release" in js
    assert "setTimeout(fail" in js
    assert f"MAX_CUT_TEXT = {_MAX_CUT_TEXT}" in js

    # Desktop paste & modifier-release contract (prevents hidden 1px mobile shim regression)
    assert "width:1px;opacity:0" not in js
    assert 'id="pastebox"' in js
    assert "input.addEventListener('paste'" in js
    assert "window.addEventListener('paste'" in js
    assert "e.stopImmediatePropagation()" in js
    assert "'ControlLeft'" in js and "'MetaLeft'" in js

    rfb.unlink()
    with pytest.raises(ValueError):
        install_direct_screen(tmp_path)
