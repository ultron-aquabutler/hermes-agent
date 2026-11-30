"""Regression test: an already-parked card must NOT be re-parked.

Incident: 2026-11-30 (card ``t_96965e67``). The quota-park fix landed as
``a09c38a3a6`` and the gateway was reloaded to load it. The park behaved
correctly on the first tick — the card was parked with a bounded, provider-aware
deadline and the respawn guard held it.

But the NEXT tick re-parked the same card:

    ``_rate_limit_candidates()`` selects every ``ready``/``running`` card that
    has ANY ``rate_limited`` run. It does not exclude a card that is already
    parked behind a LIVE deadline.

    ``_park_rate_limited()`` then stamps ``until = now + park_seconds``
    unconditionally, so the deadline slid forward one full park every tick.

Observed on ``t_96965e67``: 44 ``quota_parked`` events in ~17 minutes, one per
dispatcher tick, all referencing the SAME stale ``rate_limited`` run 62513, with
``parked_until`` always ~3600s in the future. The card could never reach the
provider to discover the wall had lifted — and the provider wall had in fact
already cleared (zero HTTP 429s in the gateway log). The card burned its whole
budget and was finally routed to triage by the block-loop detector.

The fix: ``_account_rate_limits()`` must skip a card whose existing park
deadline is still in the future. The guard holds the card until that deadline
elapses; the park function must not extend that hold.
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
    kb.init_db()
    return home


def _add_rate_limited_run(conn, tid: str, error: str) -> int:
    now = int(time.time())
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, "
            "started_at, ended_at, error) VALUES (?, 'worker', 'rate_limited', "
            "'rate_limited', ?, ?, ?)",
            (tid, now, now + 1, error),
        )
        return int(cur.lastrowid)


def _events(conn, tid: str, kind: str):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
        (tid,),
    ).fetchall()
    return [r for r in rows if r["kind"] == kind]


def _park_deadline(conn, tid: str) -> int | None:
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
        "ORDER BY id DESC LIMIT 1",
        (tid,),
    ).fetchone()
    if row is None:
        return None
    meta = json.loads(row["metadata"] or "{}")
    raw = meta.get("quota_parked_until")
    return int(raw) if raw is not None else None


def test_already_parked_card_is_not_reparked(kanban_home):
    """A live park must not be extended, and must not emit a second event."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        # First tick: the card is parked.
        assert kbd._account_rate_limits(conn, [tid]) == [tid]
        first_deadline = _park_deadline(conn, tid)
        assert first_deadline is not None
        assert first_deadline > int(time.time())
        assert len(_events(conn, tid, "quota_parked")) == 1

        # The card is dispatchable and the guard holds it.
        assert kbd.check_respawn_guard(conn, tid) == "quota_parked"

        # Every subsequent tick must NOT re-park it.
        for _ in range(10):
            assert kbd._account_rate_limits(conn, [tid]) == []
            assert kbd._account_rate_limits(conn, kbd._rate_limit_candidates(conn)) == []

        # No second event, and the deadline has NOT moved forward.
        assert len(_events(conn, tid, "quota_parked")) == 1
        assert _park_deadline(conn, tid) == first_deadline
        assert first_deadline > int(time.time()), "the hold must not be extended"


def test_elapsed_park_is_replaced_with_a_fresh_deadline(kanban_home):
    """Once the deadline elapses, the card may be parked again."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        first_deadline = _park_deadline(conn, tid)
        assert first_deadline is not None

        # Age the park out, exactly as the guard does when it consumes it.
        row = conn.execute(
            "SELECT id, metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
            "ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        meta = json.loads(row["metadata"] or "{}")
        meta["quota_parked_until"] = int(time.time()) - 1
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_runs SET metadata = ? WHERE id = ?",
                (json.dumps(meta), int(row["id"])),
            )

        # The guard consumes the elapsed deadline.
        assert kbd.check_respawn_guard(conn, tid) != "quota_parked"

        # And the card can be parked again with a fresh deadline.
        assert kbd._account_rate_limits(conn, [tid]) == [tid]
        assert len(_events(conn, tid, "quota_parked")) == 2
        assert _park_deadline(conn, tid) > int(time.time())


def test_repark_does_not_emit_a_gave_up(kanban_home):
    """The re-park loop must never escalate to a terminal give-up."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        for _ in range(20):
            kbd._account_rate_limits(conn, kbd._rate_limit_candidates(conn))

        assert _events(conn, tid, "gave_up") == []
        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert row["status"] != "blocked"
        assert row["consecutive_failures"] == 0
