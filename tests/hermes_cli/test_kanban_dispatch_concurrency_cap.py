"""A board at its concurrency cap must not read as a stuck dispatcher.

Regression for kanban ``t_076e0b7e``: the homelab board's ready queue was
non-empty for 20+ minutes with zero spawns, and the gateway's health
telemetry blamed profile health (venv, PATH, credentials). Nothing was
broken — ``kanban.max_spawn`` is a PER-BOARD concurrency cap, and homelab
already had 3 workers running, so every tick correctly declined to spawn.

The signature of a capped tick is distinctive: ``_tick_spawn_budget``
returns before the ready lane is enumerated, so no ready row is examined
and no per-row event (``skipped_nonspawnable`` etc.) is written. A tick
that examined rows and skipped them leaves those events behind.

These tests pin three things:

1. A capped tick records WHICH cap fired (``concurrency_capped``).
2. ``describe_suppression`` names that cap, so the held-back reason in the
   warning is not empty and not misleading.
3. ``cap_only_suppression`` distinguishes "correctly capped" (not stuck)
   from every actionable hold-back reason (still stuck, must keep alarming).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _running_task(conn, tid: str) -> None:
    """A ``running`` row that survives the reclaim phase.

    ``reconcile_orphaned_running`` requeues any ``running`` row whose
    ``claim_lock``/``claim_expires`` is NULL, so a synthetic row without
    claim bookkeeping is requeued before the budget is ever computed. Real
    workers carry a claim lock and a live PID; mirror that so the row
    behaves like a worker that is genuinely still running.
    """
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, priority, created_at, "
        "claim_lock, claim_expires, worker_pid, worker_started_at) "
        "VALUES (?, 't', 'running', 'friday', 0, 0, ?, ?, ?, ?)",
        (tid, "host:1", int(time.time()) + 3600, os.getpid(), int(time.time())),
    )
    conn.commit()


def test_capped_tick_records_which_cap_fired(kanban_home):
    """At the per-board cap the tick declines to spawn AND says why."""
    conn = kbc.connect(board="default")
    for i in range(3):
        _running_task(conn, f"t_run{i}")

    result = kbd.DispatchResult()
    may_spawn, budget = kbd._tick_spawn_budget(
        conn, result, max_spawn=3, max_in_progress=None, board="default",
    )

    assert may_spawn is False
    assert budget is None
    assert result.concurrency_capped == "max_spawn"


def test_host_cap_records_max_in_progress(kanban_home):
    """The host-wide cap is a distinct reason and is recorded as such."""
    conn = kbc.connect(board="default")
    _running_task(conn, "t_run0")

    result = kbd.DispatchResult()
    may_spawn, _budget = kbd._tick_spawn_budget(
        conn, result, max_spawn=None, max_in_progress=1, board="default",
    )

    assert may_spawn is False
    assert result.concurrency_capped == "max_in_progress"


def test_uncapped_tick_records_no_cap(kanban_home):
    """A tick with headroom must not claim it was capped."""
    conn = kbc.connect(board="default")

    result = kbd.DispatchResult()
    may_spawn, budget = kbd._tick_spawn_budget(
        conn, result, max_spawn=3, max_in_progress=None, board="default",
    )

    assert may_spawn is True
    assert budget == 3
    assert result.concurrency_capped is None


def test_describe_suppression_names_the_cap(kanban_home):
    """The held-back reason must name the cap, not be empty.

    An empty reason produced the bare "0 workers spawned" warning whose
    only advice was to check profile health.
    """
    result = kbd.DispatchResult()
    result.concurrency_capped = "max_spawn"

    described = kbd.describe_suppression([result])

    assert "max_spawn" in described
    assert described.strip() != ""


def test_cap_only_suppression_true_for_purely_capped_ticks(kanban_home):
    """A capped board is correctly idle, not stuck."""
    capped = kbd.DispatchResult()
    capped.concurrency_capped = "max_spawn"

    assert kbd.cap_only_suppression([capped]) is True
    # Several boards, all capped -> still not a stuck dispatcher.
    assert kbd.cap_only_suppression([capped, capped]) is True
    # A None result (board failed / quarantined) does not change the verdict.
    assert kbd.cap_only_suppression([capped, None]) is True


def test_cap_only_suppression_false_for_actionable_reasons(kanban_home):
    """Actionable hold-backs must keep alarming."""
    for reason in ("blocker_auth", "quota_parked", "recent_success", "active_pr"):
        res = kbd.DispatchResult()
        res.respawn_guarded = [("t1", reason)]
        assert kbd.cap_only_suppression([res]) is False, reason

    res = kbd.DispatchResult()
    res.rate_limited = ["t1"]
    assert kbd.cap_only_suppression([res]) is False

    res = kbd.DispatchResult()
    res.quota_parked = ["t1"]
    assert kbd.cap_only_suppression([res]) is False

    res = kbd.DispatchResult()
    res.skipped_locked = True
    assert kbd.cap_only_suppression([res]) is False

    res = kbd.DispatchResult()
    res.memory_pressure = "critical"
    assert kbd.cap_only_suppression([res]) is False


def test_cap_only_suppression_false_when_cap_mixes_with_a_real_problem(kanban_home):
    """A cap AND an actionable reason together still need the alarm."""
    capped = kbd.DispatchResult()
    capped.concurrency_capped = "max_spawn"
    guarded = kbd.DispatchResult()
    guarded.respawn_guarded = [("t1", "blocker_auth")]

    assert kbd.cap_only_suppression([capped, guarded]) is False


def test_cap_only_suppression_false_when_nothing_was_held_back(kanban_home):
    """No cap and no hold-back is not a capped tick."""
    assert kbd.cap_only_suppression([kbd.DispatchResult()]) is False
    assert kbd.cap_only_suppression([]) is False


def test_capped_board_writes_no_per_row_skip_events(kanban_home):
    """The fingerprint of a capped tick: the ready lane is never enumerated.

    A capped tick returns before ``_lane_rows`` runs, so a ready card
    assigned to a non-profile gets NO ``skipped_nonspawnable`` event. This
    is what distinguished the stall from a profile-health failure in the
    live investigation, so it is pinned here.
    """
    conn = kbc.connect(board="default")
    for i in range(3):
        _running_task(conn, f"t_run{i}")
    kb.create_task(
        conn, title="human lane card", assignee="bryan", priority=95,
    )

    result = kbd.dispatch_once(
        conn, board="default", dry_run=True, max_spawn=3,
    )

    assert result.spawned == []
    assert result.concurrency_capped == "max_spawn"
    # The ready lane was never reached, so no per-row skip was recorded.
    assert result.skipped_nonspawnable == []

    rows = conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE kind = 'skipped_nonspawnable'"
    ).fetchone()
    assert rows[0] == 0


def test_uncapped_board_does_record_per_row_skip_events(kanban_home):
    """Control: with headroom the ready lane IS enumerated and skips land."""
    conn = kbc.connect(board="default")
    kb.create_task(
        conn, title="human lane card", assignee="bryan", priority=95,
    )

    result = kbd.dispatch_once(
        conn, board="default", dry_run=True, max_spawn=3,
    )

    assert result.concurrency_capped is None
    assert len(result.skipped_nonspawnable) == 1
