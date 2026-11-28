"""Contract tests for vendor-neutral gateway and Kanban extension seams."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from gateway.bot_loop_guard import BotLoopGuard, BotLoopGuardSettings
from hermes_cli.kanban_db import STICKY_BLOCK_KINDS, _has_sticky_block
from hermes_cli.plugins import VALID_HOOKS


def test_sticky_block_kinds_preserve_custom_sticky_events() -> None:
    assert {"blocked", "block_loop_detected", "triage_blocked"} <= set(STICKY_BLOCK_KINDS)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, payload TEXT)"
    )
    for kind in ("block_loop_detected", "triage_blocked"):
        tid = f"t_0000000{1 if kind == 'block_loop_detected' else 2}"
        conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?, ?, '{}')", (tid, kind))
        assert _has_sticky_block(conn, tid) is True
        conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?, 'unblocked', '{}')", (tid,))
        assert _has_sticky_block(conn, tid) is False


def test_bot_loop_guard_thread_chain_scope_and_peer_mention_exemption() -> None:
    assert "resolve_bot_loop_guard" in VALID_HOOKS
    assert "on_gateway_message_gated" in VALID_HOOKS

    settings = BotLoopGuardSettings(chain_scope="thread", max_hops=4)
    guard = BotLoopGuard(settings=lambda: settings)
    conv = ("default", "slack", "C100")

    # Thread 1 bot ask + reply
    assert guard.chain_admit(conv, "UBOT1", "first ask", is_bot=True, thread_id="100.1") == (True, "ok")
    guard.note_reply(conv, "UBOT1", thread_id="100.1")

    # Same bot in Thread 1 without peer_mention -> suppressed as reply_to_reply
    assert guard.chain_admit(conv, "UBOT1", "follow up", is_bot=True, thread_id="100.1") == (
        False,
        "reply_to_reply",
    )

    # Same bot in Thread 2 -> independent exchange under chain_scope="thread"
    assert guard.chain_admit(conv, "UBOT1", "follow up", is_bot=True, thread_id="200.1") == (True, "ok")

    # Same bot in Thread 1 WITH peer_mention=True -> admitted as peer_mention hop
    assert guard.chain_admit(
        conv, "UBOT1", "explicit new mention", is_bot=True, thread_id="100.1", peer_mention=True
    ) == (True, "peer_mention")

    # Unrecoverable billing failure in Thread 1 holds Thread 1 only, leaving Thread 2 open
    guard.settle_turn(conv, {"failed": True, "failure_reason": "billing"}, thread_id="100.1")
    assert guard.chain_admit(conv, "UBOT2", "new ask", is_bot=True, thread_id="100.1") == (False, "held")
    assert guard.chain_admit(conv, "UBOT2", "new ask", is_bot=True, thread_id="200.1") == (True, "ok")
    assert guard.chain_admit(conv, "UHUMAN", "fixed billing", is_bot=False, thread_id="100.1") == (True, "human")
    assert guard.chain_admit(conv, "UBOT2", "retry ask", is_bot=True, thread_id="100.1") == (True, "ok")


def test_base_platform_adapter_emit_message_gated_dispatches_metadata_only(monkeypatch) -> None:
    from gateway.platforms.base import BasePlatformAdapter
    import hermes_cli.lifecycle as lifecycle

    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "on_gateway_message_gated")
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: captured.append((name, kw)) or [])

    dummy = SimpleNamespace(platform=SimpleNamespace(value="slack"), name="slack")
    BasePlatformAdapter._emit_message_gated(
        dummy,
        gate="thread_require_mention",
        reason="unmentioned_thread_reply",
        chat_id="C123",
        thread_id="1700000000.000001",
        user_id="U456",
        team_id="T789",
    )
    assert len(captured) == 1
    hook_name, payload = captured[0]
    assert hook_name == "on_gateway_message_gated"
    assert payload["platform"] == "slack"
    assert payload["gate"] == "thread_require_mention"
    assert payload["chat_id"] == "C123"
    assert payload["thread_id"] == "1700000000.000001"
    assert payload["user_id"] == "U456"
    assert "text" not in payload
