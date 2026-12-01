"""Regression test: an ELAPSED quota park must be RELEASED, not re-parked.

Incident: 2026-11-30 / 2026-12-01 (cards ``t_205bb43b``, ``t_5faeee7f``,
``t_003f7bca``, ``t_b6e92eb7``). The quota-park fix landed as ``a09c38a3a6``
and the "never extend a live park" fix as ``74ee2c8f6c8``. Both behaved
correctly in isolation, and the flood stopped — but a THIRD defect kept the
parked cards frozen:

``_dispatch_once_locked`` runs the reclaim phase (``_run_reclaim_phase`` ->
``_account_rate_limits``) BEFORE the spawn phase (where ``check_respawn_guard``
runs). The reclaim phase re-parked any card whose park deadline had just
elapsed, stamping a FRESH ``now + park_seconds`` deadline. The spawn phase
then saw that brand-new live deadline and returned ``"quota_parked"`` — so the
card never got an attempt. The streak never broke, the next tick re-parked it
again, and the card was frozen forever:

    t_b6e92eb7  streak=5  park 17:25:32 -> 18:25:32
                streak=5  park 18:25:50 -> 19:25:50
                streak=5  park 19:25:51 -> 20:25:51   ... unchanged, no attempt

The provider wall had in fact lifted hours earlier. The card could never
reach the provider to find out.

The fix: a card that still carries a park stamp must not be re-parked by the
reclaim phase — expired or not. The stamp is consumed by
``check_respawn_guard`` when the deadline elapses (that is where the card
resumes on its own), and only a NEW rate-limited run (which carries no stamp)
may park the card again.

This is the same defect family as ``t_3d00480e`` (park forever on stale quota
text): a quota failure should PARK, but it must be able to COME BACK.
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


def _age_park_out(conn, tid: str) -> None:
    """Make the card's park deadline elapse, exactly as time passing would."""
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


def test_elapsed_park_is_not_reparked_by_the_reclaim_phase(kanban_home):
    """The reclaim phase must not re-park a card whose stamp has expired.

    This is the freeze. Before the fix, the reclaim phase stamped a FRESH
    deadline on the expired card, so the spawn phase's guard held it forever.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="frozen card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        # First tick: the card is parked with a live deadline.
        assert kbd._account_rate_limits(conn, [tid]) == [tid]
        parked_deadline = _park_deadline(conn, tid)
        assert parked_deadline is not None
        assert parked_deadline > int(time.time())

        # The deadline elapses.
        _age_park_out(conn, tid)
        expired_deadline = _park_deadline(conn, tid)
        assert expired_deadline is not None
        assert expired_deadline <= int(time.time())

        # The reclaim phase must NOT re-park it: the stamp is the guard's to
        # consume, and re-parking is what froze the card.
        assert kbd._account_rate_limits(conn, [tid]) == []
        assert kbd._account_rate_limits(conn, kbd._rate_limit_candidates(conn)) == []

        # No second park event, and the deadline was NOT pushed forward into
        # the future — that push-forward is the freeze.
        assert len(_events(conn, tid, "quota_parked")) == 1
        after = _park_deadline(conn, tid)
        assert after == expired_deadline
        assert after is not None and after <= int(time.time()), (
            "the expired deadline must not be extended — that is the freeze"
        )


def test_expired_park_is_released_by_the_guard(kanban_home):
    """The guard consumes the elapsed stamp and the card resumes on its own."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="frozen card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        assert kbd.check_respawn_guard(conn, tid) == "quota_parked"

        _age_park_out(conn, tid)

        # The guard releases the card: it is dispatchable again.
        assert kbd.check_respawn_guard(conn, tid) != "quota_parked"
        # ...and the stamp is gone, so the next tick cannot re-park it.
        assert _park_deadline(conn, tid) is None


def test_a_new_rate_limited_run_parks_the_card_again(kanban_home):
    """A NEW quota failure (no stamp) parks the card with a fresh deadline.

    This is the half of the contract that keeps the park BOUNDED: the card
    comes back, tries, and if the wall is still up it is parked again.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="frozen card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        _age_park_out(conn, tid)
        # The guard consumes the elapsed stamp.
        assert kbd.check_respawn_guard(conn, tid) != "quota_parked"

        # A NEW rate-limited run arrives: the wall is still up.
        _add_rate_limited_run(conn, tid, "429 quota exceeded")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        assert kbd._account_rate_limits(conn, [tid]) == [tid]
        assert len(_events(conn, tid, "quota_parked")) == 2
        assert _park_deadline(conn, tid) > int(time.time())


def test_park_never_escalates_to_a_give_up(kanban_home):
    """However many ticks run, the card is never given up."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="frozen card", assignee="worker")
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
