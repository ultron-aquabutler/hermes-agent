"""Regression test: an already-``blocked`` card must NOT re-trip the breaker.

Incident: 2026-11-30 (card ``t_fea7dcbf``). The 2026-11-29 MiniMax quota
wall produced 375 ``gave_up`` events on the homelab board in two hours against
264 notification subscriptions — 264 DMs into Bryan's chat for one provider
outage.

Two fixes landed for that (``a09c38a3a65`` park-instead-of-give-up +
notifier burst cap, ``74ee2c8f6c8`` never extend a live park). Both are
correct. But the card-body hypothesis for THIS task pointed at the breaker
itself, and the mechanism it describes is real and was still live:

``_record_task_failure()`` flips a card to ``blocked`` with

    UPDATE tasks SET status='blocked', consecutive_failures=? ...
    WHERE id = ? AND status IN ('running', 'ready', 'review')

and then, unconditionally, appends a ``gave_up`` event and returns ``True``
("the breaker tripped"). The UPDATE's ``rowcount`` was never checked. On a card
that was ALREADY ``blocked`` the status guard rejects the transition
(rowcount 0) — the card does not change, the counter does not move, nothing
happens — but the ``gave_up`` event is written anyway and the caller is told
the breaker tripped.

That is the "stale ``consecutive_failures`` re-trips the breaker" shape: the
card is terminal, its counter is stale and preserved, and every subsequent
sweep that touches it (a stale-claim reclaim, a crash, a forced trip) appends
another ``gave_up``. Each one is a notification. One terminal card, one DM per
sweep — the flood's tail.

The fix: when the status guard rejects the transition, the honest report is
"nothing to trip". No event, no ``True``.

Also covered here: the quota-park scope. A quota-walled card is parked and
stays ``ready`` — it never trips to ``blocked`` — so the park scope
(``ready``/``running``) is correct by design and is NOT widened. The guard
test asserts that invariant so a future "just add blocked to the park scope"
change cannot silently resurrect the give-up path.
"""

from __future__ import annotations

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


def _block(conn, tid: str, consecutive_failures: int = 86) -> None:
    """Put a card in the state the incident described: already blocked, with a
    stale counter carried over from earlier attempts."""
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status='blocked', consecutive_failures=? WHERE id=?",
            (consecutive_failures, tid),
        )


def test_blocked_card_does_not_emit_gave_up(kanban_home):
    """The core regression: no phantom ``gave_up`` on an already-blocked card.

    Before the fix this emitted a ``gave_up`` event with ``failures: 87``
    against ``effective_limit: 2`` and returned ``True``, even though the card
    was already ``blocked`` and nothing about it had changed.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="blocked card", assignee="worker")
        _block(conn, tid)

        tripped = kbd._record_task_failure(
            conn, tid,
            error="worker crashed",
            outcome="crashed",
            release_claim=False,
            end_run=False,
        )

        assert tripped is False, (
            "_record_task_failure must report 'nothing to trip' when the card "
            "was not actually transitioned to blocked"
        )
        assert _events(conn, tid, "gave_up") == [], (
            "no gave_up event may be emitted for a card that was already blocked"
        )


def test_blocked_card_state_is_untouched(kanban_home):
    """The failed transition must not mutate the card either.

    The counter is deliberately preserved on a blocked card (see
    ``recompute_ready``): it accumulates across cycles so the breaker cannot
    be defeated by an auto-recovery loop. A phantom trip must not advance it.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="blocked card", assignee="worker")
        _block(conn, tid, consecutive_failures=86)

        kbd._record_task_failure(
            conn, tid,
            error="worker crashed",
            outcome="crashed",
            release_claim=False,
            end_run=False,
        )

        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert row["status"] == "blocked"
        assert row["consecutive_failures"] == 86, (
            "a phantom trip must not advance the stale counter"
        )


