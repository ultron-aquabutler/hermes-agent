"""Quota-wall PARK (not give-up) and batched failure notifications.

Incident: 2026-11-29 17:00-20:10Z (card ``t_aa941a8e``). A single MiniMax
provider quota wall (HTTP 429, "Token Plan usage limit reached (2056)") killed
every worker spawn on the homelab board. The dispatcher counted the
rate-limited requeues against a hardcoded limit and GAVE UP the cards:

    hermes_cli/kanban_db_dispatch.py:1303
    _RATE_LIMIT_RETRY_LIMIT = 5

375 cards gave up in two hours. Every ``gave_up`` event on a card carrying a
``kanban_notify_subs`` row fires a per-card notification, and homelab alone
carries 264 subscriptions all pointed at Bryan's DM — 264 DMs for one
provider outage.

Two defects, both pinned down here:

1. A quota failure is NOT a card failure. It is not the card's fault and it
   is not permanent — the provider resets. Such a card must be PARKED with a
   bounded, provider-aware cooldown, never given up.
2. Failure notifications must be BATCHED per destination: one message per
   board per interval listing the cards, not one message per card.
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
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _add_rate_limited_run(conn, tid: str, error: str, *, ended_at: int | None = None) -> int:
    """Record one closed ``rate_limited`` run for the card."""
    now = int(time.time()) if ended_at is None else ended_at
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, "
            "started_at, ended_at, error) VALUES (?, 'worker', 'rate_limited', "
            "'rate_limited', ?, ?, ?)",
            (tid, now, now + 1, error),
        )
        return int(cur.lastrowid)


def _events(conn, tid: str, kind: str | None = None):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id",
        (tid,),
    ).fetchall()
    if kind is not None:
        rows = [r for r in rows if r["kind"] == kind]
    return rows


def _status(conn, tid: str) -> str:
    return conn.execute(
        "SELECT status FROM tasks WHERE id = ?", (tid,)
    ).fetchone()["status"]


# ---------------------------------------------------------------------------
# 1. The retry limit is configurable
# ---------------------------------------------------------------------------


def test_rate_limit_retry_limit_is_configurable(kanban_home, monkeypatch):
    """``kanban.rate_limit_retry_limit`` overrides the module constant."""
    import hermes_cli.config_effective as cfg_effective

    assert kbd.DEFAULT_RATE_LIMIT_RETRY_LIMIT == 5

    def _cfg(monkeypatch, value):
        monkeypatch.setattr(
            cfg_effective, "load_user_config_effective",
            lambda *a, **k: {"kanban": {"rate_limit_retry_limit": value}},
        )

    _cfg(monkeypatch, 9)
    assert kbd._resolve_rate_limit_retry_limit() == 9

    # 0 disables the park (cards retry on every cooldown expiry).
    _cfg(monkeypatch, 0)
    assert kbd._resolve_rate_limit_retry_limit() == 0

    # A junk value falls back rather than parking on a guess.
    _cfg(monkeypatch, "not-an-int")
    assert kbd._resolve_rate_limit_retry_limit() == 5

    # No kanban config at all -> the default.
    monkeypatch.setattr(
        cfg_effective, "load_user_config_effective", lambda *a, **k: {}
    )
    assert kbd._resolve_rate_limit_retry_limit() == 5


# ---------------------------------------------------------------------------
# 2. Provider-aware cooldown derivation
# ---------------------------------------------------------------------------


def test_quota_reset_parsed_from_provider_text():
    """The provider names its own reset time; the park uses it."""
    now = time.time()

    # A clock time later today.
    later = time.strftime("%H:%M", time.localtime(now + 3600))
    secs = kbd._parse_quota_reset_seconds(f"Limit resets at {later}", now=now)
    assert secs is not None and 0 < secs <= 3600 + 120

    # A clock time that has ALREADY passed today rolls to tomorrow — the
    # provider names the boundary the quota lifts at, and it has not lifted.
    past = time.strftime("%H:%M", time.localtime(now - 3600))
    secs = kbd._parse_quota_reset_seconds(f"Limit resets at {past}", now=now)
    assert secs is not None and secs > 23 * 3600

    # Relative times.
    assert 42 * 60 <= kbd._parse_quota_reset_seconds("resets in 42 minutes", now=now) <= 43 * 60
    assert 2 * 3600 <= kbd._parse_quota_reset_seconds("resets in 2 hours", now=now) <= 2 * 3600 + 120

    # No usable reset -> None (the caller falls back).
    assert kbd._parse_quota_reset_seconds("429 quota exceeded", now=now) is None
    assert kbd._parse_quota_reset_seconds("", now=now) is None


def test_park_seconds_are_bounded(kanban_home):
    """The park is BOUNDED — a card parked behind a wall must come back."""
    now = time.time()
    # No stated reset -> the bounded default.
    park = kbd._park_seconds_for_quota("429 quota exceeded", now=now)
    assert 0 < park <= 24 * 3600

    # A stated reset is used, and is still bounded.
    park = kbd._park_seconds_for_quota("Limit resets at 00:00", now=now)
    assert 0 < park <= 24 * 3600


# ---------------------------------------------------------------------------
# 3. A quota wall PARKS the card; it does not give it up
# ---------------------------------------------------------------------------


def test_quota_wall_parks_instead_of_giving_up(kanban_home):
    """The core fix: exhausting the retry budget parks the card, not kills it."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="do the thing", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(
                conn, tid,
                "pid 1445264 exited rate-limited (quota wall) — requeued without counting a failure",
            )

        parked = kbd._account_rate_limits(conn, [tid])
        assert parked == [tid], "the card must be parked"

        # NOT given up: no ``gave_up`` event, card not blocked.
        assert _events(conn, tid, "gave_up") == []
        assert _status(conn, tid) != "blocked"

        # A ``quota_parked`` event records the deadline.
        parked_events = _events(conn, tid, "quota_parked")
        assert len(parked_events) == 1
        payload = json.loads(parked_events[0]["payload"] or "{}")
        assert payload["streak"] == 5
        assert payload["retry_limit"] == 5
        assert payload["park_seconds"] > 0
        assert payload["parked_until"] > 0

        # The card's failure count was NOT charged — a quota wall is not a
        # card failure.
        row = conn.execute(
            "SELECT consecutive_failures FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        assert row["consecutive_failures"] == 0


def test_quota_wall_does_not_block_the_card(kanban_home):
    """A parked card stays dispatchable (``ready``) — it resumes on its own."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")

        kbd._account_rate_limits(conn, [tid])
        assert _status(conn, tid) == "ready"


def test_parked_card_is_held_then_released(kanban_home):
    """The park HOLDS the card until the deadline, then RELEASES it.

    A card parked behind a wall must come back on its own — this is the other
    half of the fix (the opposite defect parks cards forever on stale quota
    text). The park is bounded AND self-releasing.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked card", assignee="worker")
        for _ in range(5):
            _add_rate_limited_run(conn, tid, "429 quota exceeded. Limit resets at 00:00")

        kbd._account_rate_limits(conn, [tid])

        # The guard defers the card while the park is live.
        assert kbd.check_respawn_guard(conn, tid) == "quota_parked"

        # Once the deadline passes, the card is free again.
        row = conn.execute(
            "SELECT id, metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
            "ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        meta = json.loads(row["metadata"] or "{}")
        assert "quota_parked_until" in meta
        meta["quota_parked_until"] = int(time.time()) - 1
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_runs SET metadata = ? WHERE id = ?",
                (json.dumps(meta), int(row["id"])),
            )

        guard = kbd.check_respawn_guard(conn, tid)
        assert guard != "quota_parked", "an elapsed park must release the card"


def test_retry_budget_is_a_streak(kanban_home):
    """A card that recovers resets its budget."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="flaky card", assignee="worker")
        for _ in range(4):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")
        # A successful run breaks the streak.
        now = int(time.time())
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, "
                "started_at, ended_at) VALUES (?, 'worker', 'completed', "
                "'completed', ?, ?)",
                (tid, now, now + 1),
            )
        # Streak is broken -> under budget -> not parked.
        assert kbd._rate_limit_streak(conn, tid) == 0
        assert kbd._account_rate_limits(conn, [tid]) == []


def test_park_disabled_retries_forever(kanban_home, monkeypatch):
    """``rate_limit_retry_limit = 0`` restores the unbounded behaviour."""
    import hermes_cli.config_effective as cfg_effective
    monkeypatch.setattr(
        cfg_effective, "load_user_config_effective",
        lambda *a, **k: {"kanban": {"rate_limit_retry_limit": 0}},
    )
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="never parked", assignee="worker")
        for _ in range(20):
            _add_rate_limited_run(conn, tid, "429 quota exceeded")
        assert kbd._account_rate_limits(conn, [tid]) == []
        assert _events(conn, tid, "quota_parked") == []
        assert _events(conn, tid, "gave_up") == []


# ---------------------------------------------------------------------------
# 4. Failure notifications are batched
# ---------------------------------------------------------------------------


class _Ev:
    """Minimal event stand-in for the notifier's batch helpers."""

    def __init__(self, kind: str, event_id: int, payload: dict | None = None):
        self.kind = kind
        self.id = event_id
        self.payload = payload or {}


class _Task:
    def __init__(self, tid: str, title: str):
        self.id = tid
        self.title = title
        self.assignee = "worker"
        self.result = None
        self.status = "ready"


def _delivery(tid: str, title: str, events: list, *, chat: str = "8943042074", thread: str = "") -> dict:
    return {
        "sub": {
            "task_id": tid,
            "platform": "telegram",
            "chat_id": chat,
            "thread_id": thread,
            "last_ping_event_id": 0,
        },
        "old_cursor": 0,
        "cursor": 10,
        "events": events,
        "task": _Task(tid, title),
        "board": "homelab",
    }


def _build_notices(deliveries, *, max_per_chat: int = 20):
    """Shape deliveries into notices with the real burst controller."""
    from gateway.kanban_notify_burst_ctrl import BurstController

    ctrl = BurstController(max_per_chat=max_per_chat)
    return ctrl.build(deliveries)


def test_failure_notifications_are_batched_per_destination():
    """N cards failing at the same destination -> ONE message."""
    deliveries = [
        _delivery("t_1", "card one", [_Ev("gave_up", 1, {"error": "boom"})]),
        _delivery("t_2", "card two", [_Ev("gave_up", 2, {"error": "boom"})]),
        _delivery("t_3", "card three", [_Ev("gave_up", 3, {"error": "boom"})]),
    ]
    notices = _build_notices(deliveries)

    # Exactly ONE notice covers all three cards.
    assert len(notices) == 1
    notice = notices[0]
    assert notice.count == 3
    assert {m[0]["sub"]["task_id"] for m in notice.members} == {"t_1", "t_2", "t_3"}

    # The notice TEXT is one message naming all three cards.
    text = notice.text
    assert "card one" in text and "card two" in text and "card three" in text

    # Every failure event is accounted for EXACTLY once — no event is
    # dropped (the per-card ping checkpoint stays correct) and none is
    # delivered twice.
    event_ids = [m[1].id for m in notice.members]
    assert sorted(event_ids) == [1, 2, 3]


def test_single_failure_is_not_batched_away():
    """One card failing still produces exactly one message naming it."""
    deliveries = [_delivery("t_1", "solo card", [_Ev("gave_up", 1, {"error": "boom"})])]
    notices = _build_notices(deliveries)
    assert len(notices) == 1
    assert notices[0].count == 1
    assert "solo card" in notices[0].text


def test_failures_to_different_destinations_are_not_merged():
    """Two different chats get their own notice."""
    deliveries = [
        _delivery("t_1", "card one", [_Ev("gave_up", 1)], chat="111"),
        _delivery("t_2", "card two", [_Ev("gave_up", 2)], chat="111"),
        # Two cards for the second chat, so it batches on its own.
        _delivery("t_3", "card three", [_Ev("gave_up", 3)], chat="222"),
        _delivery("t_4", "card four", [_Ev("gave_up", 4)], chat="222"),
    ]
    notices = _build_notices(deliveries)
    assert len(notices) == 2, "each destination gets its own notice"
    counts = sorted(n.count for n in notices)
    assert counts == [2, 2]
    # The notices do not mix cards across destinations.
    for notice in notices:
        chats = {m[0]["sub"]["chat_id"] for m in notice.members}
        assert len(chats) == 1


def test_non_failure_events_are_not_batched():
    """A completion carries per-card content and is never collapsed.

    The burst controller only shapes FAILURE events. Completions, blocks and
    reviews keep the ordinary per-subscription delivery path, so they are
    not in the notice set at all.
    """
    deliveries = [
        _delivery("t_1", "card one", [_Ev("gave_up", 1), _Ev("completed", 2)]),
        _delivery("t_2", "card two", [_Ev("gave_up", 3), _Ev("completed", 4)]),
    ]
    notices = _build_notices(deliveries)

    # Only the failures were shaped into notices.
    for notice in notices:
        for _d, ev in notice.members:
            assert ev.kind in {"gave_up", "crashed", "timed_out"}

    # The completions were NOT consumed by the notice path — they stay
    # available for the ordinary per-card delivery.
    claimed = {m[1].id for n in notices for m in n.members}
    assert 2 not in claimed and 4 not in claimed


def test_provider_quota_incident_collapses_to_one_notice():
    """A quota wall is ONE incident, not N card failures.

    This is the exact shape of the 2026-11-29 incident: hundreds of cards
    dying from one provider wall. They must collapse into a single
    message naming the affected cards.
    """
    deliveries = [
        _delivery(f"t_{i}", f"card {i}", [_Ev("gave_up", i, {"error": "429 quota exceeded"})])
        for i in range(5)
    ]
    notices = _build_notices(deliveries)
    assert len(notices) == 1
    notice = notices[0]
    assert notice.incident is True
    assert notice.kind == "incident"
    assert notice.count == 5
    # The incident message names every affected card.
    for i in range(5):
        assert f"t_{i}" in notice.text


def test_ordinary_card_failure_is_not_treated_as_provider_incident():
    """A plain card failure is NOT a provider incident — it still reports
    per card (aggregated, but not as a fleet-wide outage)."""
    deliveries = [
        _delivery("t_1", "card one", [_Ev("gave_up", 1, {"error": "worker exited without calling kanban_complete"})]),
        _delivery("t_2", "card two", [_Ev("gave_up", 2, {"error": "worker exited without calling kanban_complete"})]),
    ]
    notices = _build_notices(deliveries)
    assert len(notices) == 1
    assert notices[0].incident is False
    assert notices[0].kind == "aggregate"
    assert "card one" in notices[0].text and "card two" in notices[0].text


def test_burst_cap_folds_overflow_into_one_notice():
    """The per-chat cap bounds what ONE human sees per interval.

    ``build()`` groups by (board, destination), so cards on the SAME board
    already collapse into one notice. The per-chat cap is the outer
    ceiling: notices from DIFFERENT boards that land in the same chat are
    folded into one, and the message reports how many it absorbed.
    """
    from gateway.kanban_notify_burst_ctrl import BurstController

    def _d(tid, title, board):
        d = _delivery(tid, title, [_Ev("gave_up", 1, {"error": "boom"})], chat="8943042074")
        d["board"] = board
        return d

    deliveries = [_d(f"t_{i}", f"card {i}", f"board{i}") for i in range(4)]
    ctrl = BurstController(max_per_chat=1)
    notices = ctrl.build(deliveries)
    assert len(notices) == 4, "one notice per (board, destination) group"

    capped = ctrl.apply_cap(notices)
    assert len(capped) == 1, "the per-chat cap keeps one notice"
    assert capped[0].count == 4, "the overflow is folded into the kept notice"
    assert capped[0].suppressed == 3, "the message reports what it absorbed"


def test_dedupe_prevents_duplicate_delivery():
    """A retried tick re-derives the same notices; they must not double."""
    from gateway.kanban_notify_burst_ctrl import BurstController

    deliveries = [
        _delivery("t_1", "card one", [_Ev("gave_up", 1, {"error": "boom"})]),
    ]
    ctrl = BurstController(max_per_chat=20)
    first = ctrl.build(deliveries)
    assert len(first) == 1
    ctrl.mark_delivered(first)
    second = ctrl.dedupe(ctrl.build(deliveries))
    assert second == [], "the same content must not be delivered twice"


def test_quota_parked_event_is_not_notified():
    """A quota park is a provider event — it must never ping per-card.

    ``quota_parked`` is not a terminal kind, so the notifier never claims it.
    """
    from gateway.kanban_watchers_notifier import TERMINAL_KINDS
    assert "quota_parked" not in TERMINAL_KINDS
    assert "gave_up" in TERMINAL_KINDS


def test_quota_parked_event_is_not_shaped_into_a_notice():
    """``quota_parked`` never reaches the notice path either.

    Even if a quota park event were somehow claimed, it is not a failure
    kind, so the burst controller leaves it alone and no per-card DM fires.
    """
    from gateway.kanban_notify_burst import FAILURE_KINDS

    assert "quota_parked" not in FAILURE_KINDS
    assert "quota_parked" not in {"gave_up", "crashed", "timed_out"}
