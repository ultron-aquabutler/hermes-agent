"""End-to-end replay of the t_53b4c2f6 structural-loop incident (t_ee5dfd86).

Reproduces the exact event cycle observed on the live board on 2026-10-07
(08:31-09:04 UTC):

    block_loop_detected -> triage -> specified -> promoted -> ready
    -> spawned -> worker blocks again -> block_loop_detected -> ...

and asserts the FIXED behaviour: once the unblock-loop breaker trips
(``recurrences >= BLOCK_RECURRENCE_LIMIT``), the card is QUARANTINED
(``hub_escalation=1``) and no further ``specified`` / ``promoted``
events are emitted, so the triage sweeper can never re-promote it.

Drives the real production code path:

  1. ``kanban_db.block_task`` (the worker's ``kanban_block`` call)
  2. ``kanban_decompose.list_triage_ids`` (the decomposer's eligible set)
  3. ``kanban_decompose.decompose_task`` (the decomposer itself)
  4. ``kanban_specify.specify_task`` (the specifier itself)
  5. ``kanban_db.recompute_ready`` (the promotion path)
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as kd
from hermes_cli import kanban_specify as ks


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _claimed_task(conn, title="Apply migration 013 to live DB"):
    """Create a task and drive it to ``running`` so ``block_task`` will act."""
    tid = kb.create_task(conn, title=title, assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    claimed = kb.claim_task(conn, tid, claimer="worker")
    assert claimed is not None
    return tid


def _kinds(conn, tid):
    return [e.kind for e in kb.list_events(conn, tid)]


def test_replay_block_loop_quarantines_instead_of_respecifying(kanban_home: Path) -> None:
    """The 2026-10-07 incident: repeated blocks must NOT re-specify + re-promote.

    Before the fix each iteration emitted ``block_loop_detected`` ->
    ``specified`` -> ``promoted``, and the triage sweeper re-promoted the
    card every ~60s (14 cycles in 33 minutes on ``t_53b4c2f6``).

    After the fix the breaker sets ``hub_escalation=1`` and the card is
    refused by both the decomposer and the specifier, so the cycle
    terminates on the first trip.
    """
    with kbc.connect_closing() as conn:
        tid = _claimed_task(conn)

        # --- iteration 1: recurrences 0 -> 1, still a plain block ---
        assert kb.block_task(
            conn, tid, reason="hard precondition unchanged", kind="needs_input",
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "blocked"
        assert task.hub_escalation is False

        # --- iteration 2: recurrences 1 -> 2, the breaker trips ---
        # A blocked card is re-driven to running the way the dispatcher does:
        # unblock (which resets the claim) -> ready -> claim -> block again.
        assert kb.unblock_task(conn, tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.block_task(
            conn, tid, reason="hard precondition unchanged", kind="needs_input",
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "triage"

        # The card is quarantined atomically with the block_loop_detected event.
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.hub_escalation is True, (
            "block_loop_detected must quarantine the card (hub_escalation=1) "
            "so the triage sweeper cannot re-promote it"
        )
        assert task.status == "triage"

        # The event payload announces the quarantine.
        events = kb.list_events(conn, tid)
        loop_events = [e for e in events if e.kind == "block_loop_detected"]
        assert len(loop_events) == 1
        payload = loop_events[-1].payload or {}
        assert payload.get("quarantined") is True
        assert payload.get("hub_escalation_set") is True
        assert payload.get("recurrences") == kb.BLOCK_RECURRENCE_LIMIT

        # No specified / promoted was ever emitted for this card.
        kinds = _kinds(conn, tid)
        assert kinds.count("specified") == 0, f"a quarantined card must not be re-specified: {kinds}"
        assert kinds.count("promoted") == 0, f"a quarantined card must not be re-promoted: {kinds}"

        # --- the triage sweeper must not see the card ---
        assert tid not in kd.list_triage_ids(), "list_triage_ids must exclude quarantined cards"
        assert tid not in ks.list_triage_ids(), "list_triage_ids must exclude quarantined cards"

        # --- the decomposer must refuse it (and not burn an aux call) ---
        outcome = kd.decompose_task(tid)
        assert outcome.ok is False
        assert "quarantined" in outcome.reason.lower()

        # --- the specifier must refuse it ---
        spec = ks.specify_task(tid)
        assert spec.ok is False
        assert "quarantined" in spec.reason.lower()

        # --- recompute_ready must not promote it ---
        kb.recompute_ready(conn)
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "triage", (
            f"a quarantined card must stay in triage, not be promoted: {task.status}"
        )

        # --- and no new specified/promoted events were ever written ---
        kinds = _kinds(conn, tid)
        assert kinds.count("specified") == 0
        assert kinds.count("promoted") == 0
        assert kinds.count("block_loop_detected") == 1, (
            f"the breaker must trip once, not re-trip: {kinds}"
        )


def test_replay_quarantine_is_cleared_only_by_operator(kanban_home: Path) -> None:
    """The quarantine is sticky: an explicit operator release is required."""
    with kbc.connect_closing() as conn:
        tid = _claimed_task(conn)
        kb.block_task(conn, tid, reason="hard precondition unchanged", kind="needs_input")
        kb.unblock_task(conn, tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        kb.block_task(conn, tid, reason="hard precondition unchanged", kind="needs_input")

        task = kb.get_task(conn, tid)
        assert task is not None and task.hub_escalation is True
        assert tid not in kd.list_triage_ids()

        # Operator release (the documented escape hatch).
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET hub_escalation = 0 WHERE id = ?", (tid,))

        # Now the triage sweeper sees it again.
        assert tid in kd.list_triage_ids()
        assert tid in ks.list_triage_ids()


def test_replay_a_fresh_triage_card_is_not_quarantined(kanban_home: Path) -> None:
    """Negative control: the gate must not quarantine ordinary triage cards."""
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="ordinary triage card", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
        assert tid in kd.list_triage_ids()
        assert tid in ks.list_triage_ids()