def test_repeated_sweeps_do_not_re_trip(kanban_home):
    """The flood shape: one terminal card, many sweeps, one gave_up each.

    Reproduces the incident's 112-second re-trip — a card that is already
    ``blocked`` is touched again and again by the dispatcher's reclaim/crash
    accounting. Before the fix every touch appended another ``gave_up`` and
    every ``gave_up`` is a notification.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="blocked card", assignee="worker")
        _block(conn, tid)

        for _ in range(20):
            kbd._record_task_failure(
                conn, tid,
                error="worker crashed",
                outcome="crashed",
                release_claim=False,
                end_run=False,
            )

        assert _events(conn, tid, "gave_up") == [], (
            "repeated sweeps over an already-blocked card must not re-trip "
            "the breaker"
        )


def test_dispatchable_card_still_trips_normally(kanban_home):
    """The fix must not break the ordinary breaker.

    A card that IS dispatchable must still trip to ``blocked``, emit exactly
    one ``gave_up``, and be reported as tripped.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="running card", assignee="worker")
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='running', consecutive_failures=2 WHERE id=?",
                (tid,),
            )

        tripped = kbd._record_task_failure(
            conn, tid,
            error="worker crashed",
            outcome="crashed",
            release_claim=False,
            end_run=False,
        )

        assert tripped is True
        gave_ups = _events(conn, tid, "gave_up")
        assert len(gave_ups) == 1

        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert row["status"] == "blocked"
        assert row["consecutive_failures"] == 3


def test_review_card_still_trips_normally(kanban_home):
    """``review`` is also in the status guard — it must keep tripping."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review card", assignee="worker")
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='review', consecutive_failures=1 WHERE id=?",
                (tid,),
            )

        tripped = kbd._record_task_failure(
            conn, tid,
            error="worker crashed",
            outcome="crashed",
            release_claim=False,
            end_run=False,
        )

        assert tripped is True
        assert len(_events(conn, tid, "gave_up")) == 1


def test_quota_park_scope_excludes_blocked_cards(kanban_home):
    """The park scope stays ``ready``/``running`` — and must keep the
    invariant that a quota-walled card never ends up ``blocked``.

    The card-body hypothesis was that the park scope should be widened to
    include ``blocked``. It should NOT: the park deliberately leaves the card
    dispatchable and the respawn guard holds it. A quota wall is not the
    card's failure and it is not terminal — the provider resets. Widening the
    scope to ``blocked`` would mask a card that tripped for a REAL reason
    behind a quota cooldown.
    """
    with kbc.connect() as conn:
        ready_tid = kb.create_task(conn, title="ready card", assignee="worker")
        blocked_tid = kb.create_task(conn, title="blocked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, ready_tid, "429 quota exceeded")
            _add_rate_limited_run(conn, blocked_tid, "429 quota exceeded")
        _block(conn, blocked_tid)

        candidates = kbd._rate_limit_candidates(conn)
        assert ready_tid in candidates
        assert blocked_tid not in candidates, (
            "a blocked card must not be re-parked; the park scope is "
            "ready/running by design"
        )

        # And a quota-walled card stays dispatchable — it never trips.
        kbd._account_rate_limits(conn, candidates)
        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (ready_tid,)
        ).fetchone()
        assert row["status"] == "ready"
        assert row["consecutive_failures"] == 0
        assert _events(conn, ready_tid, "gave_up") == []


def test_parked_card_never_emits_gave_up(kanban_home):
    """A card behind a live quota park must not emit ``gave_up``.

    This is the card body's close criterion in its strongest form: a card
    parked with a live ``quota_parked_until`` produces no ``gave_up`` before
    that timestamp, and does not re-trip the breaker on a stale counter.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        assert _events(conn, tid, "quota_parked"), "the card should have been parked"

        # Simulate the dispatcher's repeated sweeps over the parked card.
        for _ in range(20):
            kbd._account_rate_limits(conn, kbd._rate_limit_candidates(conn))
            kbd._record_task_failure(
                conn, tid,
                error="429 quota exceeded",
                outcome="rate_limited",
                release_claim=False,
                end_run=False,
                infrastructure=True,
            )

        assert _events(conn, tid, "gave_up") == []
        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert row["status"] == "ready"
        assert row["consecutive_failures"] == 0
