"""Regression test: a guarded card must not write a ``respawn_guarded`` row per tick.

Incident: 2026-12-01 (card ``t_3d00480e``, P1 "respawn guard parks cards FOREVER
on stale quota text"). The guard itself had been fixed — the quota/auth split
landed, the elapsed-park freeze was fixed, and the blocker stopped parking
cards whose breaker had not tripped. But the EVENT STORM kept running:

``_dispatch_once_locked`` writes a ``respawn_guarded`` row for every guarded
card on every tick, unconditionally. A card that is legitimately parked behind
a provider quota wall (``quota_parked`` — the provider's own stated reset time
can be an hour out) therefore accumulated one row per dispatcher tick for the
whole park:

    aquabutler t_1b97110e   1,045 rows   (park deadline 1h out)
    aquabutler t_2993e72b   1,045 rows
    aquabutler t_b1fe795a   1,045 rows

Three cards, ~3,000 rows, for a state that never changed. That is what grew
the homelab board DB to 131MB with 223k guard events.

The fix mirrors the pattern already used for ``skipped_nonspawnable`` in the
same function (which explicitly avoids "one row per tick forever"): write the
row ONCE per (reason, bound). The bound is the deadline that limits the
current reason — the provider's stated reset time for ``quota_parked``, and
the anchored cooldown end for ``quota_cooldown``. When the bound changes the
card's situation has genuinely changed, so the row is re-emitted; when nothing
changed, the tick writes nothing.

``hermes kanban tail`` still shows WHY the card looks stuck: the row is there,
it names the reason, and it carries the deadline it is waiting for.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # The dispatcher refuses a card whose assignee is not a real profile BEFORE
    # it consults the respawn guard, so the guard would never be reached.
    # Pretend every assignee exists so the test exercises the guard path.
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: True))
    monkeypatch.setenv("HERMES_DEPLOY_GUARD", "off")
    kb.init_db()
    return home


def _events(conn, tid: str, kind: str):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
        (tid,),
    ).fetchall()
    return [r for r in rows if r["kind"] == kind]


def _add_rate_limited_run(conn, tid: str, error: str = "429 quota exceeded") -> int:
    now = int(time.time())
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, "
            "started_at, ended_at, error) VALUES (?, 'worker', 'rate_limited', "
            "'rate_limited', ?, ?, ?)",
            (tid, now, now + 1, error),
        )
        return int(cur.lastrowid)


def _park(conn, tid: str, until: int) -> None:
    """Stamp a park deadline onto the card's most recent rate-limited run."""
    row = conn.execute(
        "SELECT id, metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
        "ORDER BY id DESC LIMIT 1",
        (tid,),
    ).fetchone()
    meta = json.loads(row["metadata"] or "{}")
    meta["quota_parked_until"] = until
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET metadata = ? WHERE id = ?",
            (json.dumps(meta), int(row["id"])),
        )


def test_repeated_ticks_write_one_guard_event(kanban_home):
    """Ten dispatcher ticks on a parked card produce ONE ``respawn_guarded`` row.

    Before the fix this wrote ten rows — one per tick — for a card whose state
    (park deadline) never changed.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        _add_rate_limited_run(conn, tid)
        _park(conn, tid, int(time.time()) + 3600)

        assert kbd.check_respawn_guard(conn, tid) == "quota_parked"

        for _ in range(10):
            kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)

        rows = _events(conn, tid, "respawn_guarded")
        assert len(rows) == 1, (
            f"expected one guard row for an unchanged parked card, got {len(rows)}"
        )
        payload = json.loads(rows[0]["payload"])
        assert payload["reason"] == "quota_parked"
        assert payload["until"] is not None, "the row must carry the deadline it waits for"


def test_a_changed_park_deadline_re_emits_the_row(kanban_home):
    """A NEW park deadline means the card's situation changed — re-emit the row.

    The dedupe must not swallow a genuine state change: the provider pushing
    its reset time out is new information, and the board should show it.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        _add_rate_limited_run(conn, tid)

        first = int(time.time()) + 3600
        _park(conn, tid, first)
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        assert len(_events(conn, tid, "respawn_guarded")) == 1

        # Still the same deadline: no new row.
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        assert len(_events(conn, tid, "respawn_guarded")) == 1

        # The provider pushed its reset time out — a real change.
        second = first + 1800
        _park(conn, tid, second)
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        rows = _events(conn, tid, "respawn_guarded")
        assert len(rows) == 2, "a changed deadline must re-emit the row"
        payload = json.loads(rows[-1]["payload"])
        assert payload["until"] == second


def test_an_intervening_event_re_emits_the_row(kanban_home):
    """Something else happened on the card since — re-emit, so ``tail`` is current.

    Mirrors ``skipped_nonspawnable``: the row is a per-card diagnostic, so it
    is refreshed when the card's history moves on.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        _add_rate_limited_run(conn, tid)
        _park(conn, tid, int(time.time()) + 3600)

        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        assert len(_events(conn, tid, "respawn_guarded")) == 1

        # No repeat on the next tick — same state.
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        assert len(_events(conn, tid, "respawn_guarded")) == 1

        # A comment lands on the card: its history moved on, so the diagnostic
        # is refreshed.
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "commented", {"text": "still waiting on quota"})

        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        assert len(_events(conn, tid, "respawn_guarded")) == 2


def test_the_reason_is_recorded_for_tail(kanban_home):
    """The single row still names the reason — ``tail`` must show why it is stuck."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        _add_rate_limited_run(conn, tid)
        _park(conn, tid, int(time.time()) + 3600)

        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board=None)
        rows = _events(conn, tid, "respawn_guarded")
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["reason"] == "quota_parked"
        assert payload["until"] > int(time.time())


def test_guard_bound_deadline_is_none_for_unbounded_reasons(kanban_home):
    """Reasons bounded by policy constants carry no per-card deadline."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="card", assignee="worker")
        assert kbd._guard_bound_deadline(conn, tid, "blocker_auth") is None
        assert kbd._guard_bound_deadline(conn, tid, "rate_limit_cooldown") is None
        assert kbd._guard_bound_deadline(conn, tid, "recent_success") is None
        assert kbd._guard_bound_deadline(conn, tid, "active_pr") is None
