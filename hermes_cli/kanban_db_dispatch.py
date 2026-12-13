"""Dispatcher: crash/stale/orphan detection, failure accounting and the respawn circuit breaker, memory-aware concurrency caps, the one-shot ``dispatch_once`` pass, worker spawning (``_default_spawn``), worker-log rotation and the long-lived ``run_daemon`` loop.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Iterator
from typing import Mapping
from typing import Optional
from typing import TYPE_CHECKING

from hermes_cli import memory_budget as _memory_budget
from hermes_cli.quiet_single_query import (
    KANBAN_WORKER_EXIT_TRAILER,
    KANBAN_WORKER_EXIT_TRAILER_RUN,
)

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task


# After this many consecutive non-success attempts on a task/profile the
# dispatcher parks the task in ``blocked`` with a reason — prevents retry storms.
DEFAULT_FAILURE_LIMIT = 2

# Keep a little wall-clock budget for the worker to observe a terminal timeout
# and make a terminal board call (kanban_block/kanban_complete/kanban_request_review)
# before max_runtime_seconds kills it.
KANBAN_TERMINAL_TIMEOUT_GRACE_SECONDS = 30

# A healthy worker is still alive for a while after kanban_complete /
# kanban_request_review returns (final assistant turn, session persistence), so
# a run's retained worker is only reaped once ended_at is at least this old
# (two default dispatch ticks).
TERMINAL_WORKER_REAP_GRACE_SECONDS = 120

# ---------------------------------------------------------------------------
# Respawn guard constants
# ---------------------------------------------------------------------------

# Patterns in ``last_failure_error`` that gate re-spawn. Split into two sets so
# transient quota walls self-heal while real auth failures stay surfaced.
#
# ``_RESPAWN_QUOTA_RE`` — transient. A worker crashed / timed out on a quota or
# billing error ("HTTP 429", "rate limit", "billing", "subscription", "out of
# credits", "exhausted", "token plan"). The provider recovers on the order of
# minutes; apply a cooldown (see ``DEFAULT_QUOTA_BLOCK_SECONDS``) and let the
# next tick probe. This is the fix for #t_cfbbb112: a quota-flavoured
# ``last_failure_error`` stamped by a crashed worker used to park the task
# forever under ``blocker_auth``.
#
# ``_RESPAWN_AUTH_RE`` — terminal. The provider returned 401/403/"unauthorized"
# /"forbidden"/"invalid api key" /"access denied" /"permission denied", or the
# worker's own diagnostics named an auth token ("ANTHROPIC_TOKEN not set"). A
# retry won't help; surface via ``blocker_auth`` for a human.
#
# The auth family is a curated list, NOT an open ``auth\w*`` stem: that stem
# also matched ordinary English words like "author"/"authored"/"authoring"/
# "authoritative" in worker progress prose, parking a healthy card forever
# (#117009). The curated stems below still cover the real failure phrasings
# ("auth failed", "authentication error", "authorizing the request").
_RESPAWN_QUOTA_RE = re.compile(
    r"\b("
    r"quota|"
    r"rate[\s_\-]?limit|rate[\s_\-]?limited|"
    r"429|"
    r"billing|"
    r"subscription|"
    r"out[\s_]of[\s_]credits|"
    r"entitlement[\s_]exhausted|"
    r"exhausted|"
    r"token[\s_]plan"
    r")\b",
    re.IGNORECASE,
)
_RESPAWN_AUTH_RE = re.compile(
    r"\b("
    r"403|"
    r"auth|"
    r"authenticat(?:e|es|ed|ing|ion)|"
    r"authoriz(?:e|es|ed|ing|ation)|"
    r"authoris(?:e|es|ed|ing|ation)|"
    r"authz|"
    r"unauthorized|"
    r"forbidden|"
    r"invalid[\s_]api[\s_]key|"
    r"access[\s_]denied|"
    r"permission[\s_]denied"
    r")\b",
    re.IGNORECASE,
)
_RESPAWN_BLOCKER_RE = re.compile(
    r"\b("
    # Quota family (transient — self-heals via DEFAULT_QUOTA_BLOCK_SECONDS).
    r"quota|"
    r"rate[\s_\-]?limit(?:ed)?|"
    r"429|"
    r"billing|"
    r"subscription|"
    r"out[\s_]of[\s_]credits|"
    r"entitlement[\s_]exhausted|"
    r"exhausted|"
    r"token[\s_]plan|"
    # Auth family (terminal — surfaces via blocker_auth). Curated stems only;
    # see the #117009 note above.
    r"403|"
    r"auth|"
    r"authenticat(?:e|es|ed|ing|ion)|"
    r"authoriz(?:e|es|ed|ing|ation)|"
    r"authoris(?:e|es|ed|ing|ation)|"
    r"authz|"
    r"unauthorized|"
    r"forbidden|"
    r"invalid[\s_]api[\s_]key|"
    r"access[\s_]denied|"
    r"permission[\s_]denied"
    r")\b",
    re.IGNORECASE,
)

# Within this window a completed run counts as "recent proof"; don't re-spawn.
_RESPAWN_GUARD_SUCCESS_WINDOW = 3600  # 1 hour

# Cooldown after a rate-limited (quota-wall) requeue before re-spawning. Without
# it the task would re-spawn on the very next tick and bounce off the same quota
# wall, burning a worker slot every tick for hours. Overridable via
# ``HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS``.
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 300  # 5 minutes

# Cooldown after a CRASH / TIMEOUT that stamped a quota-flavoured
# ``last_failure_error``. Distinct from the rate-limit cooldown above: that
# path only fires when the latest run's outcome is ``rate_limited`` (a clean
# EX_TEMPFAIL exit). When a worker crashes (pid died), times out, or
# otherwise ends without a rate-limited requeue, the quota text in
# ``last_failure_error`` used to park the task forever under ``blocker_auth``.
# This cooldown gives the same self-heal to the crash path, keyed off the
# latest ended run's timestamp. Long enough to skip the next tick (don't burn
# a worker slot on a still-warm wall), short enough that recovery is
# automatic once the provider is healthy. Overridable via
# ``HERMES_KANBAN_QUOTA_BLOCK_SECONDS``.
DEFAULT_QUOTA_BLOCK_SECONDS = 900  # 15 minutes

# Bounded cooldown for the ``blocker_auth`` family. The auth family is normally
# terminal — a 401 needs a human, and parking indefinitely is correct for a
# genuinely dead credential. But a provider OUTAGE is not a credential problem:
# an unreachable provider yields the same "auth"-flavoured text, and parking on
# it strands the entire ready queue. Live proof (t_498b52ce): minimax was
# unavailable on 2026-11-23 and the friday kanban dispatcher spawned 0 workers
# for ~2h45m while the ready queue stayed non-empty; the "consecutive ticks"
# counter climbed to 36 with nothing but ``blocker_auth`` holding the line.
#
# This bound was introduced on the ``fix/blocker-auth-outcome-based-t_258dc2c3``
# line (165954667c) and LOST when 342ff1ce1f restored the respawn-guard
# quota/auth split onto the live dispatch path — so the live tree parked on auth
# forever again. Restored here, alongside the quota cooldown it parallels.
#
# 30 minutes is deliberately short relative to the outage it has to cover: a
# provider outage should re-probe on the order of a dispatcher tick cycle, not
# on the order of a human's lunch break. A genuinely dead credential does NOT
# become a hot loop here — the card simply re-probes every 30 minutes, and the
# separate ``consecutive_failures`` breaker still trips it to ``blocked`` for a
# human after the normal number of failures. Overridable via
# ``HERMES_KANBAN_AUTH_BLOCK_SECONDS``; ``0`` disables the cooldown (matches the
# quota / rate-limit escape hatches).
DEFAULT_AUTH_BLOCK_SECONDS = 1800  # 30 minutes

# Within this window a GitHub PR URL in a comment blocks re-spawn.
_RESPAWN_GUARD_PR_WINDOW = 86400  # 24 hours

_RESPAWN_GUARD_PR_URL_RE = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+",
    re.IGNORECASE,
)


@dataclass
class DispatchResult:
    """Outcome of a single ``dispatch`` pass.

    ``kanban.default_assignee`` applied this tick before spawning (#27145). Surfaces the auto-assignment to
    telemetry / CLI / dashboard so the operator can see when the dispatcher is acting on the fallback rule
    ``kanban.max_in_progress_per_profile`` (#21582). Each entry is ``(task_id, assignee,
    current_running_count)``. NOT an operator-actionable failure — the task will be picked up on a
    subsequent tick when the assignee has capacity. Separate bucket so telemetry / dashboards can show "this
    profile is busy" vs
    the board's dispatch lock (issue #35240). A losing dispatcher does no DB writes this tick — the lock
    holder is making progress on the same board. This is the steady-state signal that a single-writer guard
    is
    """

    reclaimed: int = 0
    promoted: int = 0
    scheduled_promoted: int = 0
    """``scheduled`` cards whose ``SCHEDULED_UNTIL`` marker elapsed and were
    auto-promoted to ``ready``/``todo`` this tick (t_76ca260a / t_e9e31d10).
    Distinct from ``promoted`` so dashboards / telemetry can distinguish
    parent-gating promotions from time-based schedule promotions."""
    scheduled_promotion_deferred: list[str] = field(default_factory=list)
    """``scheduled`` cards whose marker elapsed but whose schedule reason
    carries an explicit resume precondition the sweep cannot verify — left
    parked for a human rather than woken on the marker alone."""
    reconciled_orphans: list[str] = field(default_factory=list)
    """``running`` cards requeued by :func:`reconcile_orphaned_running` (broken
    claim bookkeeping, dead/gone worker)."""
    reconciled_invalid_status: list[str] = field(default_factory=list)
    """Cards whose ``status`` was outside the workflow and were repaired by
    :func:`reconcile_invalid_status` (e.g. a card parked on ``in_progress``)."""
    reaped_terminal_workers: list[str] = field(default_factory=list)
    """Task ids whose worker outlived its closed run and was terminated by
    :func:`reap_terminal_workers`."""
    spawned: list[tuple[str, str, str]] = field(default_factory=list)
    """``(task_id, assignee, workspace_path)`` triples."""
    skipped_unassigned: list[str] = field(default_factory=list)
    """Ready task ids with no assignee at all — operator-actionable (usually a
    misfiled task waiting for routing)."""
    auto_assigned_default: list[str] = field(default_factory=list)
    """Unassigned task ids that had ``kanban.default_assignee`` applied this
    tick before spawning, so telemetry/CLI/dashboard can show the dispatcher
    acting on the fallback rule rather than explicit assignments."""
    skipped_nonspawnable: list[str] = field(default_factory=list)
    """Ready task ids whose assignee names a control-plane lane (e.g. a Claude
    Code terminal like ``orion-cc``), not a Hermes profile. Expected steady-state
    on multi-lane setups, NOT operator-actionable; tracked apart so health
    telemetry can tell "stuck" from "correctly idle"."""
    skipped_per_profile_capped: list[tuple[str, str, int]] = field(default_factory=list)
    """``(task_id, assignee, current_running_count)`` deferred because the
    assignee is at ``kanban.max_in_progress_per_profile``. Picked up on a later
    tick; separate bucket so dashboards show "profile busy" vs "stuck"."""
    crashed: list[str] = field(default_factory=list)
    """Task ids reclaimed because their worker PID disappeared."""
    auto_blocked: list[str] = field(default_factory=list)
    """Task ids auto-blocked by the spawn-failure circuit breaker."""
    timed_out: list[str] = field(default_factory=list)
    """Task ids whose workers exceeded ``max_runtime_seconds``."""
    stale: list[str] = field(default_factory=list)
    """Task ids reclaimed for no heartbeat within ``dispatch_stale_timeout_seconds``."""
    respawn_guarded: list[tuple[str, str]] = field(default_factory=list)
    """``(task_id, reason)`` skipped by the respawn guard. Reasons:
    ``"blocker_auth"`` (auth pattern in ``last_failure_error`` — surfaces for a
    human; retrying will not help), ``"quota_parked"`` (card parked behind a
    provider quota wall until the provider's stated reset time; bounded and
    self-releasing — NOT a failure), ``"quota_cooldown"`` (quota/billing/rate
    text from a crashed worker; transient — wait
    ``DEFAULT_QUOTA_BLOCK_SECONDS`` then probe), ``"rate_limit_cooldown"``
    (latest run ``rate_limited`` within the rate-limit cooldown;
    ``DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS``), ``"recent_success"`` (completed
    run within guard window), ``"active_pr"`` (GitHub PR URL in a recent
    comment)."""
    rate_limited: list[str] = field(default_factory=list)
    """Task ids whose workers bailed on a provider rate-limit / quota wall
    (EX_TEMPFAIL sentinel exit) and were released to ``ready`` WITHOUT counting
    a failure — a long quota window must never trip the circuit breaker."""
    quota_parked: list[str] = field(default_factory=list)
    """Task ids PARKED behind a provider quota wall because they exhausted their
    rate-limit retry budget. The card is NOT failed and NOT given up: it stays
    ``ready`` and resumes on its own when the provider's stated reset time
    arrives (t_aa941a8e)."""
    skipped_locked: bool = False
    """True when another process held the board's dispatch lock: this tick did
    no DB writes; the lock holder is making progress on the same board."""
    memory_pressure: Optional[str] = None
    """Memory pressure that restricted this tick: ``"critical"`` (no new
    workers), ``"elevated"`` (at most one), ``None`` (no restriction).
    Reclaim/promotion bookkeeping still ran; deferred tasks stay queued."""
    concurrency_capped: Optional[str] = None
    """Which concurrency cap held this tick back, if any: ``"max_spawn"`` (the
    board already had ``kanban.max_spawn`` workers running), ``"max_in_progress"``
    (the host-wide worker cap is reached), or ``None`` for no cap. A tick held
    this way spawned nothing BY DESIGN — it returned before the ready lane was
    even enumerated, so no ready row was examined and no per-row event (e.g.
    ``skipped_nonspawnable``) was written. A board in this state is at its
    concurrency limit, not broken; telemetry must be able to say so instead of
    reporting a zero-spawn tick as a stuck dispatcher (#t_076e0b7e)."""


def describe_suppression(results: Iterable[Optional[DispatchResult]]) -> str:
    """One line naming why the tick(s) held ready work back, or ``""``.

    ``active_pr=1, recent_success=2, rate_limited=1, skipped_locked=1,
    memory_pressure=critical`` — the respawn-guard reasons counted per task
    plus the tick-level holds. Feeds the "dispatcher stuck" warnings of the
    CLI daemon and the embedded gateway dispatcher, which otherwise report a
    bare zero-spawn count while ``hermes kanban tail`` is the only place the
    guard reason is written (#111910).
    """
    counts: dict[str, int] = {}
    pressure: Optional[str] = None
    for res in results:
        if res is None:
            continue
        for _task_id, reason in res.respawn_guarded:
            counts[reason] = counts.get(reason, 0) + 1
        if res.rate_limited:
            counts["rate_limited"] = counts.get("rate_limited", 0) + len(res.rate_limited)
        if res.quota_parked:
            # Parked cards are NOT failures and NOT a stuck dispatcher — but a
            # provider wall parking the whole board IS the reason no work is
            # flowing, so it belongs in the one-line suppression summary.
            counts["quota_parked"] = counts.get("quota_parked", 0) + len(res.quota_parked)
        if res.skipped_locked:
            counts["skipped_locked"] = counts.get("skipped_locked", 0) + 1
        cap = getattr(res, "concurrency_capped", None)
        if cap:
            # A board at its concurrency cap produced a zero-spawn tick BY
            # DESIGN. Without this the health telemetry reports it as a stuck
            # dispatcher and tells the operator to check profile health, venv
            # and credentials — advice that is wrong for a capped board and
            # sends triage after the wrong cause (#t_076e0b7e). Keyed by the
            # cap that fired so the summary names WHICH limit was reached.
            counts[cap] = counts.get(cap, 0) + 1
        if res.memory_pressure:
            pressure = res.memory_pressure
    parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    if pressure:
        parts.append(f"memory_pressure={pressure}")
    return ", ".join(parts)


def cap_only_suppression(results: Iterable[Optional[DispatchResult]]) -> bool:
    """True when the ONLY reason these ticks held work back was a concurrency cap.

    A board at its ``max_spawn`` (per-board) or ``max_in_progress`` (host-wide)
    limit is applying the back-pressure the operator configured — it is NOT
    stuck, and the dispatcher did exactly what it was told to do. Counting such
    a tick as a "bad tick" raises a stuck-dispatcher alarm whose remediation
    advice (check profile health, venv, PATH, credentials) cannot possibly
    help, and buries the real signal (#t_076e0b7e).

    Returns False when nothing was held back at all, and False when any tick
    was held back for a reason that IS actionable (a respawn guard, a rate
    limit, a quota wall, a lost dispatch lock, memory pressure) — those must
    keep alarming.
    """
    saw_cap = False
    for res in results:
        if res is None:
            continue
        if getattr(res, "concurrency_capped", None):
            saw_cap = True
            continue
        if res.respawn_guarded or res.rate_limited or res.quota_parked:
            return False
        if res.skipped_locked:
            return False
        if res.memory_pressure:
            return False
    return saw_cap


# Bounded registry of recently-reaped worker exits, filled by the reap loop in
# ``dispatch_once`` and read by ``detect_crashed_workers`` to classify a dead-pid
# task. Entry: ``pid -> (raw_wait_status, reaped_at_epoch, run_id)``; raw status
# kept so both WIFEXITED/WEXITSTATUS and WIFSIGNALED can be consulted. Trimmed by
# age plus a total size cap. Process-local by nature (``waitpid`` only reaps our
# own children): a per-tick ``hermes kanban dispatch`` process finds it empty, so
# ``_classify_dead_worker_exit`` falls back to the exit trailer the worker
# leaves in its own log (``KANBAN_WORKER_EXIT_TRAILER``).
#
# The ``run_id`` is what makes the entry ATTRIBUTABLE. A bare pid is not: the
# gateway reaps EVERY child it ever had (``waitpid(-1)``), Linux recycles pids,
# and the registry's "duplicate pids overwrite (latest wins)" rule means a
# recycled pid inherits whatever status an earlier, unrelated child left behind.
# Booked as this run's verdict, that foreign ``rc=0`` is the very false-success
# the run-scoped trailer exists to prevent -- so an entry that cannot be tied to
# THIS run is not used as this run's exit code (see ``_classify_worker_exit``).
_RECENT_WORKER_EXIT_TTL_SECONDS = 600
_RECENT_WORKER_EXITS_MAX = 4096
_recent_worker_exits: dict[int, tuple[int, float, Optional[int]]] = {}

# The run each worker pid was spawned for: ``pid -> run_id``. This is what binds a
# reaped exit status to the run that owns it, so a pid that was recycled (or a
# child the gateway reaped that was never a Kanban worker at all) cannot be
# booked as another run's verdict. Bounded like the registry it feeds.
_SPAWNED_WORKER_RUNS_MAX = 4096
_spawned_worker_runs: dict[int, int] = {}

# Windows has no ``waitpid(-1)``: a child's exit code is only recoverable
# through a live handle, so ``_default_spawn`` parks each worker's ``Popen``
# here (Windows only) and ``reap_worker_zombies`` polls it. Entry: ``pid -> Popen``.
_live_worker_procs: dict[int, subprocess.Popen] = {}


def _wait_status_from_returncode(returncode: int) -> int:
    """Encode a ``Popen.returncode`` in the wait-status layout the registry stores."""
    return (int(returncode) & 0xFF) << 8


def _remember_spawned_worker_run(pid: int, run_id: Optional[int]) -> None:
    """Bind a spawned worker pid to the run it was spawned for.

    The reap registry is keyed by pid, and pids are recycled: without this map a
    later run whose pid was already reaped for an earlier, unrelated child would
    inherit that child's exit status -- including a clean ``rc=0`` that flatters
    the ``crashed=N`` counter. With it, an exit status only speaks for the run
    that owns the pid.
    """
    if not pid or pid <= 0 or run_id is None:
        return
    _spawned_worker_runs[int(pid)] = int(run_id)
    if len(_spawned_worker_runs) > _SPAWNED_WORKER_RUNS_MAX:
        for _pid in list(_spawned_worker_runs)[: len(_spawned_worker_runs) // 2]:
            _spawned_worker_runs.pop(_pid, None)


def _record_worker_exit(pid: int, raw_status: int, run_id: Optional[int] = None) -> None:
    """Record a reaped child's exit status; duplicate pids overwrite (latest wins).

    ``run_id`` is the run the child was spawned for, so a later reader can tell
    THIS run's exit status from a foreign one that happens to share the pid.
    """
    if not pid or pid <= 0:
        return
    now = time.time()
    _recent_worker_exits[int(pid)] = (int(raw_status), now, run_id)
    if len(_recent_worker_exits) > _RECENT_WORKER_EXITS_MAX // 2:
        cutoff = now - _RECENT_WORKER_EXIT_TTL_SECONDS
        for _pid in [p for p, (_s, t, _r) in _recent_worker_exits.items() if t < cutoff]:
            _recent_worker_exits.pop(_pid, None)
    if len(_recent_worker_exits) > _RECENT_WORKER_EXITS_MAX:
        # Drop oldest half.
        ordered = sorted(_recent_worker_exits.items(), key=lambda kv: kv[1][1])
        for _pid, _ in ordered[: len(ordered) // 2]:
            _recent_worker_exits.pop(_pid, None)


def _classify_worker_exit(pid: int) -> tuple[str, Optional[int]]:
    """``(kind, code)`` for a reaped worker PID: ``clean_exit`` (rc 0 while
    still ``running`` = protocol violation), ``rate_limited``
    (``KANBAN_RATE_LIMIT_EXIT_CODE``, never counts as a failure),
    ``nonzero_exit``, ``signaled`` (``code`` is the signal), ``unknown`` (pid
    not in the reap registry; ``code`` None).

    The entry speaks for a run ONLY when the dispatcher knows that pid IS this
    run's worker -- see ``_worker_exit_code_for_run``, which applies that check
    before the status is used.
    """
    entry = _recent_worker_exits.get(int(pid))
    if entry is None:
        return ("unknown", None)
    raw, _reaped_at, _entry_run = entry
    # Bit-level POSIX wait-status decode instead of os.WIFEXITED/WEXITSTATUS/
    # WIFSIGNALED/WTERMSIG: those helpers do not exist on Windows, where the
    # registry is fed by reap_worker_zombies' Popen poll. Low 7 bits = signal
    # (0 = normal exit, 0x7F = stopped), bits 8-15 = exit code.
    raw = int(raw)
    signal_number = raw & 0x7F
    if signal_number == 0:
        return _exit_code_kind((raw >> 8) & 0xFF)
    if signal_number != 0x7F:
        return ("signaled", signal_number)
    return ("unknown", None)


def _worker_exit_code_for_run(pid: int, run_id: Optional[int]) -> tuple[str, Optional[int]]:
    """``(kind, code)`` for a reaped pid, but only if the pid is THIS run's worker.

    The reap registry is keyed by BARE pid: the gateway reaps every child it
    ever had (``waitpid(-1)``), Linux recycles pids, and "duplicate pids
    overwrite (latest wins)" means a recycled pid inherits an earlier, unrelated
    child's exit status. Booked as this run's verdict, a foreign ``rc=0`` is a
    false success -- and it SILENCES the run-scoped trailer, because the
    registry outranks the log.

    So a pid the dispatcher knows belongs to a DIFFERENT run is not this run's
    exit code: it is reported as ``unknown`` and the caller falls back to the
    run-scoped trailer. A pid the dispatcher knows nothing about keeps the
    legacy behaviour -- the registry is the only evidence there is, and refusing
    it would lose a real exit code.

    Measured on the homelab board (t_ee502c27, 2026-11-30): run 62994 wrote
    ``rc=1 run=62994`` and was booked ``exit_code=0`` / ``protocol_violation``,
    while run 62995 one tick later wrote ``rc=1 run=62995`` and was booked
    ``exit_code=1`` / ``crashed``. Both runs carried the same worker output.
    """
    kind, code = _classify_worker_exit(pid)
    if kind == "unknown" or run_id is None:
        return kind, code
    owner_run = _spawned_worker_runs.get(int(pid))
    if owner_run is None:
        # The dispatcher may not have spawned this pid itself (it reaps every
        # child it ever had); fall back to the run the entry was recorded for.
        entry = _recent_worker_exits.get(int(pid))
        owner_run = entry[2] if entry else None
    if owner_run is not None and int(owner_run) != int(run_id):
        # The pid belongs to a DIFFERENT run: it was recycled, so this status is
        # not this run's exit code.
        return ("unknown", None)
    return kind, code


def _exit_code_kind(code: int) -> tuple[str, int]:
    """``(kind, code)`` for a worker's exit code, however it was observed."""
    if code == 0:
        return ("clean_exit", 0)
    if code == _kb.KANBAN_RATE_LIMIT_EXIT_CODE:
        return ("rate_limited", code)
    if code == _kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE:
        return ("terminal_provider", code)
    return ("nonzero_exit", code)


_EXIT_TRAILER_RE = re.compile(
    r"^" + re.escape(KANBAN_WORKER_EXIT_TRAILER) + r"(\d+)\s*$", re.MULTILINE,
)

# A run-stamped trailer: ``[kanban-worker-exit] rc=<code> run=<id>``. The run id is what makes
# the witness self-identifying -- the per-task log is shared by every run of the card.
_EXIT_TRAILER_STAMPED_RE = re.compile(
    r"^" + re.escape(KANBAN_WORKER_EXIT_TRAILER) + r"(\d+)"
    + re.escape(KANBAN_WORKER_EXIT_TRAILER_RUN) + r"(\d+)\s*$",
    re.MULTILINE,
)


def _worker_log_exit_code(
    task_id: str, board: Optional[str] = None, *, run_id: Optional[int] = None,
    runs_before: int = 0,
) -> Optional[int]:
    """Exit code from the trailer THIS run wrote to its own log; None when absent.

    The durable twin of ``_recent_worker_exits``: written by the worker itself
    (``hermes_cli.quiet_single_query.exit_single_query``), so it is there whether
    or not the process running this sweep ever reaped the worker.

    The per-task log is append-mode and SHARED by every run of the card, so the
    trailer that matters is the one belonging to the run being classified. A
    trailer carries its run id (``[kanban-worker-exit] rc=<code> run=<id>``); a
    trailer written by a DIFFERENT run is ignored, because booking it would
    attribute another run's exit -- and its output -- to this one.

    Without that scoping a re-run inherits the previous run's trailer: a run
    that died silently (killed, OOM, no exit epilogue) leaves no trailer of its
    own and is booked with the previous run's ``rc=0``, i.e. a confident
    false-success that also flatters the dispatcher's ``crashed=N`` counter.

    Legacy trailers (written before the run id was stamped) carry no run id, so
    there is no way to tell WHICH run wrote one. They are accepted ONLY when
    this is the card's FIRST run (``runs_before == 0``): then the card has had
    exactly one run and exactly one plausible witness, and refusing it would
    lose a real exit code. On any later run an unstamped trailer belongs to some
    earlier run and is refused rather than guessed at -- the honest answer for a
    run that left no evidence of its own is "no exit code", which books it as a
    plain crash.

    Once any stamped trailer exists, the stamp is authoritative: an unstamped
    trailer beside it is stale evidence, not a witness for this run.

    Measured (t_d0a68830 / t_d8d6c78f): runs 41225, 41248, 41253, 41322, 41338
    and 41360 were each booked with a trailer written by an EARLIER run of the
    same card, so a silent death was reported as a clean protocol violation.
    """
    try:
        raw = _kb.read_worker_log(task_id, tail_bytes=4000, board=board)
    except Exception:
        return None
    raw = raw or ""
    stamped = _EXIT_TRAILER_STAMPED_RE.findall(raw)
    if stamped:
        if run_id is None:
            # No run to match against: the newest stamped trailer is the best
            # available witness, but only if every stamped trailer agrees.
            codes = {code for code, _ in stamped}
            return int(stamped[-1][0]) if len(codes) == 1 else None
        for code, trailer_run in reversed(stamped):
            if str(run_id) == trailer_run:
                return int(code)
        # A stamped trailer exists but none belongs to this run: this run left
        # no trailer of its own. Report nothing rather than another run's exit.
        return None
    legacy = _EXIT_TRAILER_RE.findall(raw)
    if legacy and runs_before == 0:
        # The card's first run: the only trailer in the log can only be its own.
        return int(legacy[-1])
    return None


def reap_worker_zombies() -> list[int]:
    """Reap exited workers without blocking; returns reaped PIDs. POSIX reaps
    every child via ``waitpid(-1)``; Windows polls the ``Popen`` handles
    parked by ``_default_spawn`` (the only way to learn a child's exit code
    there), so the rate-limit sentinel exit is classified on both hosts.

    The reaped pid is recorded against the run it was spawned for, so a later
    reader can tell this run's exit status from a foreign child that happens to
    share the pid (``waitpid(-1)`` reaps EVERY child, and pids are recycled)."""
    reaped: list[int] = []
    if _kb._IS_WINDOWS:
        for pid, proc in list(_live_worker_procs.items()):
            returncode = proc.poll()
            if returncode is None:
                continue
            _record_worker_exit(pid, _wait_status_from_returncode(returncode),
                                _spawned_worker_runs.get(pid))
            _live_worker_procs.pop(pid, None)
            reaped.append(pid)
        return reaped
    try:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
            _record_worker_exit(pid, status, _spawned_worker_runs.get(pid))
            reaped.append(pid)
    except Exception:
        pass
    return reaped


def _pid_alive(pid: Optional[int]) -> bool:
    """Return True if ``pid`` is still running on this host.

    Uses ``gateway.status._pid_exists`` (OpenProcess on Windows, ``os.kill(pid, 0)``
    on POSIX). **DO NOT** call ``os.kill(pid, 0)`` directly on Windows — there
    ``sig=0`` is ``CTRL_C_EVENT`` broadcast to the console group, potentially
    killing unrelated processes.

    Zombies (exited, not yet reaped) still pass the existence check, so a
    worker would look "alive" forever between exit and reap. Linux: peek at
    ``/proc/<pid>/status`` and treat ``State: Z`` as dead; macOS: ask ``ps``
    for the BSD ``stat`` field and treat ``Z`` as dead.
    """
    if not pid or pid <= 0:
        return False
    from gateway.status import _pid_exists
    if not _pid_exists(int(pid)):
        return False
    if sys.platform == "linux":
        try:
            with open(f"/proc/{int(pid)}/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("State:"):
                        # "State:\tZ (zombie)" → dead
                        if "Z" in line.split(":", 1)[1]:
                            return False
                        break
        except (FileNotFoundError, PermissionError, OSError):
            # proc entry gone → already reaped; treat as dead.
            pass
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(int(pid))],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='replace',
                timeout=1,
                check=False,
            )
            if proc.returncode != 0:
                return False
            if "Z" in (proc.stdout or "").strip():
                return False
        except (OSError, subprocess.SubprocessError, TimeoutError):
            # If the secondary probe fails, keep the kill(0) answer.
            pass
    return True


# ``worker_started_at`` value for a spawn whose fingerprint could not be captured. Distinct from the
# NULL legacy row (pre-fingerprint spawn): such a worker is held (its claim is never released beside
# the live PID) but NEVER signalled — missing process identity is refusal, not permission (#99558).
UNVERIFIED_WORKER_FINGERPRINT = "unverified"


def _process_fingerprint(pid: int) -> Optional[str]:
    """Restart-stable identity of a live process: ``"<instantiation epoch>|<start time>"``. The start
    time alone (``/proc/<pid>/stat`` field 22 on Linux) is clock ticks since THIS boot, so a row that
    survives a reboot could match an unrelated process with the same PID and the same tick value;
    ``gateway.drain_control.current_instantiation_epoch`` (``boot_id`` + PID-1 start) changes on every
    reboot / container recreate, so the composed value never survives one. ``None`` when unreadable."""
    from gateway.drain_control import current_instantiation_epoch
    from gateway.status import get_process_start_time
    start = get_process_start_time(int(pid))
    if start is None:
        return None
    return f"{current_instantiation_epoch()}|{start}"


def _worker_alive(pid: Optional[int], started_at) -> bool:
    """True when ``pid`` is live AND is still the worker we spawned. ``started_at`` is the fingerprint
    recorded by ``_set_worker_pid``; after a reboot (or any PID recycle) an unrelated process can own
    the number, so bare existence is never enough to extend a claim or to signal. A legacy row without
    a fingerprint keeps the existence answer: killing it is the pre-fingerprint behaviour and the row is
    rewritten with a fingerprint on its next spawn. An UNVERIFIED spawn also keeps the existence answer
    (a claim is never released beside a possibly-live worker) but ``_terminate_reclaimed_worker``
    refuses to signal it."""
    if not _kb._pid_alive(pid):
        return False
    if started_at == UNVERIFIED_WORKER_FINGERPRINT:
        return True
    return not _pid_recycled(pid, started_at)


def _pid_recycled(pid: Optional[int], started_at) -> bool:
    """True when a live ``pid`` is NOT the process fingerprinted at spawn (or the fingerprint can no
    longer be read). Signalling it would hit a stranger. ``None`` fingerprint = legacy row, never
    recycled; the UNVERIFIED marker is always foreign. An integer fingerprint (rows written before the
    boot witness was added) compares the start time only."""
    if started_at is None or not pid:
        return False
    if started_at == UNVERIFIED_WORKER_FINGERPRINT:
        return True
    if isinstance(started_at, str) and "|" in started_at:
        return _process_fingerprint(int(pid)) != started_at
    from gateway.status import _start_times_agree, get_process_start_time
    current = get_process_start_time(int(pid))
    if current is None:
        return True
    try:
        return not _start_times_agree(current, started_at)
    except (TypeError, ValueError):
        return True


def _kill_fn(signal_fn) -> Optional[Callable[[int, int], None]]:
    """``signal_fn`` test hook, else ``os.kill`` when the platform has one."""
    if signal_fn is not None:
        return signal_fn
    return os.kill if hasattr(os, "kill") else None


def _poll_worker_exit(pid: int, started_at: Optional[int] = None) -> bool:
    """Poll ~5 s (10 x 0.5 s) for ``pid`` to die; True once it is gone."""
    for _ in range(10):
        if not _worker_alive(pid, started_at):
            return True
        time.sleep(0.5)
    return False


def _sigkill(kill, pid: int) -> bool:
    """Best-effort SIGKILL; True when the signal was delivered."""
    try:
        # signal.SIGKILL doesn't exist on Windows; SIGTERM maps to TerminateProcess.
        kill(int(pid), getattr(signal, "SIGKILL", signal.SIGTERM))
        return True
    except (ProcessLookupError, OSError):
        return False


def _terminate_reclaimed_worker(
    pid: Optional[int],
    claim_lock: Optional[str],
    *,
    signal_fn=None,
    started_at=None,
) -> dict[str, Any]:
    """Best-effort host-local worker termination for reclaim paths. ``started_at`` is the spawn-time
    fingerprint: when the live process no longer matches it, the PID was recycled and nothing is
    signalled — the worker is gone, which is what the reclaim wanted (``terminated`` = True). An
    UNVERIFIED spawn (fingerprint capture failed) that is still live is never signalled either, but
    it is reported as surviving (``signal_refused``) so the reclaim holds the claim instead of
    spawning a duplicate beside it."""
    info: dict[str, Any] = {
        "prev_pid": int(pid) if pid else None,
        "host_local": False,
        "termination_attempted": False,
        "terminated": False,
        "sigkill": False,
    }
    if not pid or pid <= 0 or not claim_lock:
        return info
    if not str(claim_lock).startswith(_kb._host_prefix()):
        return info
    info["host_local"] = True

    kill = _kill_fn(signal_fn)
    if kill is None:
        return info
    if started_at == UNVERIFIED_WORKER_FINGERPRINT:
        # Never signal by bare number: a dead PID is "gone" (reclaim proceeds), a live one is held.
        info["signal_refused"] = True
        info["terminated"] = not _kb._pid_alive(pid)
        return info
    if _kb._pid_alive(pid) and _pid_recycled(pid, started_at):
        info["terminated"] = True
        info["pid_recycled"] = True
        return info

    info["termination_attempted"] = True
    try:
        kill(int(pid), signal.SIGTERM)
    except OSError:
        # Already gone = successful termination (Windows reports an absent pid as a bare OSError, not
        # ProcessLookupError). Leaving terminated=False would make the reclaim defer forever.
        info["terminated"] = not _worker_alive(pid, started_at)
        return info

    if _poll_worker_exit(pid, started_at):
        info["terminated"] = True
        return info
    if _worker_alive(pid, started_at):
        if not _sigkill(kill, pid):
            return info
        info["sigkill"] = True
    info["terminated"] = not _worker_alive(pid, started_at)
    return info


def reap_terminal_workers(conn: sqlite3.Connection, *, signal_fn=None) -> list[str]:
    """End host-local workers that outlived their run (issue #111791) — a worker
    that called ``kanban_complete`` and then hung keeps its ``state.db`` sidecar
    fds open and no ``running``-only sweep can see it once ``tasks.worker_pid`` is
    cleared. Keys on the closed ``task_runs`` row's retained pid + spawn
    fingerprint: a legacy row (NULL fingerprint) or a recycled PID is never
    signalled; a pid that is simply gone just has its evidence cleared. A run
    that ended less than ``TERMINAL_WORKER_REAP_GRACE_SECONDS`` ago is left
    alone so a worker still finalising after its own transition is not killed.
    One row's failure (signal, /proc probe) is logged and skips only that row.
    Returns the task ids whose worker was terminated."""
    rows = conn.execute(
        "SELECT id, task_id, worker_pid, worker_started_at, claim_lock FROM task_runs "
        "WHERE ended_at IS NOT NULL AND ended_at <= ? "
        "AND worker_pid IS NOT NULL AND worker_started_at IS NOT NULL",
        (int(time.time()) - TERMINAL_WORKER_REAP_GRACE_SECONDS,),
    ).fetchall()
    host_prefix = _kb._host_prefix()
    reaped: list[str] = []
    for row in rows:
        try:
            _reap_terminal_worker_row(conn, row, host_prefix, signal_fn, reaped)
        except Exception:
            _kb._log.debug(
                "kanban dispatch: terminal worker reap failed for run %s (task %s)",
                row["id"], row["task_id"], exc_info=True,
            )
    return reaped


def _reap_terminal_worker_row(conn, row, host_prefix: str, signal_fn, reaped: list[str]) -> None:
    pid, fingerprint = int(row["worker_pid"]), row["worker_started_at"]
    if pid == os.getpid() or not str(row["claim_lock"] or "").startswith(host_prefix):
        return
    if fingerprint == UNVERIFIED_WORKER_FINGERPRINT and _kb._pid_alive(pid):
        return  # unproven identity: never signalled; its evidence is cleared once the pid is gone
    alive = _worker_alive(pid, fingerprint)
    termination = None
    if alive:
        termination = _terminate_reclaimed_worker(
            pid, row["claim_lock"], signal_fn=signal_fn, started_at=fingerprint)
        if not termination["terminated"]:
            return  # still alive: try again next tick
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND worker_pid = ? AND worker_started_at = ?",
            (row["id"], pid, fingerprint),
        )
        if alive:
            _kb._append_event(
                conn, row["task_id"], "terminal_worker_reaped",
                {"pid": pid, "worker_started_at": fingerprint, **termination}, run_id=row["id"],
            )
    if alive:
        reaped.append(row["task_id"])


def _worker_survived_termination(termination: dict) -> bool:
    """True when we tried to kill our own host-local worker and it is still alive.

    Reclaiming then would release the claim and spawn a second worker while the
    first still runs — the duplication loop. Only host-local workers we actually
    signalled count; a non-local lock or no-op attempt (no ``os.kill``) must fall
    through to the normal release path since we cannot manage that worker anyway.
    """
    return bool(
        termination.get("host_local")
        and (termination.get("termination_attempted") or termination.get("signal_refused"))
        and not termination.get("terminated")
    )


def _defer_reclaim_for_live_worker(
    conn: sqlite3.Connection,
    task_id: str,
    claim_lock: Optional[str],
    now: int,
    termination: dict,
    *,
    reason: str,
) -> None:
    """Hold a claim whose worker survived termination instead of releasing it.

    Extends ``claim_expires`` by ``RECLAIM_DEFER_GRACE_SECONDS`` so the task
    stays ``running`` (no duplicate spawn) and records ``reclaim_deferred``.
    The next tick retries the kill; not spawning a duplicate is what lets the
    throttled worker finally die.
    """
    grace = now + _kb.RECLAIM_DEFER_GRACE_SECONDS
    with _kb.write_txn(conn):
        cur = conn.execute(
            "UPDATE tasks SET claim_expires = ? "
            "WHERE id = ? AND status = 'running' AND claim_lock IS ?",
            (grace, task_id, claim_lock),
        )
        if cur.rowcount != 1:
            return
        run_id = _kb._current_run_id(conn, task_id)
        if run_id is not None:
            conn.execute("UPDATE task_runs SET claim_expires = ? WHERE id = ?", (grace, run_id))
        payload = {"reason": reason, "claim_lock": claim_lock, "claim_expires_now": grace}
        payload.update(termination)
        _kb._append_event(conn, task_id, "reclaim_deferred", payload, run_id=run_id)


def heartbeat_worker(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    note: Optional[str] = None,
    expected_run_id: Optional[int] = None,
) -> bool:
    """Record a ``heartbeat`` event + touch ``last_heartbeat_at``.

    Liveness signal orthogonal to the PID check: a worker whose forked child
    (train loop, crawl) is stuck can still have a live Python process.
    Returns False if the task is not running or its claim expired.
    """
    now = int(time.time())
    with _kb.write_txn(conn):
        sql = "UPDATE tasks SET last_heartbeat_at = ? WHERE id = ? AND status = 'running'"
        params: tuple = (now, task_id)
        if expected_run_id is not None:
            sql += " AND current_run_id = ?"
            params += (int(expected_run_id),)
        cur = conn.execute(sql, params)
        if cur.rowcount != 1:
            return False
        run_id = (
            int(expected_run_id)
            if expected_run_id is not None
            else _kb._current_run_id(conn, task_id)
        )
        if run_id is not None:
            conn.execute("UPDATE task_runs SET last_heartbeat_at = ? WHERE id = ?", (now, run_id))
        _kb._append_event(
            conn, task_id, "heartbeat",
            {"note": note} if note else None,
            run_id=run_id,
        )
    return True


def enforce_max_runtime(conn: sqlite3.Connection, *, signal_fn=None) -> list[str]:
    """Terminate workers whose per-task ``max_runtime_seconds`` has elapsed.

    SIGTERM, short grace, then SIGKILL. Emits ``timed_out`` and restores the
    task's source phase so the next tick re-spawns the same kind of worker —
    unless the circuit breaker already gave up, leaving it blocked. Host-local
    only (same reasoning as ``detect_crashed_workers``). ``signal_fn`` is a test hook.
    """
    timed_out: list[str] = []
    now = int(time.time())
    host_prefix = _kb._host_prefix()

    rows = conn.execute(
        "SELECT t.id, t.worker_pid, t.worker_started_at, "
        "       COALESCE(r.started_at, t.started_at) AS active_started_at, "
        "       t.max_runtime_seconds, t.claim_lock "
        "FROM tasks t "
        "LEFT JOIN task_runs r ON r.id = t.current_run_id "
        "WHERE t.status = 'running' AND t.max_runtime_seconds IS NOT NULL "
        "  AND COALESCE(r.started_at, t.started_at) IS NOT NULL "
        "  AND t.worker_pid IS NOT NULL"
    ).fetchall()
    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked, owner_reclaim_blocked_after_kill
    for row in rows:
        if owner_reclaim_blocked(conn, row["id"]):
            continue
        lock = row["claim_lock"] or ""
        if not lock.startswith(host_prefix):
            continue
        # Runtime is per attempt: ``tasks.started_at`` records the FIRST start,
        # so retries must be measured from the active task_runs row.
        elapsed = now - (_kb._to_epoch(row["active_started_at"]) or now)  # unreadable clock: never kill
        limit = int(row["max_runtime_seconds"])
        if elapsed < limit:
            continue

        pid = int(row["worker_pid"])
        tid = row["id"]
        started_at = _kb._row_get(row, "worker_started_at")
        if started_at == UNVERIFIED_WORKER_FINGERPRINT and _kb._pid_alive(pid):
            # Fingerprint capture failed at spawn: we cannot prove this live PID is our worker, so
            # it is neither signalled nor released beside (duplicate). It is reclaimed once it exits.
            _kb._log.warning("kanban: task %s worker pid %s exceeded max runtime but has no verified "
                             "identity; not signalled", tid, pid)
            continue
        # SIGTERM then SIGKILL after 5 s grace; workers wanting a cleaner
        # shutdown install their own SIGTERM handler. A recycled PID (fingerprint
        # mismatch) is never signalled: the worker is already gone.
        killed = False
        kill = _kill_fn(signal_fn)
        if kill is not None and not (_kb._pid_alive(pid) and _pid_recycled(pid, started_at)):
            with contextlib.suppress(ProcessLookupError, OSError):
                kill(pid, signal.SIGTERM)
            # Short polling wait — no time.sleep on the write txn.
            _poll_worker_exit(pid, started_at)
            if _worker_alive(pid, started_at):
                killed = _sigkill(kill, pid)

        error = f"elapsed {int(elapsed)}s > limit {limit}s"
        with _kb.write_txn(conn):
            # Again under the write lock, after the kill wait: an interpreter that bound
            # meanwhile is invisible to the pid/claim CAS below. Host-local by the filter above.
            if owner_reclaim_blocked_after_kill(conn, tid, signalled=True):
                continue
            retry_status = _kb._retry_status_for_run(conn, tid)
            cur = conn.execute(
                "UPDATE tasks SET status = ?, claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
                "last_heartbeat_at = NULL "
                "WHERE id = ? AND status = 'running' "
                "  AND worker_pid = ? AND claim_lock IS ?",
                (retry_status, tid, pid, row["claim_lock"]),
            )
            if cur.rowcount == 1:
                payload = {
                    "pid": pid,
                    "elapsed_seconds": int(elapsed),
                    "limit_seconds": limit,
                    "sigkill": killed,
                    "retry_status": retry_status,
                }
                run_id = _kb._end_run(
                    conn, tid, outcome="timed_out", status="timed_out",
                    error=error, metadata=payload,
                )
                _kb._append_event(conn, tid, "timed_out", payload, run_id=run_id)
                timed_out.append(tid)
        # Outside the write_txn above because ``_record_task_failure`` opens its
        # own. If the breaker trips this flips the task to ``blocked`` and emits
        # ``gave_up`` on top of the ``timed_out`` already emitted.
        if cur.rowcount == 1:
            _record_task_failure(
                conn, tid,
                error=error,
                outcome="timed_out",
                release_claim=False,
                end_run=False,
                event_payload_extra={"pid": pid, "sigkill": killed, "retry_status": retry_status},
            )
    return timed_out


# A running task with no heartbeat for this long is inactive regardless of
# ``dispatch_stale_timeout_seconds`` (spec: ">4h started + no commits in 1h").
_STALE_HEARTBEAT_GAP_SECONDS = 3600


def detect_stale_running(
    conn: sqlite3.Connection,
    *,
    stale_timeout_seconds: int = 0,
    signal_fn=None,
) -> list[str]:
    """Reclaim ``running`` tasks with no heartbeat progress; returns their ids.

    Stale = running longer than ``stale_timeout_seconds`` (active run's
    ``started_at``, else ``tasks.started_at``) AND ``last_heartbeat_at`` NULL or
    older than ``_STALE_HEARTBEAT_GAP_SECONDS``. Task returns to its source
    phase, run closes ``outcome='stale'``, a live host-local worker is killed.
    ``0`` disables the check; ``signal_fn`` is a test hook. Deliberately NOT
    counted via ``_record_task_failure``: an absent heartbeat is not a worker
    failure, and counting it would let long-running tasks trip the breaker.
    """
    if stale_timeout_seconds <= 0:
        return []

    now = int(time.time())
    reclaimed: list[str] = []

    rows = conn.execute(
        "SELECT t.id, t.worker_pid, t.worker_started_at, t.last_heartbeat_at, t.claim_lock, "
        "       COALESCE(r.started_at, t.started_at) AS active_started_at "
        "FROM tasks t "
        "LEFT JOIN task_runs r ON r.id = t.current_run_id "
        "WHERE t.status = 'running'"
    ).fetchall()

    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked, owner_reclaim_blocked_after_kill
    for row in rows:
        if owner_reclaim_blocked(conn, row["id"]):
            continue
        if row["active_started_at"] is None:
            continue
        elapsed = now - (_kb._to_epoch(row["active_started_at"]) or now)  # unreadable clock: never reclaim
        if elapsed < stale_timeout_seconds:
            continue

        last_hb = _kb._to_epoch(row["last_heartbeat_at"])
        hb_age = (now - last_hb) if last_hb is not None else None
        if hb_age is not None and hb_age < _STALE_HEARTBEAT_GAP_SECONDS:
            continue

        pid = row["worker_pid"]
        tid = row["id"]
        lock = row["claim_lock"] or ""

        termination = _kb._terminate_reclaimed_worker(
            pid, lock, signal_fn=signal_fn, started_at=_kb._row_get(row, "worker_started_at"))

        # Never release a claim while our own worker is still alive: that would
        # spawn a duplicate beside it. Hold the claim and retry next tick.
        if _worker_survived_termination(termination):
            _defer_reclaim_for_live_worker(
                conn, tid, lock, now, termination,
                reason="heartbeat_stale_worker_alive",
            )
            continue

        with _kb.write_txn(conn):
            # Again under the write lock, after the termination wait (see enforce_max_runtime).
            if owner_reclaim_blocked_after_kill(conn, tid, signalled=bool(termination.get("termination_attempted"))):
                continue
            retry_status = _kb._retry_status_for_run(conn, tid)
            cur = conn.execute(
                "UPDATE tasks SET status = ?, claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
                "last_heartbeat_at = NULL "
                "WHERE id = ? AND status = 'running' "
                "  AND claim_lock IS ?",
                (retry_status, tid, row["claim_lock"]),
            )
            if cur.rowcount != 1:
                continue

            payload = {
                "elapsed_seconds": int(elapsed),
                "last_heartbeat_at": _kb._opt_int(last_hb),
                "heartbeat_age_seconds": _kb._opt_int(hb_age),
                "timeout_seconds": stale_timeout_seconds,
                "pid": int(pid) if pid else None,
                "retry_status": retry_status,
            }
            payload.update(termination)

            run_id = _kb._end_run(
                conn, tid,
                outcome="stale", status="stale",
                error=(
                    f"no heartbeat for {int(hb_age)}s "
                    if hb_age is not None
                    else "no heartbeat ever"
                ) + f" after {int(elapsed)}s running",
                metadata=payload,
            )
            _kb._append_event(conn, tid, "stale", payload, run_id=run_id)
            reclaimed.append(tid)

    return reclaimed


def reconcile_orphaned_running(conn: sqlite3.Connection) -> list[str]:
    """Requeue ``running`` cards with broken claim bookkeeping; returns their ids.

    A task ``running`` with NULL ``claim_lock``/``claim_expires`` (crash
    mid-claim, manual SQL, DB restore) is a zombie forever: ``release_stale_claims``
    needs ``claim_expires``, ``detect_crashed_workers`` needs a host-local lock +
    pid, ``detect_stale_running`` is off by default. Orphans go back to ``ready``
    with a comment, leaked run closed, ``reconciled`` event; a row with a live
    host-local PID is deferred so no duplicate spawns beside it.
    """
    now = int(time.time())
    reconciled: list[str] = []
    rows = conn.execute(
        "SELECT id, claim_lock, claim_expires, worker_pid, worker_started_at FROM tasks "
        "WHERE status = 'running' "
        "  AND (claim_lock IS NULL OR claim_expires IS NULL)"
    ).fetchall()
    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked
    for row in rows:
        if owner_reclaim_blocked(conn, row["id"]):
            continue
        tid = row["id"]
        pid = row["worker_pid"]
        if pid and _worker_alive(pid, _kb._row_get(row, "worker_started_at")):
            # Never requeue beside a live process. Retry next tick.
            _kb._log.debug(
                "kanban reconcile: task %s has broken claim bookkeeping but "
                "pid %s is alive on this host — deferring", tid, pid,
            )
            continue
        with _kb.write_txn(conn):
            if owner_reclaim_blocked(conn, tid):
                continue
            cur = conn.execute(
                "UPDATE tasks SET status = 'ready', claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
                "last_heartbeat_at = NULL "
                "WHERE id = ? AND status = 'running' "
                "  AND claim_lock IS ? AND claim_expires IS ?",
                (tid, row["claim_lock"], row["claim_expires"]),
            )
            if cur.rowcount != 1:
                continue
            payload = {
                "reason": "orphaned_running",
                "claim_lock": row["claim_lock"],
                "claim_expires": _kb._to_epoch(row["claim_expires"]),
                "worker_pid": int(pid) if pid else None,
                "now": now,
            }
            run_id = _kb._end_run(
                conn, tid,
                outcome="reclaimed", status="reclaimed",
                error="orphaned running card (broken claim bookkeeping)",
                metadata=payload,
            )
            _kb._insert_comment(
                conn, tid, "dispatcher",
                "reconciliation: card was 'running' with no valid claim "
                "(dead/gone worker) — requeued to ready",
                now,
            )
            _kb._append_event(conn, tid, "reconciled", payload, run_id=run_id)
            reconciled.append(tid)
        _kb._log.info(
            "kanban reconcile: requeued orphaned running task %s "
            "(claim_lock=%r, worker_pid=%r)", tid, row["claim_lock"], pid,
        )
    return reconciled


def reconcile_invalid_status(conn: sqlite3.Connection) -> list[str]:
    """Repair cards whose ``status`` is not a value the dispatcher understands.

    Every status-filtered query in the dispatcher matches a literal
    (``WHERE status = 'running'`` for the crash sweep and the per-profile
    spawn cap, ``WHERE status = 'ready'`` for dispatch). A card parked on a
    status outside the workflow (``in_progress``, ``cancelled``, ``pending``,
    ``completed``) is therefore invisible to ALL of them: it cannot be
    dispatched, cannot be completed (the transition guard requires a known
    source status), and cannot be reclaimed. It is a permanent orphan that
    only a raw ``SELECT`` can find.

    The write paths all validate (``create_task`` checks
    ``VALID_INITIAL_STATUSES``; the dashboard plugin whitelists status verbs
    before writing), so the value got here from outside every validated path
    — direct SQL, a restore from an older DB, or a tool that predates the
    workflow. The repair is therefore a BACKSTOP, not the primary fix: it
    exists so such a card self-heals instead of haunting the board forever.

    Disposition, in order of preference:

    * A card with a **completed** run is finished work → ``done``.
    * A card with a **live** run and a live worker on this host is left
      alone (never flip a card out from under a running worker) and retried
      next tick.
    * A card with an **ended** run (any outcome) whose run was not a
      completion is re-queued to ``ready`` so the dispatcher can pick it up.
    * A card with **no run at all** → ``blocked`` with a comment. There is no
      evidence of work in flight and no owner to infer a disposition from;
      auto-completing it would invent one, and auto-requeueing it would put a
      card nobody wrote into the spawn path.

    The card is moved to a status the dispatcher understands, so the
    ``in_progress`` value stops hiding it from every view.
    """
    now = int(time.time())
    valid = set(_kb.VALID_STATUSES)
    placeholders = ",".join("?" for _ in valid)
    # Guard the query itself: never build an IN list from an empty set.
    if not valid:
        return []
    rows = conn.execute(
        f"SELECT id, status, assignee, current_run_id, worker_pid, "
        f"       worker_started_at, completed_at "
        f"FROM tasks WHERE status NOT IN ({placeholders})",
        tuple(sorted(valid)),
    ).fetchall()
    repaired: list[str] = []
    for row in rows:
        tid = row["id"]
        bad_status = row["status"]
        # A worker on this host that is still alive owns the card, whatever
        # its status says. Flipping it would race the live worker.
        pid = row["worker_pid"]
        if pid and _worker_alive(pid, _kb._row_get(row, "worker_started_at")):
            _kb._log.debug(
                "kanban reconcile: task %s has invalid status %r but pid %s is "
                "alive on this host — deferring", tid, bad_status, pid,
            )
            continue
        # Same protection the orphan sweep uses: an attempt whose effects may
        # still be in flight owns the card until it is provably over.
        from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked
        if owner_reclaim_blocked(conn, tid):
            continue
        with _kb.write_txn(conn):
            # Re-read under the write lock: the status may have been fixed by
            # an operator between the SELECT and this transaction.
            current = conn.execute(
                "SELECT status, current_run_id, worker_pid, worker_started_at, "
                "       completed_at FROM tasks WHERE id = ?",
                (tid,),
            ).fetchone()
            if current is None or current["status"] in valid:
                continue
            if owner_reclaim_blocked(conn, tid):
                continue
            bad_status = current["status"]
            run_row = None
            if current["current_run_id"]:
                run_row = conn.execute(
                    "SELECT id, outcome, ended_at FROM task_runs WHERE id = ?",
                    (current["current_run_id"],),
                ).fetchone()
            if run_row is None:
                # No run row for current_run_id — fall back to the latest run
                # so a card whose run was closed out-of-band still gets a
                # defensible disposition.
                run_row = conn.execute(
                    "SELECT id, outcome, ended_at FROM task_runs "
                    "WHERE task_id = ? ORDER BY COALESCE(ended_at, started_at, 0) DESC, id DESC "
                    "LIMIT 1",
                    (tid,),
                ).fetchone()
            outcome = (run_row["outcome"] if run_row else None) or ""
            if outcome == "completed":
                target = "done"
                note = (
                    "reconciliation: card had invalid status "
                    f"{bad_status!r} but its last run completed — marked done"
                )
            elif run_row is not None:
                # A run exists and did not complete → the work is unfinished,
                # so it goes back into the dispatch path.
                target = "ready"
                note = (
                    f"reconciliation: card had invalid status {bad_status!r} — "
                    "requeued to ready so the dispatcher can act on it"
                )
            else:
                # No run at all: no evidence of work, no owner to infer from.
                # Block rather than invent a disposition.
                target = "blocked"
                note = (
                    f"reconciliation: card had invalid status {bad_status!r} and "
                    "no run history — blocked for operator triage"
                )
            # ``ready`` must not be granted while a parent is unfinished, or
            # the dispatcher spawns a child whose upstream work has not
            # completed.
            if target == "ready" and not _kb._parents_satisfied(conn, tid):
                target = "todo"
                note = (
                    f"reconciliation: card had invalid status {bad_status!r} — "
                    "moved to todo (parents not satisfied)"
                )
            payload = {
                "reason": "invalid_status",
                "invalid_status": bad_status,
                "target_status": target,
                "run_outcome": outcome or None,
                "now": now,
            }
            # Close a leaked open run before the status flip so the invariant
            # ``current_run_id IS NULL <=> run row terminal`` holds.
            _kb._reclaim_dangling_run(
                conn, tid, statuses=(bad_status,), now=now,
                note=f"invalid status {bad_status!r} repaired",
            )
            cur = conn.execute(
                "UPDATE tasks SET status = ?, claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL "
                "WHERE id = ? AND status = ?",
                (target, tid, bad_status),
            )
            if cur.rowcount != 1:
                continue
            run_id = None
            if current["current_run_id"]:
                run_id = _kb._end_run(
                    conn, tid,
                    outcome="reclaimed", status="reclaimed",
                    error=f"invalid status {bad_status!r} repaired",
                    metadata=payload,
                )
            _kb._insert_comment(conn, tid, "dispatcher", note, now)
            _kb._append_event(conn, tid, "reconciled", payload, run_id=run_id)
            repaired.append(tid)
        _kb._log.info(
            "kanban reconcile: repaired task %s with invalid status %r -> %r",
            tid, bad_status, target,
        )
    return repaired


def _error_fingerprint(error_text: str) -> str:
    """Normalize an error message (strip PIDs, timestamps) so same-root-cause errors group."""
    fp = re.sub(r'\bpid \d+\b', 'pid N', error_text[:80])
    fp = re.sub(r'\b\d{10,}\b', '<TS>', fp)
    return fp.lower().strip()


# ~96% of "clean exit without a terminal tool call" tasks complete on a later
# run, so a protocol violation gets a bounded retry before the breaker trips.
# The budget is a violation-only STREAK (``_protocol_violation_streak``),
# independent of ``consecutive_failures``: other failure kinds neither consume
# nor extend it. Per-task ``max_retries`` overrides it.
_PROTOCOL_VIOLATION_FAILURE_LIMIT = 3

# Closed runs to walk when counting the streak; it trips at a handful anyway.
_PROTOCOL_VIOLATION_SCAN_LIMIT = 50

# A quota wall is NOT the worker's fault, so a rate-limited requeue does not
# charge ``consecutive_failures`` (see ``_record_task_failure``). That made the
# requeue path UNBOUNDED: a card parked behind a quota wall was released to
# ``ready`` forever and re-dispatched on every cooldown expiry, each attempt
# reloading the full card + repo context into the assignee's profile. Observed:
# t_911cf02a — 95 attempts (76 rate_limited), ``consecutive_failures`` still 1,
# ~5.8M input tokens burned in the default profile over 3 days.
#
# The fix is a BOUNDED rate-limit streak, deliberately separate from both
# ``consecutive_failures`` and the protocol-violation budget: a quota wall says
# nothing about the card's quality, but an UNBOUNDED retry against the same
# wall says the card can never be completed by retrying.
#
# The streak counts CONSECUTIVE rate-limited requeues only. Any other closed
# run (a success, a crash, a protocol violation) breaks it, so a card that
# genuinely recovers resets its budget instead of carrying the old count
# forward forever. That is the same shape as ``_protocol_violation_streak``.
#
# The budget no longer ENDS the card. It used to: after this many consecutive
# rate-limited requeues the breaker tripped, the card was flipped to
# ``blocked`` + ``gave_up``, and every one of those cards fired a per-card
# notification. Measured 2026-11-29 17:00-20:10Z (t_aa941a8e): a single
# MiniMax quota wall produced 375 ``gave_up`` events on the homelab board in
# two hours, and homelab alone carries 264 notification subscriptions -- so
# 264 DMs into Bryan's chat for ONE provider outage. A quota wall is not the
# card's failure and it is not terminal: the provider resets. So the budget is
# now the length of the PARK, not a trip to give-up (see
# ``_park_rate_limited``).
#
# Configurable via ``kanban.rate_limit_retry_limit`` (or the
# ``HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT`` env override); ``0`` disables the
# park entirely (cards retry on every cooldown expiry, the historical
# unbounded behaviour).
DEFAULT_RATE_LIMIT_RETRY_LIMIT = 5

# Closed runs to walk when counting the rate-limit streak.
_RATE_LIMIT_SCAN_LIMIT = 50


def _resolve_rate_limit_retry_limit() -> int:
    """``kanban.rate_limit_retry_limit`` / ``HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT``.

    The number of consecutive rate-limited requeues a card tolerates before it
    is PARKED (not given up) for a longer, provider-aware cooldown. Config
    wins over env; env wins over the default. A read failure falls back to the
    default rather than parking or un-parking on a guess.
    """
    env_value = _kb._env_int("HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT", DEFAULT_RATE_LIMIT_RETRY_LIMIT)
    try:
        from hermes_cli.config_effective import load_user_config_effective
        cfg = load_user_config_effective(fail_closed=True) or {}
    except Exception as exc:
        _kb._log.warning(
            "kanban: could not read kanban.rate_limit_retry_limit (%s: %s) — using the default (%d)",
            type(exc).__name__, exc, env_value,
        )
        return env_value
    kanban_cfg = cfg.get("kanban") if isinstance(cfg, dict) else None
    if not isinstance(kanban_cfg, Mapping) or "rate_limit_retry_limit" not in kanban_cfg:
        return env_value
    raw = kanban_cfg["rate_limit_retry_limit"]
    if raw is None:
        return env_value
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        _kb._log.warning(
            "kanban: kanban.rate_limit_retry_limit=%r is not an integer — using the default (%d)",
            raw, env_value,
        )
        return env_value


def _rate_limit_streak(conn: sqlite3.Connection, task_id: str) -> int:
    """Count the task's trailing run of consecutive rate-limited requeues.

    Walks closed runs newest-first. ``rate_limited`` runs extend the streak;
    ANY other closed run breaks it (a success, a crash, a protocol violation
    — all mean the worker got past the quota wall at least once). This is the
    rate-limit analogue of ``_protocol_violation_streak``, and it exists so
    the rate-limit requeue path has a bounded budget of its own.
    """
    streak = 0
    rows = conn.execute(
        "SELECT outcome FROM task_runs "
        "WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY id DESC LIMIT ?",
        (task_id, _RATE_LIMIT_SCAN_LIMIT),
    ).fetchall()
    for row in rows:
        if (row["outcome"] or "") == "rate_limited":
            streak += 1
            continue
        break
    return streak


# ---------------------------------------------------------------------------
# Provider-aware park duration
# ---------------------------------------------------------------------------
#
# A quota wall names its own recovery time: MiniMax answers a 429 with
# "Token Plan usage limit reached (2056) ... Limit resets at 00:00", and other
# providers say the same thing in their own words. Parking every card for a
# fixed guess either wastes the window (probe too late) or burns the budget
# (probe too early, straight back into the wall).
#
# So the park duration is DERIVED from the provider's stated reset when the
# error text carries one, and falls back to a bounded default when it does
# not. Either way the park is BOUNDED: a card parked behind a quota wall must
# be able to come back on its own, which is the other half of this fix
# (t_3d00480e parks cards FOREVER on stale quota text; the two together define
# "park with a bounded, provider-aware cooldown").

# "Limit resets at 00:00", "resets at 15:30", "resets at 7:05 PM", "reset at
# 00:00:00". The clock time is what matters; the surrounding prose varies.
_QUOTA_RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?"
    r"(?P<clock>\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)",
    re.IGNORECASE,
)

# A reset stated as a RELATIVE time ("resets in 42 minutes", "try again in 2h").
_QUOTA_RESET_RELATIVE_RE = re.compile(
    r"resets?\s+(?:in|after)\s+"
    r"(?P<hours>\d+)\s*(?:h|hr|hours?)\b"
    r"(?:\s*(?:and\s*)?(?P<minutes>\d+)\s*(?:m|min|mins|minutes?)\b)?"
    r"|"
    r"resets?\s+(?:in|after)\s+(?P<minutes_only>\d+)\s*(?:m|min|mins|minutes?)\b",
    re.IGNORECASE,
)

# How far ahead of the stated reset a card may be re-probed. A little slack so
# the provider's own clock skew (and our own tick granularity) does not send us
# back into a wall that has not lifted yet.
_QUOTA_RESET_SLACK_SECONDS = 60

# Upper bound on a derived reset. A provider that says "resets at 23:59" when
# the wall hit at 00:01 means "tomorrow" — 24h is the longest sensible park.
# A provider naming a reset a week out is mis-parsing, not scheduling.
_QUOTA_MAX_PARK_SECONDS = 24 * 3600

# Lower bound: never park for less than the ordinary rate-limit cooldown, or
# the "bounded park" degenerates into a hot retry against the same wall.
_QUOTA_MIN_PARK_SECONDS = 60


def _parse_quota_reset_seconds(error_text: str, *, now: Optional[float] = None) -> Optional[int]:
    """Seconds until the provider's stated quota reset, or None if it states none.

    Understands the two shapes providers actually use:

    * a CLOCK time — "Limit resets at 00:00", "resets at 3:30 PM" — which is
      resolved against the CURRENT day, rolling to tomorrow when the clock time
      has already passed today;
    * a RELATIVE time — "resets in 42 minutes", "try again in 2 hours" —
      which is used directly.

    Returns None when the text carries no usable reset time, so the caller can
    fall back to its bounded default. Never returns a non-positive value: a
    reset time that has just passed still means "the next one", so the clock
    shape rolls forward a day.
    """
    if not error_text:
        return None
    now = time.time() if now is None else now

    rel = _QUOTA_RESET_RELATIVE_RE.search(error_text)
    if rel:
        hours = int(rel.group("hours") or 0)
        minutes = int(rel.group("minutes") or rel.group("minutes_only") or 0)
        seconds = hours * 3600 + minutes * 60
        if seconds > 0:
            return min(seconds + _QUOTA_RESET_SLACK_SECONDS, _QUOTA_MAX_PARK_SECONDS)

    clock = _QUOTA_RESET_RE.search(error_text)
    if not clock:
        return None
    raw = clock.group("clock").strip().lower()
    meridiem = ""
    for marker in ("am", "pm"):
        if re.search(rf"\b{marker}\b", raw):
            meridiem = marker
            break
    raw = re.sub(r"\s*[ap]\.?m\.?\s*$", "", raw).strip()
    parts = raw.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        second = int(parts[2]) if len(parts) > 2 else 0
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0

    local = time.localtime(now)
    midnight = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
    target = midnight + hour * 3600 + minute * 60 + second
    # A reset time already past today means the NEXT one — the provider names
    # the boundary the quota lifts at, and it has not lifted yet.
    if target <= now:
        target += 24 * 3600
    seconds = int(target - now) + _QUOTA_RESET_SLACK_SECONDS
    return min(max(seconds, _QUOTA_MIN_PARK_SECONDS), _QUOTA_MAX_PARK_SECONDS)


def _park_seconds_for_quota(error_text: str, *, now: Optional[float] = None) -> int:
    """How long to park a card behind a quota wall: the provider's own reset if
    it names one, else a bounded default.

    The default is deliberately generous (one hour) because the whole point is
    that the wall is a PROVIDER event, not a card event: cards parked for an
    hour behind a wall that lifts in ten minutes cost nothing (they are parked,
    not failed), while cards parked for five minutes against a wall that says
    "resets at midnight" burn a worker slot and a full card context reload
    every five minutes for hours.
    """
    derived = _parse_quota_reset_seconds(error_text, now=now)
    if derived is not None:
        return derived
    return _kb._env_int(
        "HERMES_KANBAN_QUOTA_PARK_SECONDS", DEFAULT_QUOTA_PARK_SECONDS,
    )


DEFAULT_QUOTA_PARK_SECONDS = 3600  # 1 hour


def _quota_park_deadline(conn: sqlite3.Connection, task_id: str) -> Optional[int]:
    """The card's quota-park deadline (epoch seconds), or None if it is not parked.

    Read from the metadata of the card's most recent ``rate_limited`` run —
    that run is already the card's authoritative record of "the last thing that
    happened was a quota wall", and the park deadline was stamped onto it when
    the card was parked. Reading it from there means the park needs no schema
    change and cannot drift from the run that caused it.

    A card whose most recent rate-limited run predates the park (a NEWER run
    of any other outcome happened since) is not parked: the park was consumed
    by that run.
    """
    row = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    meta = _kb._json_dict(row["metadata"])
    raw = meta.get("quota_parked_until")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _guard_bound_deadline(
    conn: sqlite3.Connection, task_id: str, guard_reason: str
) -> Optional[int]:
    """The epoch deadline that bounds a card's current respawn-guard reason.

    Two guard reasons are bounded by a wall-clock deadline, and that deadline is
    part of the card's state: if it changes, the card's situation has changed
    and the ``respawn_guarded`` row should be re-emitted.

    - ``quota_parked`` — the provider's own stated reset time, carried on the
      card's most recent ``rate_limited`` run.
    - ``quota_cooldown`` — the quota-text cooldown anchored on the latest ended
      run, i.e. that run's ``ended_at`` plus the quota-block window.

    Every other reason (``blocker_auth``, ``rate_limit_cooldown``,
    ``recent_success``, ``active_pr``) is bounded by a policy constant rather
    than by a per-card deadline, so it returns ``None`` and the row is emitted
    once per reason.

    Returns ``None`` when the deadline cannot be determined — the caller then
    treats the reason as unbounded, which is the safe direction (emit once).
    """
    if guard_reason == "quota_parked":
        return _quota_park_deadline(conn, task_id)
    if guard_reason == "quota_cooldown":
        row = conn.execute(
            "SELECT ended_at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
            "ORDER BY ended_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None or row["ended_at"] is None:
            return None
        quota_block = _kb._resolve_quota_block_seconds()
        if quota_block <= 0:
            return None
        return int(row["ended_at"]) + quota_block
    return None


def _clear_quota_park_deadline(conn: sqlite3.Connection, task_id: str) -> None:
    """Consume a card's quota-park deadline once it has elapsed.

    Removes the stamp from the run metadata so the card is free to be
    dispatched. If the wall is still up, the next rate-limited requeue grows
    the streak and parks the card again with a FRESH deadline computed from
    the new error text — so a provider that keeps extending its reset time
    keeps the card parked longer, and a provider that recovers lets it through.
    """
    row = conn.execute(
        "SELECT id, metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    meta = dict(_kb._json_dict(row["metadata"]))
    if "quota_parked_until" not in meta:
        return
    meta.pop("quota_parked_until", None)
    meta.pop("quota_park_seconds", None)
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET metadata = ? WHERE id = ?",
            (json.dumps(meta), int(row["id"])),
        )


def _protocol_violation_streak(conn: sqlite3.Connection, task_id: str) -> int:
    """Count the task's trailing run of clean-exit protocol violations.

    Walks closed runs newest-first (including the one ``detect_crashed_workers``
    just closed). ``rate_limited`` runs are neutral and skipped (a quota wall
    says nothing about the task); any other closed run breaks the streak, so
    the budget counts ONLY protocol violations. Violations are recognized by the
    ``protocol_violation`` run-metadata marker, with the error text as fallback
    for runs recorded before the marker existed.
    """
    streak = 0
    rows = conn.execute(
        "SELECT outcome, error, metadata FROM task_runs "
        "WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY id DESC LIMIT ?",
        (task_id, _PROTOCOL_VIOLATION_SCAN_LIMIT),
    ).fetchall()
    for row in rows:
        outcome = row["outcome"] or ""
        if outcome == "rate_limited":
            continue
        head = (row["error"] or "").partition(WORKER_OUTPUT_SEP)[0]  # never the worker's own words
        if outcome == "crashed" and (
                _kb._json_dict(row["metadata"]).get("protocol_violation") or "protocol violation" in head):
            streak += 1
            continue
        break
    return streak


WORKER_OUTPUT_SEP = " Worker's last output: "  # dead-worker error text: our words, then the worker's
# A worker whose turn COMPLETED and then failed only to get its persistence
# receipt confirmed in time. The work was done; only the acknowledgement was
# missing, and the write may well have landed. Counting this against the card's
# failure budget spent the whole budget on identical infrastructure stalls and
# gave up cards whose premise was fine (t_c3e25704).
_PERSISTENCE_TIMEOUT_MARKERS = (
    "worker_receipt_timeout",
    "session_persistence_failed",
)


def _is_persistence_timeout_crash(error_text: str) -> bool:
    """True when a crash is a lost persistence receipt rather than lost work.

    The worker's own last output is appended to the error text after
    ``WORKER_OUTPUT_SEP``, so the cause is visible there. Both markers are
    checked because the receipt timeout surfaces as ``worker_receipt_timeout``
    and the turn-level stamp is ``session_persistence_failed``.
    """
    text = (error_text or "").lower()
    return any(marker in text for marker in _PERSISTENCE_TIMEOUT_MARKERS)


def _auth_text_in_dispatcher_preamble(error_text: str) -> bool:
    """True when the auth diagnosis lives in the dispatcher's own words.

    A dead worker's persisted error has two halves: the dispatcher's preamble
    (our diagnosis of the failure) and, after ``WORKER_OUTPUT_SEP``, the
    worker's own captured stdout. Only the preamble is a diagnosis — the
    captured stdout is context, and may innocently contain a command like
    ``claude auth status`` (#117097).

    So the auth text counts as a real diagnosis when it appears in the
    preamble, or in BOTH halves (meaning our preamble named it too). When the
    text sits only in the worker's output half, it is context.
    """
    text = error_text or ""
    if not _RESPAWN_AUTH_RE.search(text):
        return False
    if WORKER_OUTPUT_SEP not in text:
        # No worker-output section at all — the whole string is our preamble.
        return True
    preamble, _, _worker_output = text.partition(WORKER_OUTPUT_SEP)
    if _RESPAWN_AUTH_RE.search(preamble):
        return True
    # Present only in the worker half → context, unless it also matched above.
    return False


_PROTOCOL_VIOLATION_ERROR = (
    # Worker subprocess returned 0 but its task is still ``running`` in the DB — it exited without calling
    # ``kanban_complete`` / ``kanban_block`` / ``kanban_request_review``. Overwhelmingly the work itself succeeded and only the
    # paperwork was skipped, so a retry usually completes; the corrective sentence below is surfaced to the
    # retry worker via the prior-attempt error in ``build_worker_context`` (guidance approach from #61817).
    # Keep this short: ``_record_task_failure`` caps the stored error at 500 chars and the worker's own
    # last output (``_worker_final_output``, up to 400 chars) is appended after it — a longer preamble
    # truncates away the worker's explanation, which is the part the board and the retry worker need.
    "worker exited cleanly (rc=0) without kanban_complete, kanban_block "
    "or kanban_request_review — protocol violation. "
    "If the prior run already did the work, verify it and "
    "report it via kanban_complete (or kanban_request_review); "
    "a run without a terminal kanban call counts as failed no "
    "matter what it did."
)


# Rich panel/rule chrome around the rendered response, and the CLI's own preamble lines.
_LOG_CHROME = re.compile(r"[─━═╭╮╰╯│┃┌┐└┘]+|☤\s*Hermes")


def _exit_summary_marker() -> str:
    """The CLI exit-summary header (``cli_session_mixin.show_exit_summary``), in the active language."""
    from agent.i18n import t
    return t("cli.session.exit_resume_hint")


def _log_noise_prefixes() -> tuple[str, ...]:
    from agent.i18n import t
    return ("session_id:", "Query:", t("cli.chat.initializing_agent"))


def _slice_log_for_run(raw: str, run_id: int, run_ordinal: int = 0) -> str:
    """The part of the shared per-task log that belongs to one run alone.

    The log is append-mode and every run of the card writes into it, in order:
    a run's output, then that run's trailer. So the output of run N is the text
    between run N-1's trailer and run N's trailer.

    A run that died silently leaves NO trailer of its own, so the slice is the
    text after the previous run's trailer and before the NEXT run's trailer (or
    the end of the log). Anything the previous run wrote is therefore excluded --
    which is the whole point: without this, a silent run is quoted the previous
    run's last words as its own explanation.

    Stamped trailers carry their run id, so the boundary is found by identity.
    Legacy (unstamped) trailers carry none, but they were appended in run order,
    so the ``run_ordinal``-th trailer of the log belongs to the ``run_ordinal``-th
    run of the card. That is the best a legacy log allows, and it is exact as
    long as every run of the card reached its exit epilogue -- a run that did not
    is simply skipped by the ordinal, and the slice lands on the wrong run
    rather than on no run. Legacy logs are the ones this fix cannot fully rescue.

    A log with no trailer at all is returned unchanged: there is no boundary to
    slice on, and the whole log is the only diagnostic there is.
    """
    stamps = list(_EXIT_TRAILER_STAMPED_RE.finditer(raw))
    legacy = list(_EXIT_TRAILER_RE.finditer(raw))
    target = str(run_id)

    if stamps:
        # Stamped trailers: find this run's own by identity.
        for index, match in enumerate(stamps):
            if match.group(2) == target:
                end = match.start()
                start = stamps[index - 1].end() if index > 0 else 0
                return raw[start:end]
        # This run left no trailer of its own (a silent death): its slice runs
        # from the previous run's trailer up to the NEXT run's trailer, or the end.
        start = stamps[-1].end()
        return raw[start:]

    if legacy:
        # Legacy trailers: positional. Trailer i ends run i (run ordinal i).
        index = run_ordinal
        if 0 <= index < len(legacy):
            end = legacy[index].start()
            start = legacy[index - 1].end() if index > 0 else 0
            return raw[start:end]
        # The run has no trailer of its own: everything after the last trailer.
        return raw[legacy[-1].end():]
    return raw


def _worker_final_output(
    task_id: str, board: Optional[str] = None, *, run_id: Optional[int] = None,
    run_ordinal: int = 0,
) -> str:
    """Best-effort read of a dead worker's last printed text, for the board diagnostic.

    A ``chat -q`` worker's stdout/stderr are redirected to its per-task log
    (``_default_spawn``), so when it exits without a terminal board call the
    reason is usually sitting there: the model's own explanation of why it could
    not comply (#88603), or the rendered provider error (#46593). The reap used to
    discard it in favour of a canned message on every retry. Trims the CLI exit
    summary, rule lines and the ``session_id:`` trailer; returns "" (never raises)
    on a missing/empty log.

    ``board`` must come from the dispatching tick: ambient current-board resolution
    is wrong for every board but the one the dispatcher thread happens to call
    "current", so the log would silently not be found.

    ``run_id`` scopes the slice to THIS run: the log is shared by every run of the
    card, so a run that produced no output of its own would otherwise inherit the
    PREVIOUS run's last words and quote them as its own explanation (t_d0a68830
    runs 41248/41253).
    """
    try:
        raw = _kb.read_worker_log(task_id, tail_bytes=4000, board=board)
    except Exception:
        return ""
    if not raw:
        return ""
    # Slice BEFORE stripping: the trailer lines are the run boundaries.
    if run_id is not None:
        raw = _slice_log_for_run(raw, run_id, run_ordinal)
    raw = _EXIT_TRAILER_STAMPED_RE.sub("", raw)
    raw = _EXIT_TRAILER_RE.sub("", raw)
    cut = raw.rfind(_exit_summary_marker())
    if cut != -1:
        raw = raw[:cut]
    lines = []
    for ln in raw.splitlines():
        ln = _LOG_CHROME.sub("", ln).strip()
        if ln and not ln.startswith(_log_noise_prefixes()):
            lines.append(ln)
    return " ".join(lines)[-400:]


@dataclass
class _DeadWorker:
    """How ``detect_crashed_workers`` should book one dead worker."""

    kind: str
    code: Optional[int]
    error_text: str
    event_kind: str
    event_payload: dict
    protocol_violation: bool = False
    rate_limited: bool = False
    terminal_provider: bool = False
    """``KANBAN_TERMINAL_PROVIDER_EXIT_CODE``: the provider rejected the worker's
    credential/model — trips the breaker on this first occurrence."""

    @property
    def run_outcome(self) -> str:
        # A rate-limited requeue is recorded as ``rate_limited`` so board history
        # doesn't show a phantom crash for a quota wall.
        return "rate_limited" if self.rate_limited else "crashed"


def _classify_dead_worker(
    pid: int, claimer: Optional[str], exit_code=None, *, task_id: Optional[str] = None,
    board: Optional[str] = None, run_id: Optional[int] = None, runs_before: int = 0,
) -> _DeadWorker:
    """Map a dead worker's reaped exit status to its reclaim bookkeeping.

    A clean exit or a crash carries the worker's own last output (``worker_output``
    in the event payload, appended to the error text) so the board and the retry
    worker see WHY instead of a bare label; a rate-limited requeue does not need it.

    ``run_id`` is the run the dead pid belonged to. The per-task log is shared by every
    run of the card, so the trailer and the final output are matched against THIS run's
    identity -- otherwise a silent death inherits the previous run's exit code and
    output (t_d0a68830).

    ``runs_before`` is how many runs this card had BEFORE the dead one. It plays two
    roles: it is the run's ordinal (so a legacy, unstamped trailer can be matched by
    POSITION -- the only way a log without run ids can be sliced), and it decides
    whether an unstamped trailer can be trusted as this run's own at all (only on the
    card's first run is there exactly one plausible witness).
    """
    dead = _classify_dead_worker_exit(
        pid, claimer, exit_code, task_id=task_id, board=board, run_id=run_id,
        runs_before=runs_before,
    )
    if task_id and not dead.rate_limited:
        worker_output = _worker_final_output(
            task_id, board=board, run_id=run_id, run_ordinal=runs_before,
        )
        if worker_output:
            dead.error_text += f"{WORKER_OUTPUT_SEP}{worker_output!r}"
            dead.event_payload["worker_output"] = worker_output
    return dead


def _classify_dead_worker_exit(
    pid: int,
    claimer: Optional[str],
    exit_code=None,
    *,
    task_id: Optional[str] = None,
    board: Optional[str] = None,
    run_id: Optional[int] = None,
    runs_before: int = 0,
) -> _DeadWorker:
    """Exit status -> reclaim bookkeeping, before the worker's own words are folded in.

    ``exit_code`` is the authority's exact-run result for a managed worker (a child of the
    profile owner, never of this dispatcher, so it cannot be reaped here). Otherwise the reap
    registry only knows children of THIS process; a per-tick dispatcher reads the exit trailer
    the worker left in its log instead, so the same death gets the same booking (protocol
    violation / rate-limit requeue / crash) as under the gateway-embedded dispatcher. A worker
    that never reached its exit epilogue (killed, OOM) leaves no trailer and stays a plain crash
    -- and the trailer it leaves is matched by RUN, so a re-run cannot inherit the previous
    run's ``rc=0``.
    """
    kind, code = _worker_exit_code_for_run(pid, run_id)
    if exit_code is not None:
        kind, code = _exit_code_kind(int(exit_code))
    elif kind == "unknown" and task_id:
        logged = _worker_log_exit_code(
            task_id, board=board, run_id=run_id, runs_before=runs_before,
        )
        if logged is not None:
            kind, code = _exit_code_kind(logged)
    if kind == "clean_exit":
        # rc=0 while still ``running``: usually the work succeeded and only the
        # paperwork was skipped; the corrective sentence reaches the retry
        # worker via ``build_worker_context``.
        return _DeadWorker(
            kind, code, _PROTOCOL_VIOLATION_ERROR, "protocol_violation",
            # ``protocol_violation`` is the durable marker for
            # _protocol_violation_streak: _end_run copies this payload into the
            # run metadata.
            {"pid": pid, "claimer": claimer, "exit_code": code, "protocol_violation": True},
            protocol_violation=True,
        )
    if kind == "rate_limited":
        # Quota wall — NOT a task failure. Release to the source phase and do
        # NOT count a failure so a long quota window can't trip the breaker.
        return _DeadWorker(
            kind, code,
            f"pid {pid} exited rate-limited (quota wall) — requeued without counting a failure",
            "rate_limited",
            {"pid": pid, "claimer": claimer, "exit_code": code},
            rate_limited=True,
        )
    if kind == "terminal_provider":
        # The worker classified its own provider failure as unhealable (credential
        # revoked, model gone): every further spawn would hit the same wall, so
        # ``_account_crashes`` trips the breaker now instead of after ``failure_limit``.
        return _DeadWorker(
            kind, code,
            f"pid {pid} exited on a terminal provider error (exit {code}): the provider rejected "
            "this profile's credential or model — fix the configuration, then unblock.",
            "crashed",
            {"pid": pid, "claimer": claimer, "exit_kind": kind, "exit_code": code, "terminal_provider": True},
            terminal_provider=True,
        )
    if kind == "nonzero_exit":
        error_text = f"pid {pid} exited with code {code}"
    elif kind == "signaled":
        error_text = f"pid {pid} killed by signal {code}"
    else:
        error_text = f"pid {pid} not alive"
    event_payload = {"pid": pid, "claimer": claimer}
    if code is not None and kind != "unknown":
        event_payload["exit_kind"] = kind
        event_payload["exit_code"] = code
    return _DeadWorker(kind, code, error_text, "crashed", event_payload)


@dataclass
class _CrashSweep:
    """Everything ``detect_crashed_workers`` collects inside its reclaim txn."""

    crashed: list[str] = field(default_factory=list)
    rate_limited: list[str] = field(default_factory=list)
    # ``(task_id, pid, claimer, dead_worker)``: accounted after the txn via
    # ``_record_task_failure`` (needs its own write_txn).
    crash_details: list[tuple[str, int, str, _DeadWorker]] = field(default_factory=list)
    # Worker-exit observer payloads, fired only after every reclaim/accounting
    # txn has committed.
    exited_hook_payloads: list[dict] = field(default_factory=list)


def _reclaim_dead_workers(conn: sqlite3.Connection, board: Optional[str] = None) -> _CrashSweep:
    """Release every host-local ``running`` task whose worker PID is dead."""
    sweep = _CrashSweep()
    with _kb.write_txn(conn):
        rows = conn.execute(
            "SELECT id, worker_pid, worker_started_at, claim_lock, started_at, assignee, "
            "current_run_id "
            "FROM tasks "
            "WHERE status = 'running' AND worker_pid IS NOT NULL"
        ).fetchall()
        host_prefix = _kb._host_prefix()
        from hermes_cli.kanban_owner_recovery import apply_attempt_note, managed_run_exit_code, owner_reclaim_blocked
        for row in rows:
            lock = row["claim_lock"] or ""
            if not lock.startswith(host_prefix):
                continue
            # Launch-window grace so a freshly-spawned worker isn't reclaimed
            # before its PID is visible on /proc.
            started_at = _kb._to_epoch(_kb._row_get(row, "started_at"))
            if started_at is not None and time.time() - started_at < _kb._resolve_crash_grace_seconds():
                continue
            if _worker_alive(row["worker_pid"], _kb._row_get(row, "worker_started_at")):
                continue
            # An ambiguous receipt holds the card while the attempt may still run; once nothing
            # can be executing it (a dead bound interpreter, or a run that never bound one): crash.
            if owner_reclaim_blocked(conn, row["id"], crash_sweep=True):
                continue

            pid = int(row["worker_pid"])
            # A managed run's authority-recorded exit (its bound interpreter's, under this claim).
            exit_code = managed_run_exit_code(conn, row["id"], pid, row["claim_lock"])
            run_id = _kb._row_get(row, "current_run_id")
            # How many runs this card had BEFORE the dead one: an unstamped (legacy)
            # trailer is only this run's own if the card had no earlier run.
            runs_before = conn.execute(
                "SELECT COUNT(*) FROM task_runs WHERE task_id=? AND id < ?",
                (row["id"], int(run_id) if run_id is not None else 0),
            ).fetchone()[0]
            dead = _classify_dead_worker(
                pid, row["claim_lock"], exit_code, task_id=row["id"], board=board,
                run_id=run_id, runs_before=int(runs_before or 0),
            )
            apply_attempt_note(conn, row["id"], pid, dead)
            retry_status = _kb._retry_status_for_run(conn, row["id"])
            dead.event_payload["retry_status"] = retry_status
            cur = conn.execute(
                "UPDATE tasks SET status = ?, claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL "
                "WHERE id = ? AND status = 'running' "
                "  AND worker_pid = ? AND claim_lock IS ?",
                (retry_status, row["id"], pid, row["claim_lock"]),
            )
            if cur.rowcount != 1:
                continue
            run_id = _kb._end_run(
                conn, row["id"],
                outcome=dead.run_outcome, status=dead.run_outcome,
                error=dead.error_text,
                metadata=dict(dead.event_payload),
            )
            _kb._append_event(conn, row["id"], dead.event_kind, dead.event_payload, run_id=run_id)
            sweep.exited_hook_payloads.append({
                "task_id": row["id"],
                "assignee": row["assignee"],
                "run_id": run_id,
                "worker_pid": pid,
                "exit_kind": dead.kind,
                "exit_code": dead.code,
                "outcome": dead.run_outcome,
                "retry_status": retry_status,
            })
            if dead.rate_limited or dead.protocol_violation:
                # Stamp last_failure_error WITHOUT touching ``consecutive_failures``:
                # a rate-limited requeue must show ``check_respawn_guard`` a quota
                # blocker; a below-budget protocol violation never reaches
                # ``_record_task_failure`` (which stamps this column), yet the
                # board UI and retry worker need the corrective message.
                conn.execute(
                    "UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                    (dead.error_text[:500], row["id"]),
                )
            if dead.rate_limited:
                sweep.rate_limited.append(row["id"])
            else:
                sweep.crashed.append(row["id"])
                sweep.crash_details.append((row["id"], pid, row["claim_lock"], dead))
    return sweep


def _account_crashes(conn: sqlite3.Connection, crash_details: list) -> list[str]:
    """Count each crash against the breaker; returns the task ids it tripped.

    Protocol violations get a BOUNDED violation-only budget independent of
    ``consecutive_failures`` (per-task ``max_retries`` takes precedence);
    systemic same-error crashes (>= 3 identical fingerprints this tick) and
    terminal provider errors (credential revoked, model gone — a retry cannot
    heal them) trip immediately.
    """
    auto_blocked: list[str] = []
    fp_counts: dict[str, int] = {}
    for _, _, _, dead in crash_details:
        fp = _error_fingerprint(dead.error_text)
        fp_counts[fp] = fp_counts.get(fp, 0) + 1
    for tid, pid, claimer, dead in crash_details:
        error_text = dead.error_text
        if dead.protocol_violation:
            streak = _protocol_violation_streak(conn, tid)
            trow = conn.execute("SELECT max_retries FROM tasks WHERE id = ?", (tid,)).fetchone()
            if trow is None:
                continue  # task deleted mid-loop
            task_override = _kb._row_get(trow, "max_retries")
            violation_limit = (
                int(task_override) if task_override is not None else _PROTOCOL_VIOLATION_FAILURE_LIMIT
            )
            if streak < violation_limit:
                # Below budget: already back at ``ready`` with the error stamped.
                # No ``_record_task_failure`` — must not consume the unified budget.
                continue
            # ``force_trip``: the decision (incl. per-task ``max_retries``) was
            # already made against the violation streak above.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=violation_limit,
                force_trip=True,
                release_claim=False,
                end_run=False,
                event_payload_extra={
                    "pid": pid,
                    "claimer": claimer,
                    "protocol_violations": streak,
                    "protocol_violation_limit": violation_limit,
                },
            )
        elif dead.terminal_provider:
            # A retry cannot heal a revoked credential or a missing model, so
            # the whole ``failure_limit`` budget would be spent on identical
            # failures. ``force_trip`` blocks now, sticky: ``recompute_ready``
            # must not auto-resume it before the operator fixes the provider.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                force_trip=True,
                release_claim=False,
                end_run=False,
                event_payload_extra={"pid": pid, "claimer": claimer, "terminal_provider": True},
            )
        else:
            is_systemic = fp_counts.get(_error_fingerprint(error_text), 0) >= 3
            extra = {"pid": pid, "claimer": claimer}
            if is_systemic:
                # Trips at 1, below any ``failure_limit``: hold it for an operator.
                extra["sticky"] = True
            # A lost persistence receipt is an INFRASTRUCTURE stall, not a work
            # failure: the turn completed and only the owner's acknowledgement
            # was late. Do not spend the card's failure budget on it, and do not
            # let the systemic-fingerprint breaker trip on it either -- three
            # identical receipt timeouts are one slow gateway, not three
            # independent problems (t_c3e25704).
            persistence_timeout = _is_persistence_timeout_crash(error_text)
            if persistence_timeout:
                extra["persistence_timeout"] = True
                extra["sticky"] = False
                is_systemic = False
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=1 if is_systemic else None,
                release_claim=False,
                end_run=False,
                event_payload_extra=extra,
                infrastructure=persistence_timeout,
            )
        if tripped:
            auto_blocked.append(tid)
    return auto_blocked


def _rate_limit_candidates(conn: sqlite3.Connection) -> list[str]:
    """Every task whose latest closed runs form a rate-limit streak.

    ``detect_crashed_workers`` only sees workers that died in the current
    sweep. A card whose rate-limited runs were recorded EARLIER but which is
    still sitting in ``ready`` (waiting out its cooldown, or simply never
    re-dispatched because the quota is still exhausted) would otherwise never
    be re-evaluated — the budget would only ever bound the NEXT loop, never
    catch a card already over it.

    So the budget is evaluated board-wide on every reclaim phase over the
    tasks that are actually dispatchable: ``ready`` and ``running``. A card
    that is already ``blocked``/``done``/``scheduled`` needs no accounting.

    ``t_778ba4e0`` (ready, streak 5) and ``t_0fefaf72`` (running, streak 5)
    were the live examples that proved the narrow version did not trip.
    """
    rows = conn.execute(
        "SELECT id FROM tasks WHERE status IN ('ready', 'running') "
        "AND EXISTS ("
        "  SELECT 1 FROM task_runs r "
        "  WHERE r.task_id = tasks.id AND r.outcome = 'rate_limited'"
        ")"
    ).fetchall()
    return [r["id"] for r in rows]


def _account_rate_limits(conn: sqlite3.Connection, task_ids: list) -> list[str]:
    """PARK each rate-limited card that has exhausted its retry budget.

    A quota wall is not the worker's fault, so the rate-limit requeue path
    deliberately does NOT charge ``consecutive_failures``. The budget exists so
    the path is not UNBOUNDED: a card parked behind a quota wall was otherwise
    released to ``ready`` forever and re-dispatched on every cooldown expiry,
    each attempt reloading the full card + repo context into the assignee's
    profile. Observed: t_911cf02a — 95 attempts (76 rate_limited),
    ``consecutive_failures`` still 1, ~5.8M input tokens burned in the default
    profile over 3 days.

    What the budget does NOT do is END the card. It used to: the breaker
    tripped, the card was flipped to ``blocked`` + ``gave_up``, and every one of
    those cards fired a per-card notification. Measured 2026-11-29 17:00-20:10Z
    (t_aa941a8e): one MiniMax quota wall produced 375 ``gave_up`` events on the
    homelab board in two hours, against 264 notification subscriptions — 264
    DMs into Bryan's chat for a single provider outage. A quota wall is not the
    card's failure and it is not terminal: the provider resets.

    So the budget now PARKs the card: the card stays ``ready``, a
    ``quota_parked`` event records the deadline, and the respawn guard holds the
    card until that deadline. The deadline is the provider's OWN stated reset
    when the error text names one ("Limit resets at 00:00"), else a bounded
    default. The park is therefore bounded AND provider-aware: it comes back on
    its own, and it comes back when the provider says it will.

    Per-task ``max_retries`` overrides the default limit, matching the
    protocol-violation budget.
    """
    parked: list[str] = []
    default_limit = _resolve_rate_limit_retry_limit()
    for tid in task_ids:
        streak = _rate_limit_streak(conn, tid)
        if streak <= 0:
            continue
        trow = conn.execute(
            "SELECT max_retries FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        if trow is None:
            continue  # task deleted mid-loop
        task_override = _kb._row_get(trow, "max_retries")
        rl_limit = int(task_override) if task_override is not None else default_limit
        if rl_limit <= 0:
            # Park disabled: cards retry on every cooldown expiry (the
            # historical unbounded behaviour, restored deliberately).
            continue
        if streak < rl_limit:
            continue
        # A card that is ALREADY parked must not be parked again: re-parking
        # would (a) write a fresh ``quota_parked`` event on every tick and
        # (b) push the deadline forward, so the card could never reach the
        # provider to find out the wall had lifted. The guard
        # (``check_respawn_guard``) holds the card until the deadline elapses;
        # this function must not extend that hold.
        #
        # Symptom (2026-11-30): 49 cards spun on the quota-park path, each
        # re-parked every tick against the SAME stale ``rate_limited`` run —
        # 109 ``quota_parked`` events per card, no worker attempt since the
        # original wall. The wall had lifted hours earlier; the cards still
        # could not dispatch. ``74ee2c8f6c8`` fixed the LIVE-deadline case.
        #
        # The EXPIRED case is the freeze (2026-11-30 13:04Z / 2026-12-01
        # 01:49Z): ``_dispatch_once_locked`` runs the reclaim phase
        # (``_run_reclaim_phase`` -> here) BEFORE the spawn phase (where
        # ``check_respawn_guard`` runs). This function used to skip only a
        # LIVE deadline, so at the tick where the deadline ELAPSED the
        # reclaim phase re-parked the card with a FRESH ``now + park_seconds``
        # deadline. The spawn phase then saw that brand-new live deadline and
        # returned ``"quota_parked"`` — the card never got an attempt, the
        # streak never broke, and the next tick re-parked it again. Frozen
        # forever, with a provider wall that had in fact lifted hours earlier:
        #
        #     t_b6e92eb7  streak=5  park 17:25:32 -> 18:25:32
        #                 streak=5  park 18:25:50 -> 19:25:50   ... no attempt
        #
        # The stamp is the GUARD's to consume: ``check_respawn_guard`` clears
        # it when the deadline elapses and lets the card resume on its own.
        # Only a NEW rate-limited run (which carries no stamp) may park the
        # card again — that is what keeps the park BOUNDED (t_aa941a8e).
        if _quota_park_deadline(conn, tid) is not None:
            continue
        # Reuse the last rate-limited run's error text — it names the quota
        # wall and is what the operator needs to see.
        erow = conn.execute(
            "SELECT error FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
            "ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        error_text = (erow["error"] if erow else None) or "rate limited (quota wall)"
        if _park_rate_limited(conn, tid, error_text, streak=streak, limit=rl_limit):
            parked.append(tid)
    return parked


def _park_rate_limited(
    conn: sqlite3.Connection,
    task_id: str,
    error_text: str,
    *,
    streak: int,
    limit: int,
) -> bool:
    """Park one card behind a quota wall until a bounded, provider-aware deadline.

    Writes a ``quota_parked`` event and leaves the card dispatchable (``ready``).
    The deadline is recorded in the event payload AND on the card's most recent
    rate-limited run metadata, so the respawn guard can find it without a
    schema change.

    The event is deliberately NOT a ``gave_up``: ``gave_up`` is a terminal
    outcome that the notifier treats as a user-visible failure, and a quota
    wall is not one. ``quota_parked`` is a provider event — silent per-card,
    aggregated by the notifier.
    """
    now = int(time.time())
    park_seconds = _park_seconds_for_quota(error_text, now=now)
    until = now + park_seconds
    payload = {
        "streak": streak,
        "retry_limit": limit,
        "park_seconds": park_seconds,
        "parked_until": until,
        "error": (error_text or "")[:500],
        "provider_reset": _parse_quota_reset_seconds(error_text, now=now) is not None,
    }
    with _kb.write_txn(conn):
        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return False
        if row["status"] in _kb.TERMINAL_TASK_STATUSES:
            return False
        # Stamp the deadline onto the latest rate-limited run's metadata: that
        # is where the respawn guard looks for it (the run is already the
        # card's authoritative record of "the last thing that happened was a
        # quota wall").
        run_row = conn.execute(
            "SELECT id FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if run_row is not None:
            run_id = int(run_row["id"])
            meta_row = conn.execute(
                "SELECT metadata FROM task_runs WHERE id = ?", (run_id,)
            ).fetchone()
            meta = _kb._json_dict(meta_row["metadata"]) if meta_row else {}
            meta = dict(meta)
            meta["quota_parked_until"] = until
            meta["quota_park_seconds"] = park_seconds
            conn.execute(
                "UPDATE task_runs SET metadata = ? WHERE id = ?",
                (json.dumps(meta), run_id),
            )
        else:
            run_id = None
        _kb._append_event(conn, task_id, "quota_parked", payload, run_id=run_id)
    _kb._log.info(
        "kanban: parked %s behind a quota wall for %ds (streak %d/%d, resumes at %s)",
        task_id, park_seconds, streak, limit, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until)),
    )
    return True


def detect_crashed_workers(conn: sqlite3.Connection, board: Optional[str] = None) -> list[str]:
    """Reclaim ``running`` tasks whose worker PID is no longer alive.

    Restores the source phase immediately (no waiting for the claim TTL), for
    tasks claimed by *this host* only — other hosts' PIDs are meaningless.
    Clean exit while ``running`` is a protocol violation with a bounded
    violation-only retry budget; ``KANBAN_RATE_LIMIT_EXIT_CODE`` is a quota
    wall, released WITHOUT counting a failure and surfaced via the
    ``_last_rate_limited`` attribute (the return stays crashed-only).
    """
    sweep = _reclaim_dead_workers(conn, board=board)
    # Outside the main txn: account each crash and maybe trip the breaker.
    auto_blocked = _account_crashes(conn, sweep.crash_details) if sweep.crash_details else []
    # Same for rate-limited requeues: they do not charge ``consecutive_failures``
    # and they are NOT given up. A card that exhausts its rate-limit budget is
    # PARKED — it stays ``ready`` and resumes on its own when the provider's
    # reset time arrives (see ``_park_rate_limited``). Parked cards are NOT
    # blocked, so they must not land in ``auto_blocked``: that bucket means
    # "the breaker tripped, the card is now waiting for a human".
    parked: list[str] = []
    if sweep.rate_limited:
        parked = _account_rate_limits(conn, sweep.rate_limited)
    # Side-channel attributes keep the public ``list[str]`` return stable;
    # ``dispatch_once`` reads them to populate ``DispatchResult``. Rate-limited
    # requeues did NOT count a failure and are NOT crashes.
    detect_crashed_workers._last_auto_blocked = auto_blocked  # type: ignore[attr-defined]
    detect_crashed_workers._last_rate_limited = sweep.rate_limited  # type: ignore[attr-defined]
    detect_crashed_workers._last_quota_parked = parked  # type: ignore[attr-defined]
    # Fired only now, after the reclaim txn AND breaker accounting have
    # committed, so subscribers always observe fully durable board state.
    if sweep.exited_hook_payloads and _kb._kanban_observer_consumed("on_kanban_worker_exited"):
        _board = _kb.get_current_board()
        for hook_fields in sweep.exited_hook_payloads:
            hook_fields = dict(hook_fields)
            _kb._fire_kanban_lifecycle_hook(
                # Kanban worker-lifecycle, task-mutation, and dispatcher-tick observers (RFC #58548,
                # accepted as the design basis in the #64231 batch disposition; on_kanban_dispatch_tick is
                # the re-port of PR #56066). All five are observers only: return values are ignored, and
                # every fire site is fully best-effort, so a broken callback can never break dispatch or a
                # task mutation. Cost rule: every call site short-circuits on has_hook(), so when nothing
                # subscribes no payload is built and the hot paths (each dispatcher tick, each task write)
                # pay one dict probe. WHICH PROCESS: worker spawn/exit/stale-claim and the dispatch tick
                # fire in the DISPATCHER process (gateway-embedded dispatcher or ``hermes kanban
                # dispatch``); on_kanban_task_updated fires in whichever process committed the mutation
                # (CLI, worker, or the gateway-embedded dashboard API). Common kwargs (task-scoped hooks):
                # task_id: str, profile_name: str, board: str | None, assignee: str | None, run_id: int |
                # None. on_kanban_worker_spawned fires after ``spawn_fn`` returns AND the worker PID (when
                # one was reported) is durably persisted, per the RFC timing contract; like
                # kanban_task_claimed it runs inside the board's dispatch lock, so callbacks must stay fast.
                # Adds: worker_pid: int | None, workspace_path: str. Privacy: workspace_path is a filesystem
                # path and may reveal project layout or usernames.
                "on_kanban_worker_exited",
                hook_fields.pop("task_id"),
                board=_board,
                **hook_fields,
            )
    return sweep.crashed


def _record_task_failure(
    conn: sqlite3.Connection,
    task_id: str,
    error: str,
    *,
    outcome: str,
    failure_limit: int | None = None,
    force_trip: bool = False,
    release_claim: bool = False,
    end_run: bool = False,
    event_payload_extra: Optional[dict] = None,
    infrastructure: bool = False,
) -> bool:
    """Record a non-success outcome and maybe trip the circuit breaker; every
    non-success path funnels through here so ``consecutive_failures`` stays
    consistent. Returns True when the task was auto-blocked.

    ``release_claim=True, end_run=True``: spawn-failure path (task still
    running with an open run — restore source phase or ``blocked``, release
    claim, close run). Both False: timeout/crash path (caller already restored
    the phase and closed the run; only the counter moves, a trip flips to
    ``blocked`` + ``gave_up``). Threshold: per-task ``max_retries`` >
    ``failure_limit`` > ``DEFAULT_FAILURE_LIMIT``. ``force_trip`` trips
    unconditionally (caller applied its own bounded-retry policy).

    ``infrastructure=True``: the host refused the spawn (no restart-safe scope,
    #114720) — nothing about the card ran, so the run and event are recorded
    with ``infrastructure: true`` but ``consecutive_failures`` is left alone and
    the breaker never trips; the card stays retryable and
    :func:`check_respawn_guard` spaces the retries.
    """
    if failure_limit is None:
        failure_limit = DEFAULT_FAILURE_LIMIT
    error = error[:500]
    with _kb.write_txn(conn):
        row = conn.execute(
            "SELECT consecutive_failures, status, max_retries, current_run_id "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if row is None:
            return False
        retry_status = (
            _kb._retry_status_for_run(conn, task_id, row["current_run_id"])
            if release_claim
            else ("review" if row["status"] == "review" else "ready")
        )
        failures = int(row["consecutive_failures"]) + (0 if infrastructure else 1)

        # Per-task override wins over caller-supplied and default thresholds.
        task_override = _kb._row_get(row, "max_retries")
        if task_override is not None:
            effective_limit, limit_source = int(task_override), "task"
        else:
            effective_limit, limit_source = int(failure_limit), "dispatcher"

        if infrastructure or not (force_trip or failures >= effective_limit):
            if release_claim:
                # Spawn path: restore the claimed source phase + clear claim.
                conn.execute(
                    "UPDATE tasks SET status = ?, claim_lock = NULL, "
                    "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
                    "consecutive_failures = ?, last_failure_error = ? "
                    "WHERE id = ? AND status = 'running'",
                    (retry_status, failures, error, task_id),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET consecutive_failures = ?, "
                    "last_failure_error = ? WHERE id = ?",
                    (failures, error, task_id),
                )
            # Timeout/crash path's caller already emitted its own event.
            if end_run:
                detail = {"failures": failures, "retry_status": retry_status}
                if infrastructure:
                    detail["infrastructure"] = True
                run_id = _kb._end_run(
                    conn, task_id, outcome=outcome, status=outcome, error=error, metadata=detail,
                )
                _kb._append_event(conn, task_id, outcome, {"error": error, **detail}, run_id=run_id)
            return False

        # Spawn path (release_claim) is still running and also clears claim
        # state; the timeout/crash path already did.
        cur = conn.execute(
            "UPDATE tasks SET status = 'blocked', "
            + ("claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
               if release_claim else "")
            + "consecutive_failures = ?, last_failure_error = ? "
            "WHERE id = ? AND status IN ('running', 'ready', 'review')",
            (failures, error, task_id),
        )
        # The card was NOT actually transitioned to ``blocked`` — it was
        # already there (or in some other non-dispatchable state). Emitting a
        # ``gave_up`` event now would be a phantom give-up: nothing changed,
        # the counter did not move, and the card did not become newly failed.
        #
        # Symptom (2026-11-30, homelab): a card already ``blocked`` with a
        # stale ``consecutive_failures`` re-tripped the breaker and emitted
        # ``gave_up`` again minutes later with NO new run — the breaker
        # re-read the stale counter and the event was written regardless of
        # whether the UPDATE had changed anything. That is what sustained the
        # DM flood: one terminal card, one notification per sweep.
        #
        # ``rowcount == 0`` means the status guard rejected the transition.
        # The card is already terminal-for-dispatch, so the honest report is
        # "nothing to trip", not "tripped".
        if cur.rowcount == 0:
            return False
        payload = {
            "failures": failures,
            "effective_limit": effective_limit,
            "limit_source": limit_source,
            "error": error,
            "trigger_outcome": outcome,
            "retry_status": retry_status,
        }
        run_id = None
        if end_run:
            # Only the spawn path has an open run to close.
            run_id = _kb._end_run(
                conn, task_id, outcome="gave_up", status="gave_up", error=error,
                metadata={
                    "failures": failures,
                    "trigger_outcome": outcome,
                    "effective_limit": effective_limit,
                    "limit_source": limit_source,
                    "retry_status": retry_status,
                },
            )
        if force_trip:
            # The caller applied its own bounded policy, so the counter cannot
            # judge this block: ``recompute_ready`` holds it for an operator.
            payload["sticky"] = True
        if event_payload_extra:
            payload.update(event_payload_extra)
        _kb._append_event(conn, task_id, "gave_up", payload, run_id=run_id)
        return True


def _set_worker_pid(conn: sqlite3.Connection, task_id: str, pid: int, *, run_id=None, claim_lock=None) -> None:
    """Publish the launcher only while this claim has no executing worker yet, together with its
    restart-stable fingerprint (``_process_fingerprint``); the ``spawned`` event carries both. The
    fingerprint is what lets every later liveness/kill decision tell OUR worker from a process that
    recycled the PID after a reboot. A failed capture is persisted as ``UNVERIFIED_WORKER_FINGERPRINT``,
    never NULL: NULL is the legacy pre-fingerprint row whose bare-PID kill authority a new spawn must
    not inherit."""
    started_at = _process_fingerprint(int(pid)) or UNVERIFIED_WORKER_FINGERPRINT
    with _kb.write_txn(conn):
        if run_id is None:
            run_id = _kb._current_run_id(conn, task_id)
        cur = conn.execute(
            "UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ? AND status = 'running' "
            "AND current_run_id IS ? AND worker_pid IS NULL "
            "AND (? IS NULL OR claim_lock = ?)",
            (int(pid), started_at, task_id, run_id, claim_lock, claim_lock))
        if cur.rowcount:
            conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                         (int(pid), started_at, run_id))
        _kb._append_event(conn, task_id, "spawned", {"pid": int(pid), "started_at": started_at}, run_id=run_id)


def adopt_worker_pid(conn: sqlite3.Connection, task_id: str, run_id: int, pid: int) -> bool:
    """Worker-side half of ``_set_worker_pid``, run by the worker before its first model call.

    A dispatcher killed between spawning the worker and ``_set_worker_pid`` leaves the run with no
    pid: no liveness check can see the worker, so a TTL expiry reclaims the card and spawns a second
    worker beside it. The worker fills the missing pid itself (``worker_registered``). False when
    ``run_id`` is no longer the card's live run: the card was reclaimed before this worker got here,
    and it must exit without working it."""
    started_at = _process_fingerprint(int(pid)) or UNVERIFIED_WORKER_FINGERPRINT
    with _kb.write_txn(conn):
        row = conn.execute("SELECT status, current_run_id, worker_pid, claim_lock FROM tasks WHERE id = ?",
                           (task_id,)).fetchone()
        if row is None or row["status"] != "running" or row["current_run_id"] != int(run_id):
            return False
        # Liveness checks are host-local: a pid from another host (or pid namespace) proves nothing here.
        if row["worker_pid"] is None and (row["claim_lock"] or "").startswith(_kb._host_prefix()):
            conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                         (int(pid), started_at, task_id))
            conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                         (int(pid), started_at, int(run_id)))
            _kb._append_event(conn, task_id, "worker_registered", {"pid": int(pid), "started_at": started_at},
                              run_id=int(run_id))
    # The worker filled in its own pid: bind it to this run so a reaped exit
    # status is attributed to the right run.
    _remember_spawned_worker_run(int(pid), int(run_id))
    return True


def _clear_failure_counter(conn: sqlite3.Connection, task_id: str) -> None:
    """Reset the unified consecutive-failures counter.

    Called from ``complete_task`` on success. NOT called on spawn success: a
    spawn proves the worker could start, not that the run will succeed, so
    timeouts and crashes must accumulate across spawn boundaries.
    """
    with _kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET consecutive_failures = 0, "
            "last_failure_error = NULL WHERE id = ?",
            (task_id,),
        )


def check_respawn_guard(
    conn: sqlite3.Connection, task_id: str, *, lane: str = "ready",
) -> Optional[str]:
    """Return a guard reason if ``task_id`` should NOT be re-spawned, else None.

    Called per ready/review row before any claim attempt. Priority order:
    ``"infrastructure_cooldown"`` (latest run is a ``spawn_failed`` the host
    refused — no restart-safe scope — within the cooldown; never counted),
    ``"rate_limit_cooldown"`` (latest run ``rate_limited`` within the cooldown;
    checked BEFORE ``quota_cooldown`` / ``blocker_auth`` because the requeue
    stamps a quota-flavored ``last_failure_error`` that would otherwise park
    the task forever — that path never increments ``consecutive_failures``),
    then ``"quota_cooldown"`` (latest ended run stamped quota text via a
    CRASH/TIMEOUT, not a clean ``rate_limited`` requeue — wait one
    ``DEFAULT_QUOTA_BLOCK_SECONDS`` and probe again; if the cooldown has
    elapsed, return ``None`` so the next tick can attempt the work), then
    ``"blocker_auth"`` (auth pattern in ``last_failure_error`` — surfaces for a
    human; the breaker still trips eventually) UNTIL the bounded
    ``DEFAULT_AUTH_BLOCK_SECONDS`` cooldown elapses, after which the next tick
    re-probes the provider (t_498b52ce — an auth-flavoured text from a provider
    OUTAGE used to park the card forever and strand the ready queue), then
    for the ready lane only ``"recent_success"`` (completed run within the
    window, unless a re-queue event arrived after it — a deliberate re-run)
    and ``"active_pr"`` (PR URL in a recent comment; re-spawning risks a
    duplicate PR — unless a handoff event followed the comment: the named
    profile must work on that PR). The review lane skips the last two: they
    are the *inputs* to a review handoff. Stale / dead claim locks are NOT a
    guard reason — the reclaim passes own those.
    """
    row = conn.execute(
        "SELECT status, last_failure_error FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None

    # A terminal card is never a respawn candidate. Without this, a `done`
    # card that still carries a quota/auth stamp in `last_failure_error`
    # keeps generating `respawn_guarded` events forever — the dispatcher
    # re-reads the card on every tick, the guard returns a reason, and the
    # event is written even though the card can never be dispatched again
    # (2026-11-16: t_7c686e45 burned 31 guard events/hour while `done`).
    # The guard is only consulted for rows the dispatcher is about to claim,
    # so a terminal row is answered "no reason" rather than a reason that
    # no code path acts on.
    if row["status"] in _kb.TERMINAL_TASK_STATUSES:
        return None

    now = int(time.time())

    # 0. Quota PARK — the card was parked behind a provider quota wall and the
    #    park has NOT yet elapsed. This is checked FIRST because the park
    #    deadline is the most specific statement about this card: it was
    #    computed from the provider's OWN stated reset time ("Limit resets at
    #    00:00"), which is later than the generic rate-limit cooldown would
    #    allow. A parked card is NOT failed and NOT given up — it resumes on
    #    its own when the deadline passes (t_aa941a8e).
    #
    #    Without this check the park was decorative: the card sat in ``ready``
    #    and the generic 5-minute rate-limit cooldown let it straight back into
    #    the wall that had just parked it.
    park_until = _quota_park_deadline(conn, task_id)
    if park_until is not None:
        if now < park_until:
            return "quota_parked"
        # The park elapsed: the card resumes on its own. The deadline is
        # consumed here so the next tick is not re-parked by the same stale
        # deadline (the card is now free to try again — and if the wall is
        # still up, the streak grows and it is parked again with a FRESH
        # deadline computed from the new error text).
        _clear_quota_park_deadline(conn, task_id)

    # 1. Rate-limit cooldown — see docstring for why this precedes blocker_auth.
    #    LATEST run only: a newer crash/completion supersedes the rate-limit run.
    #    An infrastructure spawn refusal (#114720) shares the cooldown: the host
    #    condition is not the card's, so it retries forever, spaced, and never
    #    reaches the breaker.
    rl_cooldown = _kb._resolve_rate_limit_cooldown_seconds()
    latest_run = conn.execute(
        "SELECT outcome, started_at, ended_at, metadata FROM task_runs "
        "WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if latest_run is not None and latest_run["outcome"] == "spawn_failed":
        if rl_cooldown > 0 and _kb._json_dict(latest_run["metadata"]).get("infrastructure"):
            ended_at = _kb._to_epoch(latest_run["ended_at"])
            if ended_at is not None and (now - ended_at) < rl_cooldown:
                return "infrastructure_cooldown"
    if latest_run is not None and latest_run["outcome"] == "rate_limited":
        if rl_cooldown <= 0:
            # Cooldown disabled — respawn immediately, skipping blocker_auth so
            # the stamped rate-limit text doesn't re-trap the task.
            return None
        ended_at = _kb._to_epoch(latest_run["ended_at"])
        if ended_at is not None and (now - ended_at) < rl_cooldown:
            return "rate_limit_cooldown"
        # Cooldown elapsed — return early so blocker_auth doesn't catch the
        # stamped rate-limit text; this path intentionally retries forever
        # (spaced by the cooldown) until quota returns or a real run supersedes it.
        return None

    # 2. Quota-cooldown. A CRASH / TIMEOUT stamped quota text in
    #    ``last_failure_error`` (e.g. an out-of-credits / 429 / rate-limit
    #    message from the worker's last output). Distinct from the rate-limit
    #    cooldown above: that path only fires for a clean ``rate_limited``
    #    requeue (EX_TEMPFAIL sentinel). Here the worker died any other way
    #    and the quota text is a residual. Apply the same temporal decay
    #    keyed off the latest ended run's timestamp — wait one
    #    ``DEFAULT_QUOTA_BLOCK_SECONDS`` and let the next tick probe the
    #    provider. Self-healing: a single provider hiccup no longer parks a
    #    card forever; the breaker (separate ``consecutive_failures`` counter)
    #    still trips if the quota wall persists across many probes.
    err = row["last_failure_error"]
    quota_block = _kb._resolve_quota_block_seconds()
    if err and _RESPAWN_QUOTA_RE.search(err):
        if quota_block <= 0:
            # Disabled — respawn immediately, skipping blocker_auth so the
            # stamped quota text doesn't re-trap the task. Matches the
            # rate-limit escape above.
            return None
        # The latest ended run is the one that stamped ``last_failure_error``
        # (only end-of-run writes touch that column). Reuse the row fetched
        # for the rate-limit path — it's already in scope.
        if latest_run is not None and latest_run["ended_at"] is not None:
            ended_at = int(latest_run["ended_at"])
            if (now - ended_at) < quota_block:
                return "quota_cooldown"
        # Cooldown elapsed OR no ended run to anchor against (legacy row):
        # return None so the next tick can attempt the work. ``blocker_auth``
        # below is intentionally NOT consulted for quota text.
        return None

    # 3. Auth blocker: retrying will not help. Surface for a human — UNTIL the
    #    bounded auth cooldown elapses, after which the next tick re-probes the
    #    provider (t_498b52ce).
    #
    # A plain CRASH needs care: its persisted error carries the worker's last
    # captured output, which is context rather than a diagnosis and may contain
    # benign commands such as ``claude auth status`` (#117097). But a crash can
    # ALSO carry a genuine auth diagnosis in the dispatcher's own preamble
    # ("HTTP 403 forbidden: invalid api key"), and that must still park —
    # retrying would just hit the same 401.
    #
    # The two are separated structurally: the dispatcher writes its own words
    # first, then ``WORKER_OUTPUT_SEP``, then the worker's captured stdout.
    # So on a crash we only park when the auth text is present in the
    # dispatcher's own preamble (or appears in BOTH halves, meaning the
    # diagnosis was ours too).
    #
    # The cooldown exists because "auth-flavoured text" and "the provider is
    # down" are indistinguishable here, and only one of them needs a human.
    # Parking on the second one strands the ready queue: the 2026-11-23
    # minimax outage produced auth-flavoured dispatcher text on every spawn and
    # the friday dispatcher spawned 0 workers for ~2h45m with the queue
    # non-empty (the "consecutive ticks" counter reached 36). The breaker
    # (separate ``consecutive_failures`` counter) still trips a repeat
    # offender — this bound just stops a single outage from latching forever.
    # ``HERMES_KANBAN_AUTH_BLOCK_SECONDS=0`` returns None immediately (matches
    # the quota / rate-limit escape hatches).
    latest_outcome = latest_run["outcome"] if latest_run is not None else None
    if err and _RESPAWN_AUTH_RE.search(err):
        if latest_outcome == "crashed" and not _auth_text_in_dispatcher_preamble(err):
            # Auth words only inside the worker's captured output — context.
            return None
        auth_block = _kb._resolve_auth_block_seconds()
        if auth_block <= 0:
            # Disabled — respawn immediately, skipping the parked state so the
            # stamped auth text doesn't re-trap the task.
            return None
        # Anchor the cooldown on the run that STAMPED ``last_failure_error``. The
        # dispatcher writes that column in the same transaction that ends the run,
        # so the latest ended run is the right anchor for a real failure.
        #
        # The anchor is the run's ``started_at`` — when the attempt that produced
        # the auth text BEGAN — not its ``ended_at``. ``ended_at`` is when the run
        # finished, which for a long or replayed run can be arbitrarily old while
        # the provider refusal it recorded is fresh; anchoring there silently
        # expires the cooldown and lets a brand-new auth failure re-probe
        # immediately (the failure mode this bound exists to prevent). Legacy
        # rows with no ``started_at`` fall back to ``ended_at``.
        #
        # NO run at all means the stamp did not come from a completed run: a legacy
        # row, or a hand-written/imported ``last_failure_error`` with no run
        # behind it. There is nothing to date the cooldown against, and an
        # undated auth stamp is indistinguishable from a dead credential — so it
        # keeps parking, exactly as before this bound existed. Returning None here
        # instead would turn a genuine 401 into a hot retry loop.
        anchor = None
        if latest_run is not None:
            anchor = _kb._to_epoch(latest_run["started_at"])
            if anchor is None:
                anchor = _kb._to_epoch(latest_run["ended_at"])
        if anchor is None:
            return "blocker_auth"
        if (now - anchor) < auth_block:
            return "blocker_auth"
        # Cooldown elapsed — the next tick re-probes the provider. The breaker
        # (separate ``consecutive_failures`` counter) still trips a repeat
        # offender, so a credential that is genuinely dead still ends up parked
        # for a human — it just stops latching on the FIRST tick.
        return None

    # Review-lane spawns stop here: a recent completed run and a fresh PR URL
    # are the canonical *inputs* to a review handoff, not duplicate-work signals.
    if lane == "review":
        return None

    # 4. Completed run within guard window. Exception: an explicit re-queue
    #    AFTER that success (done→ready drag, re-promotion, unblock, reclaim) is
    #    a deliberate "run it again" — otherwise a manual done→ready would sit
    #    silently held until the window elapses.
    success = max((t for t, _ in _rows_since(
        conn, "task_runs", task_id, now - _RESPAWN_GUARD_SUCCESS_WINDOW, "AND outcome = 'completed'")), default=None)
    if success is not None and not any(_rows_since(
            conn, "task_events", task_id, success, "AND kind IN ('status', 'promoted', 'unblocked', 'reclaimed')")):
        return "recent_success"

    # 5. GitHub PR URL in a recent comment — prior worker already opened a PR.
    #    Exception: a handoff AFTER the newest PR comment (operator reassign,
    #    reviewer changes_requested, review reopen) names the profile that must
    #    now work on THAT PR — a closer or the implementer finishing it, not a
    #    duplicate implementation (#111910). A crash/reclaim is not a handoff,
    #    so the worker that opened the PR is still not re-spawned against it.
    pr_times = [t for t, c in _rows_since(conn, "task_comments", task_id, now - _RESPAWN_GUARD_PR_WINDOW,
                                          cols=", body", unreadable=now)  # duplicate-PR risk: fail closed
                if _RESPAWN_GUARD_PR_URL_RE.search(_kb._lossy_text(c["body"]) or "")]
    if pr_times:
        # Strictly after: a same-second tie stays guarded (fail closed).
        if any(_is_handoff_event(e["kind"], e["payload"]) for _, e in _rows_since(
                conn, "task_events", task_id, max(pr_times),
                "AND kind IN ('assigned', 'changes_requested', 'review_reopened')", cols=", kind, payload", strict=True)):
            return None
        return "active_pr"

    return None


_GUARD_TIME_COLS = {"task_runs": "ended_at", "task_events": "created_at", "task_comments": "created_at"}


def _rows_since(conn: sqlite3.Connection, table: str, task_id: str, since: int, where: str = "", *,
                cols: str = "", strict: bool = False, unreadable: Optional[int] = None) -> Iterator[tuple[int, Any]]:
    """``(epoch, row)`` for ``task_id``'s ``table`` rows timed at/after ``since`` (after, if ``strict``).
    SQLite sorts TEXT above every INTEGER, so the indexed range also returns every text stamp (written
    outside the mutators, #97455); those are decided on their parsed epoch. An unreadable time is
    dropped (never guards or lifts) unless the caller substitutes ``unreadable``."""
    col = _GUARD_TIME_COLS[table]
    sql = f"SELECT {col}{cols} FROM {table} WHERE task_id = ? {where} AND {col} {'>' if strict else '>='} ?"
    for row in conn.execute(sql, (task_id, since)):
        t = _kb._to_epoch(row[0])
        t = unreadable if t is None else t
        if t is not None and (t > since if strict else t >= since):
            yield t, row


def _is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Only an ``assigned`` event that moves the card to a DIFFERENT profile is
    a handoff. A no-op re-assign (dev→dev via CLI/dashboard/``reassign
    --reclaim``), an unassign, or the dispatcher's own
    ``kanban.default_assignee`` write would otherwise lift ``active_pr`` for
    the very implementer that opened the PR. Events without ``from`` (written
    before it was recorded) are not trusted as handoffs — fail closed."""
    if kind != "assigned":
        return True
    data = _kb._json_or(payload, {})
    if not isinstance(data, dict) or data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to


def _profile_exists_fn() -> Optional[Callable[[str], bool]]:
    """``hermes_cli.profiles.profile_exists``, or ``None`` when it cannot be
    imported (local import avoids a cycle; callers fall back to trusting the
    assignee).

    When ``kanban.dispatch_profiles`` is set (#110995) the returned predicate
    additionally requires the assignee to be listed, fail-closed — so a card
    assigned to ``default`` is only claimable by homes that opted into it.
    Foreign assignees land in the existing ``skipped_nonspawnable`` bucket.
    """
    try:
        from hermes_cli.profiles import normalize_profile_name, profile_exists
    except Exception:
        return None
    allowlist = _dispatch_profile_allowlist(normalize_profile_name)
    if allowlist is None:
        return profile_exists

    def _gated(name: str) -> bool:
        try:
            canon = normalize_profile_name(name)
        except ValueError:
            return False
        return canon in allowlist and bool(profile_exists(name))

    return _gated


def _dispatch_profile_allowlist(normalize_profile_name) -> Optional[frozenset]:
    """Per-home claim allowlist ``kanban.dispatch_profiles`` (#110995).

    On a shared board (one ``kanban.db`` mounted across several Hermes homes),
    every home's ``profile_exists`` returns True for ``default`` — the root
    profile every home has — so a card assigned to ``default`` is claimable by
    every home's dispatcher. A home opts out of foreign claims by declaring
    which assignees it may claim::

        kanban:
          dispatch_profiles: ["sage", "researcher"]   # or "sage,researcher"

    Returns ``None`` only when the key is absent from the user config (upstream
    behavior: any existing profile is claimable). A present value is
    fail-closed: an empty list, ``null`` or a bare ``dispatch_profiles:`` claims
    nothing. The user layer is read without the ``DEFAULT_CONFIG`` merge (whose
    ``None`` placeholder would make the key look present in every home), and a
    config read that raises also claims nothing — a corrupt config on a shared
    board must never widen this home's claim scope silently (#113620).
    """
    try:
        from hermes_cli.config_effective import load_user_config_effective
        kanban = (load_user_config_effective(fail_closed=True) or {}).get("kanban", {})
    except Exception as exc:
        _kb._log.warning(
            "kanban: could not read kanban.dispatch_profiles (%s: %s) — "
            "this home claims no cards until the config is readable",
            type(exc).__name__, exc,
        )
        return frozenset()
    if not isinstance(kanban, Mapping) or "dispatch_profiles" not in kanban:
        return None
    raw = kanban["dispatch_profiles"]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        _kb._log.warning(
            "kanban: kanban.dispatch_profiles is present but empty — this home "
            "claims no cards; omit the key to allow any existing profile"
        )
        return frozenset()
    names = [str(n) for n in raw] if isinstance(raw, (list, tuple)) else str(raw).split(",")
    allowed = set()
    for n in names:
        try:
            allowed.add(normalize_profile_name(n))
        except ValueError:
            continue
    return frozenset(allowed)


def dispatch_profile_allowlist_summary() -> str:
    """Human-readable resolution of ``kanban.dispatch_profiles`` for this home.

    Surfaced by ``hermes kanban diagnostics`` so an operator on a shared board
    can see what a home believes it may claim (#113620): ``any`` (key absent),
    the sorted allowed names, or ``none (fail-closed: ...)``.
    """
    try:
        from hermes_cli.profiles import normalize_profile_name
    except Exception as exc:
        return f"none (fail-closed: profiles unavailable: {exc})"
    allowlist = _dispatch_profile_allowlist(normalize_profile_name)
    if allowlist is None:
        return "any"
    if allowlist:
        return ", ".join(sorted(allowlist))
    return ("none (fail-closed: kanban.dispatch_profiles is present but names no valid "
            "profile, or the config could not be read — omit the key to allow any)")


def _has_spawnable(conn: sqlite3.Connection, status: str) -> bool:
    rows = conn.execute(
        "SELECT DISTINCT assignee FROM tasks "
        "WHERE status = ? AND assignee IS NOT NULL AND claim_lock IS NULL",
        (status,),
    ).fetchall()
    if not rows:
        return False
    profile_exists = _profile_exists_fn()
    if profile_exists is None:
        # Can't introspect — assume spawnable, preserve legacy behavior.
        return True
    return any(profile_exists(row["assignee"]) for row in rows)


def has_spawnable_ready(conn: sqlite3.Connection) -> bool:
    """True iff a ready+assigned+unclaimed task maps to a real Hermes profile.

    Lets health telemetry tell "stuck" (``0 spawned`` with spawnable work) from
    "correctly idle" (only control-plane lanes waiting on ``claim_task``). Falls
    back to "any assigned" when ``profile_exists`` is unimportable.
    """
    return _has_spawnable(conn, "ready")


def has_spawnable_review(conn: sqlite3.Connection) -> bool:
    """:func:`has_spawnable_ready` for the review column."""
    return _has_spawnable(conn, "review")


def review_dispatch_enabled() -> bool:
    """Whether review tasks dispatch automatically. Default true (Hermes ships
    ``sdlc-review``); operators disable it for human-only review boards.
    """
    try:
        from hermes_cli.config import load_config
        return bool((load_config() or {}).get("kanban", {}).get("review_dispatch", True))
    except Exception:
        return True


# Memory-aware dispatch guard: an uncapped board once OOM'd a 1 GiB host. Two
# safeguards — a memory-DERIVED default cap when none is configured
# (``resolve_max_in_progress``) and a live memory-PRESSURE guard inside the
# tick (``_memory_pressure_level``) because a static cap can't see other
# tenants. Both fail open: non-Linux / read error → no cap / "unknown".

# Assumed per-worker footprint for the derived cap; deliberately conservative
# so the cap errs toward fewer workers on small VMs.
#
# 2026-11-10 (t_28090196): the per-worker footprint is now the SHARED, MEASURED
# number from ``hermes_cli.memory_budget`` (1400 MiB, measured 1343-1375 MiB on
# the homelab host) instead of a local 512 MiB guess. The 512 number understated
# the real footprint by ~2.7x, so the derived cap of 8 was never achievable and
# the two sides of the worker lifecycle disagreed: the cap here assumed 512
# MiB/worker while ``tools.process_registry._worker_memory_max_bytes()`` set
# each worker's cgroup limit with no awareness of how many workers would run.
# See ``hermes_cli/memory_budget`` for the full invariant.
MEMORY_GUARD_MB_PER_WORKER = _memory_budget.MEMORY_GUARD_MB_PER_WORKER

# Derived default bounds: never below 2 (smallest VM must still progress),
# never above 8 (more fan-out must be explicit in config).
DERIVED_MAX_IN_PROGRESS_FLOOR = _memory_budget.DERIVED_MAX_IN_PROGRESS_FLOOR
DERIVED_MAX_IN_PROGRESS_CEILING = _memory_budget.DERIVED_MAX_IN_PROGRESS_CEILING


def _system_memory_sample() -> dict:
    """Best-effort system memory snapshot (KiB values), ``{}`` when unknown.

    Local import keeps ``kanban_db`` importable without the gateway package.
    Module-level indirection is also the test seam — conftest patches this to
    ``{}`` so results don't depend on the CI runner's live memory.
    """
    try:
        from gateway.lifecycle_ledger import sample_memory
        return sample_memory() or {}
    except Exception:
        return {}


def derive_default_max_in_progress(sample: Optional[Mapping[str, Any]] = None) -> Optional[int]:
    """Memory-derived default for ``kanban.max_in_progress`` when unset.

    ``floor(budget / per_worker_limit)`` clamped to ``[FLOOR, CEILING]``, where
    ``budget = MEMORY_BUDGET_FRACTION x MemTotal`` and ``per_worker_limit`` is the
    shared per-worker footprint from ``hermes_cli.memory_budget``.

    Returns ``None`` (no cap) when total memory is unknown, so macOS/Windows dev
    machines are unaffected.

    The derivation order is deliberate: the per-worker limit is PRIMARY (a worker
    must never be too tight to run) and the cap is DERIVED from it, so
    ``workers x per_worker`` always fits inside the host budget.
    """
    if sample is None:
        sample = _system_memory_sample()
    total_kib = sample.get("mem_total_kib")
    if isinstance(total_kib, bool) or not isinstance(total_kib, int) or total_kib <= 0:
        return None
    host_bytes = total_kib * 1024
    return _memory_budget.effective_max_workers(host_bytes)


def resolve_max_in_progress(configured: Optional[int]) -> Optional[int]:
    """Effective global concurrency cap: explicit config wins, else the
    memory-derived default. All config-parsing callers route through this so
    both paths agree.
    """
    if configured is not None:
        return configured
    return derive_default_max_in_progress()


def configured_max_in_progress() -> Optional[int]:
    """Read ``kanban.max_in_progress`` from config, or None when unset/invalid.

    Shared so every dispatch entry point agrees on "explicitly configured": a
    positive integer wins, anything else falls through to the derived default.
    """
    try:
        from hermes_cli.config import load_config_readonly
        raw = (load_config_readonly() or {}).get("kanban", {}).get("max_in_progress")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        ival = int(raw)
    except (TypeError, ValueError):
        return None
    return ival if ival >= 1 else None


def count_running_tasks(conn: sqlite3.Connection) -> int:
    """Number of tasks in ``status='running'``.

    Used by the multi-board sweep to count OTHER boards' workers against the
    host-level budget — the memory-derived cap bounds the machine, not the
    board. Fails open to 0 so a broken board doesn't brick dispatch on healthy ones.
    """
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = 'running'"
            ).fetchone()[0]
        )
    except Exception:
        return 0


def count_running_tasks_other_boards(board: Optional[str] = None) -> int:
    """Total ``running`` tasks across every board EXCEPT ``board``.

    Caps bound the HOST, but each board's tick only sees its own DB; without
    this a derived cap of N gets multiplied by the number of active boards.
    Boards are matched by resolved DB path, so ``HERMES_KANBAN_DB`` (pins every
    board to one file) yields 0. Fails open per board.
    """
    try:
        current_path = str(_kb.kanban_db_path(board=board).expanduser().resolve())
    except Exception:
        current_path = None
    try:
        boards = _kb.list_boards(include_archived=False)
    except Exception:
        return 0
    total = 0
    for meta in boards:
        slug = meta.get("slug") or _kb.DEFAULT_BOARD
        try:
            path = _kb.kanban_db_path(board=slug).expanduser()
            resolved = str(path.resolve())
            if current_path is not None and resolved == current_path:
                continue
            if not path.exists():
                continue
            other = _kbc.connect(board=slug)
            try:
                total += count_running_tasks(other)
            finally:
                with contextlib.suppress(Exception):
                    other.close()
        except Exception:
            continue
    return total


def _memory_pressure_level(sample: Optional[Mapping[str, Any]] = None) -> str:
    """Classify system memory pressure: ok/elevated/critical/unknown.

    Reuses :func:`gateway.memory_status.classify_pressure` so "critical" matches
    the dashboard banner and lifecycle-ledger OOM heuristics. ``unknown``
    (non-Linux, read failure) imposes no restriction — never brick dispatch
    where /proc is unavailable.
    """
    if sample is None:
        sample = _system_memory_sample()
    if not sample:
        return "unknown"
    try:
        from gateway.memory_status import classify_pressure
        return classify_pressure(sample.get("mem_available_kib"), sample.get("mem_total_kib"))
    except Exception:
        return "unknown"


def dispatch_once(
    conn: sqlite3.Connection,
    *,
    spawn_fn=None,
    ttl_seconds: Optional[int] = None,
    dry_run: bool = False,
    max_spawn: Optional[int] = None,
    max_in_progress: Optional[int] = None,
    failure_limit: int = DEFAULT_FAILURE_LIMIT,
    stale_timeout_seconds: int = 0,
    board: Optional[str] = None,
    default_assignee: Optional[str] = None,
    max_in_progress_per_profile: Optional[int] = None,
    reconcile_orphans: bool = True,
) -> DispatchResult:
    """Run one dispatcher tick under the board's single-writer lock.

    Wraps :func:`_dispatch_once_locked` in the non-blocking :func:`_dispatch_tick_lock`
    so two dispatchers on one ``kanban.db`` never race a write tick on WAL
    frames. The loser returns an empty ``DispatchResult`` with
    ``skipped_locked=True`` and writes nothing; the lock is keyed on the
    resolved DB path so unrelated boards tick in parallel.

    Side effect: ``deploy_guard.check_deploy_branch()`` runs on every tick
    (gated by ``HERMES_DEPLOY_GUARD``, default ``warn``). When the running
    tree is on a non-canonical branch the dispatcher logs a structured
    WARNING + writes a stderr banner. The 2026-11-16 incident this guards
    against: the live tree sat on a feature branch whose merge had clobbered
    the respawn-guard quota/auth split, so 15 cards parked under
    ``blocker_auth`` with an untripped breaker (t_3d00480e). The guard is
    intentionally never fatal by default — a stalled board is worse than a
    drifted one — but the visible warning surfaces the drift within one tick
    instead of after the fix has silently reverted. Set
    ``HERMES_DEPLOY_GUARD=strict`` to raise ``DeployBranchDriftError``.
    """
    # The deploy-branch guard must be able to FAIL LOUD: in ``strict`` mode a
    # drifted tree raises ``DeployBranchDriftError`` and that must propagate
    # out of ``dispatch_once`` so the tick is visibly refused rather than
    # silently running the wrong code (t_3d00480e, AC5).
    #
    # Only the guard's own *import* failure is swallowed: a missing or
    # unparseable ``hermes_cli.deploy_guard`` must never block a tick, because
    # a broken guard is a tooling problem, not evidence of drift.
    try:
        from hermes_cli.deploy_guard import check_deploy_branch
    except Exception:  # health: allow BLE001 S110 -- a guard import / parse failure must never block a tick
        # A guard import / parse failure must never block a tick.
        check_deploy_branch = None
    if check_deploy_branch is not None:
        check_deploy_branch()

    def _locked_tick() -> DispatchResult:
        return _dispatch_once_locked(
            conn,
            spawn_fn=spawn_fn,
            ttl_seconds=ttl_seconds,
            dry_run=dry_run,
            max_spawn=max_spawn,
            max_in_progress=max_in_progress,
            failure_limit=failure_limit,
            stale_timeout_seconds=stale_timeout_seconds,
            board=board,
            default_assignee=default_assignee,
            max_in_progress_per_profile=max_in_progress_per_profile,
            reconcile_orphans=reconcile_orphans,
        )

    try:
        db_path = _kb.kanban_db_path(board=board)
    except Exception:
        # Must not lose the tick — fall through to an unguarded dispatch.
        result = _locked_tick()
        _kb._fire_dispatch_tick_hook(result, board=board, dry_run=dry_run)
        return result
    with _kbc._dispatch_tick_lock(db_path) as held:
        if not held:
            result = DispatchResult(skipped_locked=True)
        else:
            result = _locked_tick()
            # Still under the dispatch lock: periodic PASSIVE WAL checkpoint.
            _kbc._maybe_checkpoint_wal(conn, db_path)
    # Lock released. Fire the tick observer strictly OUTSIDE the critical
    # section: a slow subscriber must never stall a sibling dispatcher's tick.
    _kb._fire_dispatch_tick_hook(result, board=board, dry_run=dry_run)
    return result


def _call_spawn_fn(spawn_fn, task: Task, workspace: str, board: Optional[str]) -> Optional[int]:
    """Back-compat: older spawn_fn signatures (and test stubs) accept only
    ``(task, workspace)``; pass ``board`` only when the callable supports it."""
    import inspect
    try:
        sig = inspect.signature(spawn_fn)
        if "board" in sig.parameters:
            return spawn_fn(task, workspace, board=board)
        return spawn_fn(task, workspace)
    except (TypeError, ValueError):
        return spawn_fn(task, workspace)


def _fail_retired_assignee(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    assignee: str,
    result: DispatchResult,
    *,
    lane: str,
    dry_run: bool,
) -> bool:
    """Surface a card whose assignee is an explicitly RETIRED profile name.

    A retired profile (operator-declared in ``kanban.retired_assignees``) is
    not a control-plane lane: nothing will ever claim the card, so parking it
    in the silent ``skipped_nonspawnable`` bucket strands it in ``ready``
    forever with no board evidence and no journal trace — exactly what
    happened to 22 cards under the dead ``vision`` label (kanban card
    t_252663de).

    Instead:
      * append a distinct ``assignee_retired`` board event naming the profile,
      * log a WARNING (visible in the gateway journal), and
      * park the card ``blocked`` with ``block_kind='needs_input'`` so it
        surfaces on the board as needing a human.

    A dry run writes nothing. Returns False (no spawn slot consumed).
    """
    task_id = row["id"]
    reason = (
        f"assignee {assignee!r} is a RETIRED profile (kanban.retired_assignees) — "
        f"no worker will ever claim this card; reassign it to a live profile "
        f"or to the human lane"
    )
    if dry_run:
        return False

    _kb._log.warning(
        "kanban dispatch: card %s assigned to RETIRED profile %r — parking as "
        "blocked/needs_input instead of silently skipping it",
        task_id, assignee,
    )
    with _kb.write_txn(conn):
        # Write the event once per distinct (assignee) so a repeated tick does
        # not append a row every minute — same discipline as the
        # ``skipped_nonspawnable`` event above (#101015).
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,)).fetchone()
        payload = {"assignee": assignee, "reason": reason}
        if (last is None or last["kind"] != "assignee_retired"
                or last["payload"] != _kb._json_or_null(payload)):
            _kb._append_event(conn, task_id, "assignee_retired", payload)
    # ``block_task`` owns the status/kind transition and the ``blocked``
    # audit event; a card that is already blocked (or gone) is a no-op.
    _kb.block_task(conn, task_id, reason=reason, kind="needs_input")
    result.auto_blocked.append(task_id)
    return False


def _dispatch_lane_task(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    assignee: str,
    result: DispatchResult,
    *,
    lane: str,
    dry_run: bool,
    ttl_seconds: Optional[int],
    board: Optional[str],
    failure_limit: int,
    spawn_fn,
    per_profile_cap: Optional[int],
    per_profile_running: dict[str, int],
) -> bool:
    """Guard, claim, resolve the workspace and spawn one ready/review row.
    Returns True when a spawn slot was consumed (real or ``dry_run``); every
    skip is recorded on ``result``.
    """
    task_id = row["id"]
    # Non-profile assignees (control-plane lanes that pull via ``claim_task``)
    # would fail ``hermes -p <assignee>`` at startup and loop ready→crash→ready
    # forever. Bucketed apart from skipped_unassigned: the operator cannot fix
    # it by assigning a profile, and health telemetry suppresses "stuck" for it.
    profile_exists = _profile_exists_fn()
    if profile_exists is not None and not profile_exists(assignee):
        # A RETIRED profile name is not a lane. Nobody will ever claim these
        # cards, so the silent bucket strands them in ``ready`` forever — the
        # defect behind kanban card t_252663de, where a label left over from
        # the 2026-10-05 ``vision`` retirement stranded 22 cards over six
        # weeks. The operator names the retired profiles explicitly in
        # ``kanban.retired_assignees``; those get a loud, board-visible
        # failure instead of the silent skip.
        if _kra.is_retired_assignee(assignee):
            return _fail_retired_assignee(
                conn, row, assignee, result, lane=lane, dry_run=dry_run,
            )
        result.skipped_nonspawnable.append(task_id)
        # Per-task diagnostic so ``show``/``tail`` name the missing profile instead of leaving
        # the card in ``ready`` with zero board evidence (#122422). Unlike a respawn guard the
        # condition never expires on its own, so write it once: a repeat only when something
        # else happened on the card since (reassign, comment) — not one row per tick forever,
        # and not one row per foreign home per tick on a shared board (#101015).
        if not dry_run:
            with _kb.write_txn(conn):
                last = conn.execute(
                    "SELECT kind, payload FROM task_events WHERE task_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1", (task_id,)).fetchone()
                if (last is None or last["kind"] != "skipped_nonspawnable"
                        or last["payload"] != _kb._json_or_null({"assignee": assignee})):
                    _kb._append_event(conn, task_id, "skipped_nonspawnable", {"assignee": assignee})
        return False
    # Per-profile cap: one profile's local model / API quota / browser pool
    # must not be overwhelmed by a fan-out even with global headroom.
    if per_profile_cap is not None:
        current = per_profile_running.get(assignee, 0)
        if current >= per_profile_cap:
            result.skipped_per_profile_capped.append((task_id, assignee, current))
            return False
    guard_reason = check_respawn_guard(conn, task_id, lane=lane)
    if guard_reason is not None:
        result.respawn_guarded.append((task_id, guard_reason))
        # Event so ``hermes kanban tail`` shows why the task looks stuck.
        # Honour kanban.default_assignee: when the dispatcher hits an unassigned ready task and an
        # operator-configured fallback exists, persist the assignment and proceed. This removes the
        # dashboard footgun where a task created without an assignee parks in 'ready' forever even though
        # the operator's intent ("default") was perfectly clear (#27145). Mutating the row (not just the
        # in-memory view) keeps diagnostics and the board state consistent: the task is now legitimately
        # owned by ``kanban.default_assignee``, not "unassigned but secretly routed".
        #
        # Write ONCE per (reason, bound) rather than once per tick. A card that is
        # legitimately parked (``quota_parked`` — the provider's own stated reset
        # time can be an hour out) or in a bounded cooldown used to write one row
        # per dispatcher tick for the whole park: 1,045 rows on each of three
        # aquabutler cards, 30+ rows/hour on cards whose state never changed.
        # That is the event storm, and it is what grew the homelab board DB to
        # 131MB. The dedupe mirrors ``skipped_nonspawnable`` above: emit the row
        # when the reason changes, when the bounding deadline changes, or when
        # something else happened on the card since — so ``tail`` still shows
        # WHY the card looks stuck, and a repeat is not one row per tick forever.
        if not dry_run:
            with _kb.write_txn(conn):
                payload = {
                    "reason": guard_reason,
                    "until": _guard_bound_deadline(conn, task_id, guard_reason),
                }
                last = conn.execute(
                    "SELECT kind, payload FROM task_events WHERE task_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (last is None or last["kind"] != "respawn_guarded"
                        or last["payload"] != _kb._json_or_null(payload)):
                    _kb._append_event(conn, task_id, "respawn_guarded", payload)
        return False

    def _count_spawn(name: str) -> None:
        # Later rows in this tick respect the per-profile cap; subsequent
        # ticks re-query from the DB.
        if per_profile_cap is not None and name:
            per_profile_running[name] = per_profile_running.get(name, 0) + 1

    if dry_run:
        result.spawned.append((task_id, assignee, ""))
        _count_spawn(assignee)
        return True
    claim = _kb.claim_review_task if lane == "review" else _kb.claim_task
    claimed = claim(conn, task_id, ttl_seconds=ttl_seconds)
    if claimed is None:
        return False
    try:
        resolved_branch_name = None
        if claimed.workspace_kind == "worktree":
            workspace, resolved_branch_name = _kbw._resolve_worktree_workspace(claimed, board=board)
        else:
            workspace = _kbw.resolve_workspace(claimed, board=board)
    except Exception as exc:
        if _record_task_failure(
            conn, claimed.id, f"workspace: {exc}",
            outcome="spawn_failed", failure_limit=failure_limit, release_claim=True, end_run=True,
        ):
            result.auto_blocked.append(claimed.id)
        return False
    _kbw.set_workspace_path(conn, claimed.id, str(workspace))
    if claimed.workspace_kind == "worktree":
        _kbw.set_branch_name(conn, claimed.id, resolved_branch_name or (claimed.branch_name or "").strip() or f"wt/{claimed.id}")
    _kbw._maybe_emit_scratch_tip(conn, claimed.id, claimed.workspace_kind)
    if lane == "review":
        # Force-load sdlc-review; the kanban lifecycle is already in every
        # worker's system prompt via KANBAN_GUIDANCE.
        claimed.skills = list(dict.fromkeys([*(claimed.skills or []), "sdlc-review"]))
    try:
        pid = _call_spawn_fn(spawn_fn if spawn_fn is not None else _default_spawn, claimed, str(workspace), board)
        if pid:
            _set_worker_pid(conn, claimed.id, int(pid), run_id=claimed.current_run_id, claim_lock=claimed.claim_lock)
            # Remember which run this pid belongs to, so a reaped exit status can
            # be attributed to it instead of to a recycled pid.
            _remember_spawned_worker_run(int(pid), claimed.current_run_id)
        # Fires AFTER the PID (when reported) is durably persisted. Best-effort.
        _kb._fire_worker_spawned_hook(conn, claimed, str(workspace), pid, board=board)
        # consecutive_failures is deliberately NOT reset here: resetting on
        # spawn would let a task that keeps timing out loop forever. Cleared
        # only on successful completion (complete_task).
        result.spawned.append((claimed.id, claimed.assignee or "", str(workspace)))
        _count_spawn(claimed.assignee)
        return True
    except Exception as exc:
        from tools.process_registry import RestartSafeScopeUnavailable

        # The host refused the spawn (no restart-safe scope): nothing about the
        # card ran, so it must not spend the card's retry budget (#114720).
        infrastructure = isinstance(exc, RestartSafeScopeUnavailable)
        if infrastructure:
            _kb._log.warning("kanban dispatcher: spawn of %s deferred, host cannot place the worker: %s", claimed.id, exc)
        if _record_task_failure(
            conn, claimed.id, str(exc),
            outcome="spawn_failed", failure_limit=failure_limit, release_claim=True, end_run=True,
            infrastructure=infrastructure,
        ):
            result.auto_blocked.append(claimed.id)
        return False


def _apply_default_assignee(
    conn: sqlite3.Connection, task_id: str, assignee: str, *, dry_run: bool,
) -> bool:
    """Persist ``kanban.default_assignee`` on an unassigned ready row.

    Mutating the row keeps board state honest: the task is legitimately owned
    by the default, not "unassigned but secretly routed". ``dry_run`` reports
    without writing. Returns False when the write failed.
    """
    if dry_run:
        return True
    try:
        with _kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET assignee = ? WHERE id = ? "
                "AND (assignee IS NULL OR assignee = '')",
                (assignee, task_id),
            )
            _kb._append_event(
                conn, task_id, "assigned",
                {"assignee": assignee, "source": "kanban.default_assignee"},
            )
    except Exception:
        _kb._log.debug(
            "kanban dispatch: failed to apply default_assignee=%r to task %s",
            assignee, task_id, exc_info=True,
        )
        return False
    return True


def _run_reclaim_phase(
    conn: sqlite3.Connection,
    result: DispatchResult,
    *,
    stale_timeout_seconds: int,
    failure_limit: int,
    reconcile_orphans: bool,
    board: Optional[str] = None,
) -> None:
    """Reclaim stale/orphaned/crashed/timed-out running tasks, then promote."""
    reap_worker_zombies()
    result.reaped_terminal_workers = reap_terminal_workers(conn)
    result.reclaimed = _kb.release_stale_claims(conn, failure_limit=failure_limit)
    if reconcile_orphans:
        result.reconciled_orphans = reconcile_orphaned_running(conn)
        result.reconciled_invalid_status = reconcile_invalid_status(conn)
    result.stale = detect_stale_running(conn, stale_timeout_seconds=stale_timeout_seconds)
    result.crashed = detect_crashed_workers(conn, board=board)
    # Side-channel attributes (see detect_crashed_workers); rate-limited tasks
    # went back to ``ready`` and the respawn guard defers them until quota clears.
    result.auto_blocked.extend(getattr(detect_crashed_workers, "_last_auto_blocked", []))
    result.rate_limited.extend(getattr(detect_crashed_workers, "_last_rate_limited", []))
    result.quota_parked.extend(getattr(detect_crashed_workers, "_last_quota_parked", []))
    # The rate-limit retry budget is evaluated BOARD-WIDE, not only against
    # workers that died in this sweep. A card already sitting in ``ready``
    # with a full consecutive rate-limit streak must still be PARKED —
    # otherwise the budget only bounds the NEXT loop and a card that is
    # already over budget stays dispatchable forever.
    rate_limit_candidates = _rate_limit_candidates(conn)
    if rate_limit_candidates:
        result.quota_parked.extend(_account_rate_limits(conn, rate_limit_candidates))
    result.timed_out = enforce_max_runtime(conn)
    result.promoted = _kb.recompute_ready(conn, failure_limit=failure_limit)
    # Auto-promote ``scheduled`` rows whose SCHEDULED_UNTIL marker has elapsed
    # (see kanban_db.promote_expired_scheduled). One tick in the reclaim phase
    # so the promotions land before the dispatch lane considers ready work this
    # tick — a 60s gap is the documented acceptance criterion (t_76ca260a /
    # t_e9e31d10).
    schedule_result = _kb.promote_expired_scheduled(conn)
    result.scheduled_promoted = schedule_result["promoted"]
    result.scheduled_promotion_deferred = list(schedule_result["deferred"])
    if result.scheduled_promoted or result.scheduled_promotion_deferred:
        _kb._log.info(
            "kanban dispatch: %d scheduled card(s) promoted on elapsed "
            "SCHEDULED_UNTIL, %d deferred (resume precondition present)",
            result.scheduled_promoted, len(result.scheduled_promotion_deferred),
        )


def _tick_spawn_budget(
    conn: sqlite3.Connection,
    result: DispatchResult,
    *,
    max_spawn: Optional[int],
    max_in_progress: Optional[int],
    board: Optional[str],
) -> tuple[bool, Optional[int]]:
    """``(may_spawn, spawn_budget)`` for this tick; ``budget None`` = uncapped.

    ``max_spawn`` is a live per-board concurrency cap (running + this tick's
    spawns), not a per-tick budget — a per-tick reading would grow concurrency
    by N every tick. ``max_in_progress`` is a HOST-level cap: running workers on
    every other board count against the same budget, else N boards multiply the
    cap by N — exactly the fan-out the memory-derived default exists to prevent.
    """
    # Count already-running tasks so max_spawn enforces concurrency, not a
    # per-tick budget: "running" tasks stay running until the worker makes a terminal
    # board call (kanban_complete/kanban_block/kanban_request_review) or the TTL reclaims them.
    running_count = 0
    spawn_budget: Optional[int] = None
    if max_spawn is not None or max_in_progress is not None:
        running_count = count_running_tasks(conn)

    # Both ready and review loops consume from the same budget.
    if max_spawn is not None:
        if running_count >= max_spawn:
            # The board is AT its per-board concurrency cap. This is correct
            # back-pressure, not a broken dispatcher — but a zero-spawn tick
            # here is indistinguishable from a stuck one unless the reason is
            # recorded, so record it (#t_076e0b7e).
            result.concurrency_capped = "max_spawn"
            return False, None
        spawn_budget = max_spawn - running_count

    if max_in_progress is not None:
        total_running = running_count + count_running_tasks_other_boards(board)
        if total_running >= max_in_progress:
            result.concurrency_capped = "max_in_progress"
            return False, None
        remaining = max_in_progress - total_running
        if spawn_budget is None or spawn_budget > remaining:
            spawn_budget = remaining

    # Memory-pressure guard: a static cap can't see the host's actual state.
    # critical -> spawn nothing this tick; elevated -> at most one new worker.
    # Reclaim/promotion already ran, so bookkeeping stays live; deferred tasks
    # wait for a later tick. "unknown" imposes no restriction.
    pressure = _memory_pressure_level()
    if pressure == "critical":
        result.memory_pressure = pressure
        _kb._log.warning(
            "kanban dispatch: system memory pressure is critical; "
            "spawning no new workers this tick (deferred, not dropped)"
        )
        return False, None
    if pressure == "elevated":
        result.memory_pressure = pressure
        if spawn_budget is None or spawn_budget > 1:
            _kb._log.warning(
                "kanban dispatch: system memory pressure is elevated; "
                "limiting to at most 1 new worker this tick"
            )
            spawn_budget = 1
    return True, spawn_budget


def _lane_rows(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    """Unclaimed rows of one lane in dispatch order."""
    return conn.execute(
        "SELECT id, assignee FROM tasks "
        f"WHERE status = '{status}' AND claim_lock IS NULL "
        "ORDER BY priority DESC, created_at ASC"
    ).fetchall()


def _any_spawnable_review(
    conn: sqlite3.Connection,
    review_rows: list[sqlite3.Row],
    *,
    per_profile_cap: Optional[int] = None,
    per_profile_running: Optional[dict[str, int]] = None,
) -> bool:
    """Mirror review dispatch gates before reserving ready-lane capacity.

    Unavailable profile metadata retains the historic fail-open behavior. A
    review row that :func:`_dispatch_lane_task` would refuse this tick — its
    assignee already at the per-profile cap, or respawn-guarded — cannot
    consume the reservation, so it must not withhold capacity from an
    otherwise ready task (one such row would pin ``ready_budget`` to 0).
    """
    if not review_rows:
        return False
    profile_exists = _profile_exists_fn()
    running = per_profile_running or {}
    for row in review_rows:
        assignee = row["assignee"]
        if not assignee:
            continue
        if profile_exists is not None and not profile_exists(assignee):
            continue
        if per_profile_cap is not None and running.get(assignee, 0) >= per_profile_cap:
            continue
        if check_respawn_guard(conn, row["id"], lane="review") is None:
            return True
    return False


def _resolve_default_assignee(default_assignee: Optional[str]) -> Optional[str]:
    """``kanban.default_assignee`` when it names a real profile this home may
    claim (``kanban.dispatch_profiles`` gated, same predicate as the spawn
    gate). Otherwise ``None`` so an unassigned shared-board card is never
    written to. When the profiles module isn't importable trust the
    operator's config: the downstream check still buckets a missing profile
    as nonspawnable."""
    name = (default_assignee or "").strip() or None
    if name:
        profile_exists = _profile_exists_fn()
        if profile_exists is not None and not profile_exists(name):
            return None
    return name


# The dispatch lock has been released here. Fire the tick observer strictly OUTSIDE the single-writer
# critical section (#56066 sweeper finding / #64231 disposition): a slow subscriber must never extend the
# lock hold and stall a sibling dispatcher's tick.
def _dispatch_once_locked(
    conn: sqlite3.Connection,
    *,
    spawn_fn=None,
    ttl_seconds: Optional[int] = None,
    dry_run: bool = False,
    max_spawn: Optional[int] = None,
    max_in_progress: Optional[int] = None,
    failure_limit: int = DEFAULT_FAILURE_LIMIT,
    stale_timeout_seconds: int = 0,
    board: Optional[str] = None,
    default_assignee: Optional[str] = None,
    max_in_progress_per_profile: Optional[int] = None,
    reconcile_orphans: bool = True,
) -> DispatchResult:
    """One dispatcher tick: reclaim stale/crashed running tasks, promote
    todo -> ready, then atomically claim each spawnable ready/review row and
    call ``spawn_fn(task, workspace_path, board) -> Optional[int]``, recording
    the PID so later ticks catch crashes before the TTL. Cap semantics:
    :func:`_tick_spawn_budget`."""
    result = DispatchResult()
    _run_reclaim_phase(
        conn, result, stale_timeout_seconds=stale_timeout_seconds,
        failure_limit=failure_limit, reconcile_orphans=reconcile_orphans, board=board,
    )
    may_spawn, spawn_budget = _tick_spawn_budget(
        conn, result, max_spawn=max_spawn, max_in_progress=max_in_progress, board=board,
    )
    if not may_spawn:
        return result

    ready_rows = _lane_rows(conn, "ready")
    # Review rows are enumerated up front so the budget split can see whether
    # review work exists at all.
    review_rows = _lane_rows(conn, "review") if review_dispatch_enabled() else []
    # Per-profile cap. Deferred tasks go to skipped_per_profile_capped, not
    # skipped_unassigned — "busy, retry later" differs from "needs routing".
    # Resolved BEFORE the review reservation so the reservation can see which
    # review rows the lane loop would refuse this tick.
    per_profile_cap = max_in_progress_per_profile if (
        # Per-profile concurrency cap (#21582): when set, track how many workers each assignee already has
        # in flight, and refuse to spawn when this would push that assignee past the cap. Prevents fan-out
        # workloads from melting a single profile's local model / API quota / browser pool while leaving
        # other profiles idle.
        isinstance(max_in_progress_per_profile, int)
        and max_in_progress_per_profile > 0
    ) else None
    per_profile_running: dict[str, int] = {}
    if per_profile_cap is not None:
        for prow in conn.execute(
            "SELECT assignee, COUNT(*) AS n FROM tasks "
            "WHERE status = 'running' AND assignee IS NOT NULL "
            "GROUP BY assignee"
        ):
            per_profile_running[prow["assignee"]] = int(prow["n"])
    # Review-lane reservation: the ready loop runs first and would otherwise
    # consume the ENTIRE shared budget, starving reviews under a sustained ready
    # backlog. When spawnable review work exists and there is any budget, hold
    # one slot back.
    ready_budget = spawn_budget
    if spawn_budget is not None and spawn_budget > 0 and _any_spawnable_review(
        conn, review_rows,
        per_profile_cap=per_profile_cap, per_profile_running=per_profile_running,
    ):
        ready_budget = max(spawn_budget - 1, 0)
    lane_kwargs: dict[str, Any] = dict(
        dry_run=dry_run, ttl_seconds=ttl_seconds, board=board,
        failure_limit=failure_limit, spawn_fn=spawn_fn,
        per_profile_cap=per_profile_cap, per_profile_running=per_profile_running,
    )
    default_assignee = _resolve_default_assignee(default_assignee)
    spawned = 0
    for row in ready_rows:
        if ready_budget is not None and spawned >= ready_budget:
            break
        row_assignee = row["assignee"]
        if not row_assignee:
            # Honour kanban.default_assignee so an unassigned task doesn't
            # park in 'ready' forever.
            if not default_assignee or not _apply_default_assignee(
                conn, row["id"], default_assignee, dry_run=dry_run,
            ):
                result.skipped_unassigned.append(row["id"])
                continue
            row_assignee = default_assignee
            result.auto_assigned_default.append(row["id"])
        if _dispatch_lane_task(conn, row, row_assignee, result, lane="ready", **lane_kwargs):
            spawned += 1

    # A review agent (sdlc-review) approves (→ done) or requests changes
    # (→ ready/todo). Review spawns share max_spawn with ready tasks. The loop
    # checks the FULL shared ``spawn_budget`` — the reservation above caps the
    # ready lane, it grants no extra capacity here.
    for row in review_rows:
        if spawn_budget is not None and spawned >= spawn_budget:
            break
        if not row["assignee"]:
            result.skipped_unassigned.append(row["id"])
            continue
        if _dispatch_lane_task(conn, row, row["assignee"], result, lane="review", **lane_kwargs):
            spawned += 1
    return result


def _positive_int(value: Any, default: int, *, minimum: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _module_hermes_argv() -> list[str]:
    """Interpreter-bound Hermes CLI invocation (``hermes_cli.main`` is the
    console-script target — there is no top-level ``hermes`` package)."""
    return [sys.executable, "-m", "hermes_cli.main"]


def _provision_worktree_install_state(task: Task, workspace: str) -> None:
    """Give a worktree worker the dependency environment its worktree lacks.

    A worktree worker imports ``hermes_cli`` from its OWN worktree: for
    ``python -m``, ``sys.path[0]`` is the cwd, and the cwd outranks the pinned
    ``PYTHONPATH``. The install key hashes the checkout path, so the worktree is a
    distinct install with no ``facts.json`` of its own, and PM's store Python --
    which owns no dependencies -- refuses the process: "no dependency environment is
    committed for this install". The worker dies before it does any work
    (t_boot_defect_619cbb; ~64 burned spawns on the isolation probe).

    Two layers close that, and this is the one that reaches a worktree cut before
    the other:

    * the CODE-level borrow -- the worktree's own ``pm`` resolves its owner's
      committed generation -- which only a worktree carrying that fix has;
    * the DATA-level borrow written HERE, by the dispatcher, which works whatever
      ``pm`` the worktree carries: the worktree's install state points at the
      owner's generation.

    Never fatal: a worktree that cannot be provisioned still starts, and fails at
    boot with PM's own message -- which is the behaviour this fixes, not a worse one.
    """
    if getattr(task, "workspace_kind", None) != "worktree":
        return
    if not workspace:
        return
    root = Path(workspace)
    if not root.is_dir():
        return
    try:
        from pm.environments import provision_borrowed_install_state

        provision_borrowed_install_state(root)
    except Exception as exc:  # pragma: no cover  # health: allow BLE001 -- a failed provision must degrade, not fail the dispatch; the worker still starts and reports PM's own missing-install message
        # `_kb._log` is this module's logger idiom (see every other call site in
        # this file): a bare `logger` is NOT defined here, so naming one would
        # raise NameError inside the handler and kill the dispatch.
        _kb._log.warning(
            "kanban worker: could not provision install state for %s: %s", root, exc
        )


def _absolute_hermes_path(path: str) -> str:
    """Return an absolute filesystem path for a resolved Hermes shim."""
    expanded = os.path.expanduser(path)
    return expanded if os.path.isabs(expanded) else os.path.abspath(expanded)


def _looks_like_path(value: str) -> bool:
    """Return true when a command override is an explicit path, not a name."""
    expanded = os.path.expanduser(value)
    return (
        expanded.startswith("~")
        or os.path.isabs(expanded)
        or bool(os.path.dirname(expanded))
        or "\\" in expanded
        or bool(re.match(r"^[A-Za-z]:", expanded))
    )


def _is_windows_batch_shim(path: str) -> bool:
    """Return true for Windows shell/batch shims that should not be argv[0]."""
    return path.lower().endswith((".cmd", ".bat"))


def _path_search_names(command: str) -> list[str]:
    """Return executable names to try for an unqualified command."""
    if not _kb._IS_WINDOWS or os.path.splitext(command)[1]:
        return [command]
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    return [command + ext for ext in raw.split(";") if ext]


def _safe_which_no_cwd(command: str) -> Optional[str]:
    """Resolve a bare command from PATH without implicit current-dir search.

    On Windows ``shutil.which`` may search the current directory before PATH
    for bare names — unsafe for a dispatcher. Only explicit PATH entries are
    considered; empty / ``.`` entries are skipped.
    """
    for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_dir or raw_dir == ".":
            continue
        directory = os.path.expanduser(raw_dir)
        for name in _path_search_names(command):
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and (_kb._IS_WINDOWS or os.access(candidate, os.X_OK)):
                return candidate
    return None


def _hermes_path_argv(path: str) -> list[str]:
    """argv for a resolved Hermes executable path. Windows batch shims
    (``.cmd``/``.bat``) are unsafe as argv[0] because the argument vector
    includes task-derived values; prefer the module form."""
    if _kb._IS_WINDOWS and _is_windows_batch_shim(path):
        return _module_hermes_argv()
    return [_absolute_hermes_path(path)]


def _resolve_hermes_argv() -> list[str]:
    """Resolve the ``hermes`` invocation as argv for ``Popen``: ``$HERMES_BIN``
    (path-like -> absolute; bare names keep PATH semantics, never a
    same-directory file), then the running interpreter's ``sys.executable -m
    hermes_cli.main`` (exactly this install; also covers shim-less cron,
    systemd ``User=``, launchd), then ``which("hermes")`` (Windows: safe PATH
    search, batch shims fall back to the module form) only when ``hermes_cli``
    is not importable. The module argv must win over PATH: a PATH-first lookup
    lets an attacker-planted ``hermes`` shadow the running install (#111569).
    Mirrors ``gateway.run._resolve_hermes_bin``; local because ``hermes_cli``
    sits below ``gateway`` in the dependency order.
    """
    import importlib.util
    import shutil

    env_bin = os.environ.get("HERMES_BIN", "").strip()
    if env_bin:
        if _looks_like_path(env_bin):
            return _hermes_path_argv(env_bin)
        resolved_env_bin = _safe_which_no_cwd(env_bin)
        if resolved_env_bin:
            return _hermes_path_argv(resolved_env_bin)
        return _module_hermes_argv()

    try:
        if importlib.util.find_spec("hermes_cli") is not None:
            return _module_hermes_argv()
    except Exception:
        pass

    hermes_bin = _safe_which_no_cwd("hermes") if _kb._IS_WINDOWS else shutil.which("hermes")
    if hermes_bin:
        return _hermes_path_argv(hermes_bin)
    return _module_hermes_argv()


def _worker_terminal_timeout_env(
    max_runtime_seconds: Optional[int],
    current_timeout: Optional[str],
) -> Optional[str]:
    """Return a worker-scoped TERMINAL_TIMEOUT override, if needed.

    When ``max_runtime_seconds`` exceeds the terminal tool's default timeout,
    raise only the child's default so a long command isn't killed by the
    generic terminal default first.
    """
    if max_runtime_seconds is None:
        return None
    try:
        runtime = int(max_runtime_seconds)
    except (TypeError, ValueError):
        return None
    if runtime <= 0:
        return None

    desired = max(1, runtime - KANBAN_TERMINAL_TIMEOUT_GRACE_SECONDS)
    try:
        existing = int(str(current_timeout).strip()) if current_timeout else 0
    except (TypeError, ValueError):
        existing = 0
    if existing >= desired:
        return None
    return str(desired)


@contextlib.contextmanager
def _worker_profile_scope(hermes_home: str, *, bind_home: bool = True):
    """Bind an assigned profile's runtime scope (secrets + terminal policy, optionally home) for
    one dispatch-side read or spawn-env build.

    The dispatcher runs detached from any turn, so nothing binds a profile for it: ``load_config``,
    the toolset probes' ``get_secret`` reads and ``build_subprocess_env``'s passthrough resolution
    all fall back to the LAUNCH profile's ambient ``os.environ`` / ``TERMINAL_*``. Binding was
    previously conditional on ``is_multiplex_active()``, so on a single-profile host a worker for
    profile B was built entirely from the dispatcher's own environment.

    ``bind_home=False`` for the spawn-env build: which variables may cross into a child is the
    DISPATCHER's ``terminal.env_passthrough`` policy (#109494, read through the home override) —
    only their VALUES come from the assignee's scope, so that branch binds the secret scope alone.
    Toolset resolution binds the home and the terminal policy, as it always has.

    The secret mapping is never widened: a profile that is not this process's own home gets its own
    ``.env`` + external sources ONLY, while the launch home keeps its established
    env-over-``.env`` precedence (``launch_secret_scope``) so systemd / ``op run`` injection still
    resolves for a standalone dispatcher.
    """
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import get_process_hermes_home, reset_hermes_home_override, set_hermes_home_override
    from tools.terminal_scope import install_profile_terminal_scope, reset_terminal_scope
    from tui_gateway.launch_profile_policy import launch_secret_scope, launch_terminal_env

    home = Path(hermes_home)
    is_launch_home = str(home.resolve()) == str(Path(get_process_hermes_home()).resolve())
    home_token = secret_token = terminal_token = None
    try:
        home_token = set_hermes_home_override(str(home)) if bind_home else None
        secret_token = set_secret_scope(
            launch_secret_scope(home) if is_launch_home else build_profile_secret_scope(home),
            profile_home=None if is_launch_home else str(home))
        terminal_token = install_profile_terminal_scope(
            home, env_overlay=launch_terminal_env() if is_launch_home else None) if bind_home else None
        yield
    finally:
        if terminal_token is not None:
            reset_terminal_scope(terminal_token)
        if secret_token is not None:
            reset_secret_scope(secret_token)
        if home_token is not None:
            reset_hermes_home_override(home_token)


def _resolve_worker_cli_toolsets(hermes_home: Optional[str]) -> Optional[list[str]]:
    """Return the assigned profile's effective CLI toolsets for a worker.

    Resolved at dispatch time and passed as an explicit ``--toolsets`` pin so
    worker startup cannot fall back to a stale root/active-profile config or a
    profile whose top-level ``toolsets`` is only the kanban orchestrator
    surface. ``model_tools`` still appends the task-scoped kanban lifecycle
    tools when ``HERMES_KANBAN_TASK`` is set.
    """
    if not hermes_home:
        return None
    try:
        from hermes_cli.config import load_config
        from hermes_cli.tools_config import _get_platform_tools

        with _worker_profile_scope(hermes_home):
            cfg = load_config()
            toolsets = sorted(_get_platform_tools(cfg, "cli"))
        return toolsets or None
    except Exception as exc:
        _kb._log.debug(
            "kanban worker: could not resolve CLI toolsets for HERMES_HOME=%r (%s)",
            hermes_home,
            exc,
        )
        return None


_retagged_workspace_roots: set[str] = set()

def _retag_legacy_worker_sessions(workspaces_root_path: str) -> None:
    """Reclaim pre-tag worker rows in state.db so they leave the session lists.

    Best-effort: the durable gate is ``state_meta`` in
    ``retag_kanban_worker_sessions``; the in-process set avoids reopening
    state.db on every spawn. A tick must never fail because a session DB was
    busy or missing.
    """
    if workspaces_root_path in _retagged_workspace_roots:
        return
    try:
        from hermes_state_registry import acquire, release_or_close

        # Inside the gateway the dispatcher shares the process's registry handle; a bare
        # SessionDB() here was one more writer connection on the same state.db (#100896).
        db = acquire()
        try:
            db.retag_kanban_worker_sessions(workspaces_root_path)
        finally:
            release_or_close(db)
        _retagged_workspace_roots.add(workspaces_root_path)
    except Exception as exc:
        _kb._log.debug("kanban worker: legacy session retag skipped (%s)", exc)


def _worker_argv(task: Task, profile_arg: str, hermes_home: Optional[str]) -> list[str]:
    """The profile owner executes; this subprocess only waits for its receipt."""
    import sys
    return [sys.executable, "-m", "hermes_cli.kanban_worker_client"]


# ---------------------------------------------------------------------------
# Worker log redaction + filesystem-hygiene defense (t_ad15582c).
#
# Kanban worker logs captured raw subprocess stdout/stderr; live Infisical
# machine-identity client secrets and Cloudflare tokens leaked into plaintext
# on disk in a group-readable file under a board subdir. ``_RedactingLog`` wraps
# the stdout sink and scrubs every line through
# ``agent.redact.redact_sensitive_text`` + a credential-labeled-hex pass
# before the bytes hit disk. ``_ensure_owner_only_perms`` chmods the per-task
# log to 0600 and its dir to 0700 at open time, so a future umask drift can't
# reopen the group-readable hole.
#
# Ported from ``canonical-deploy`` (commits 1e9a1d8297 / a75b0369c8) onto the
# live branch, whose worker-spawn mechanism differs: the live branch spawns
# ``hermes_cli.kanban_worker_client`` rather than the old in-process
# ``hermes -p <profile> --cli`` argv, so the canonical hunk cannot be
# cherry-picked verbatim (it conflicts on the rewritten ``_worker_argv``).
# The redaction is anchored on the SAME seam both branches share --
# ``_open_worker_log`` -- so the guarantee is identical
# (t_3d00480e, AC6).
# ---------------------------------------------------------------------------


class _RedactingLog(io.IOBase):
    """File-like wrapper around the worker's stdout sink.

    Buffers partial writes; flushes one full line at a time through
    ``_scrub_worker_log_line`` so a credential that straddles two writes is
    caught when the newline arrives. The trailing partial line (no newline yet)
    is flushed on ``close()`` so the last bytes are never lost.

    The redactor is wrapped in a try/except: a crash in ``agent.redact``
    falls through and the line is written unscrubbed. Dropping the line on a
    redactor crash would silently break the audit trail; surfacing the bytes
    unscrubbed keeps evidence intact and lets the next operator notice the
    redactor regression.

    Inherits from ``io.IOBase`` so ``subprocess.Popen`` accepts it as a stdout
    file handle (Pyright otherwise rejects a bare custom class on the type
    signature ``_FILE = int | IO[Any] | None``).
    """

    def __init__(self, sink):
        self._sink = sink
        self._buffer = ""
        self._closed = False

    def writable(self):
        return True

    def write(self, data):  # type: ignore[override]
        if self._closed:
            return 0
        if isinstance(data, (bytes, bytearray)):
            try:
                data = data.decode("utf-8", errors="replace")
            except Exception:  # health: allow BLE001 -- undecodable bytes must not kill the log sink; we pass the bytes through rather than lose the audit trail
                # totally undecodable bytes: pass through as-is so we don't lose signal
                try:
                    return self._sink.write(bytes(data))
                except Exception:  # health: allow BLE001 -- the sink is already broken; a second failure has nowhere left to go but the return value
                    return 0
        elif not isinstance(data, str):
            data = str(data)
        self._buffer += data
        # flush complete lines immediately; keep the trailing partial in buffer
        while True:
            nl = self._buffer.find("\n")
            if nl < 0:
                break
            line = self._buffer[: nl + 1]
            self._buffer = self._buffer[nl + 1:]
            self._flush_line(line)
        return len(data)

    def _flush_line(self, line):
        scrubbed = _scrub_worker_log_line(line)
        payload = scrubbed.encode("utf-8", errors="replace")
        try:
            self._sink.write(payload)
        except Exception:  # health: allow BLE001 -- a broken log sink must not take down the worker it is logging
            return
        try:
            self._sink.flush()
        except Exception:  # health: allow BLE001 S110 -- flush is best-effort; the bytes are already written
            pass

    def flush(self):
        # partial-line buffer cannot meaningfully flush until a newline arrives;
        # ask the sink to flush whatever it has buffered downstream.
        try:
            self._sink.flush()
        except Exception:  # health: allow BLE001 S110 -- flush is best-effort
            pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._buffer:
            tail = self._buffer
            self._buffer = ""
            self._flush_line(tail)
        try:
            self._sink.flush()
        except Exception:  # health: allow BLE001 S110 -- close must not raise out of the worker log sink
            pass

    # subprocess.Popen inspects .fileno() when stdout isn't already a real fd.
    # Pass through so Popen can wire it up the same way it wired the raw file.
    def fileno(self):
        return self._sink.fileno()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


# Credential-labeled 64-hex blob: ``client-secret: <hex>``, ``CLIENT_SECRET=<hex>``,
# ``access_token: <hex>``, ``secret: <hex>``, ``--client-secret <hex>`` (CLI flag,
# no separator — Infisical ``--client-secret <hex>`` is the dominant leak shape
# in real worker logs), and ``"clientSecret": "<hex>"`` (JSON with camelCase
# suffix key — the upstream ``_JSON_FIELD_RE`` requires exact quoted match and
# misses ``clientSecret``). The keyword anchor keeps bare sha256 research
# fingerprints (``(sha256 9d1d30c2…)``) untouched — only hex under a
# credential-shaped label is masked. The hex class is bounded to exactly 64
# chars so a long path or uuid never matches; an extra hex character
# (``g``, ``h``, …) disqualifies the match.
_CREDENTIAL_LABEL_KEYWORDS = (
    r"client[-_]?secret"            # client-secret / client_secret / clientSecret
    r"|access[-_]?token"            # access-token / access_token / accessToken
    r"|api[-_]?secret"              # api-secret / api_secret / apiSecret
    r"|secret[-_]?key"              # secret-key / secret_key / secretKey
    r"|secret"
    r"|token"
)
# Separator set: ``=`` / ``:`` / whitespace (CLI flag style) / ``":`` (JSON).
# Capture the actual separator (``sep``) so the substitution preserves the
# original shape (``client-secret: 3e76e…`` vs ``client-secret=3e76e…``).
_CREDENTIAL_LABEL_HEX_RE = re.compile(
    rf"(?P<key>\b(?:{_CREDENTIAL_LABEL_KEYWORDS})\b)"
    r"(?P<sep>\s*[:=]\s*|\s+|\"\s*:\s*\")"
    r"(?P<hex>[0-9a-f]{64})"
    r"|(?P<qhex>[\"\'\`])"            # any quoted 64-char hex blob: credential-shaped,
    r"(?P<qhexval>[0-9a-f]{64})"      # independent of the preceding keyword (catches
    r"(?P=qhex)",                     # shell ``CSEC="<hex>"``, ``Values:`<hex>``, etc.)
    re.IGNORECASE,
)


def _scrub_worker_log_line(line: str) -> str:
    """Two-pass scrub: upstream ``redact_sensitive_text`` first, then the
    credential-labeled-hex pass. ``redact_sensitive_text`` covers the generic
    cases (``cfut_…`` tokens, ``*_PASSWORD=…`` assignments, Bearer headers);
    this function adds the targeted ``client-secret: <hex>`` shape that the
    upstream regex suite doesn't carry (hyphen-delimited label with colon
    separator + optional backticks).
    """
    # first pass: generic redaction (covers cfut_, *_PASSWORD=*** Bearer headers, etc.)
    try:
        from agent.redact import redact_sensitive_text
        line = redact_sensitive_text(line)
    except Exception:  # health: allow BLE001 S110 -- redactor crash -> fall through with the raw line; better to log unscrubbed evidence than to silently drop the audit trail
        # redactor crash -> fall through with the raw line; better to log
        # unscrubbed evidence than to silently drop the audit trail
        pass
    # second pass: credential-labeled 64-hex blob
    def _sub(m):
        # alternative branch: any quoted 64-char hex (no preceding keyword needed)
        if m.group("qhex") is not None:
            quote = m.group("qhex")
            hex_blob = m.group("qhexval")
            return f"{quote}{hex_blob[:6]}…{hex_blob[-4:]}{quote}"
        # primary branch: credential keyword + separator + hex
        key = m.group("key")
        sep = m.group("sep")
        hex_blob = m.group("hex")
        # head=6, tail=4 keeps a non-reusable but recognizable fingerprint;
        # preserve the original separator (``:``, ``=``, whitespace, ``":``)
        # so the rendered line still parses cleanly downstream.
        return f"{key}{sep}{hex_blob[:6]}…{hex_blob[-4:]}"
    line = _CREDENTIAL_LABEL_HEX_RE.sub(_sub, line)
    return line


def _ensure_owner_only_perms(log_dir, log_path):
    """Chmod the per-task log to 0600 and its dir to 0700 (idempotent).

    Defense-in-depth: ``_open_worker_log`` opens the file with the OS umask,
    which on this host defaults to ``0022`` (group-writable). Forcing 0700/0600
    here closes the group/world-readable hole that previously leaked plaintext
    credentials into board logs. Both calls are tolerant: a vanished dir or
    file (race with rotation, GC) silently no-ops rather than crash the spawn.
    """
    try:
        os.chmod(log_dir, 0o700)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        pass
    except OSError:
        pass
    try:
        os.chmod(log_path, 0o600)
    except (FileNotFoundError, PermissionError):
        pass
    except OSError:
        pass


_CREDENTIAL_LABEL_KEYWORDS = (
    r"client[-_]?secret"            # client-secret / client_secret / clientSecret
    r"|access[-_]?token"            # access-token / access_token / accessToken
    r"|api[-_]?secret"              # api-secret / api_secret / apiSecret
    r"|secret[-_]?key"              # secret-key / secret_key / secretKey
    r"|secret"
    r"|token"
)
# Separator set: ``=`` / ``:`` / whitespace (CLI flag style) / ``":`` (JSON).
# Capture the actual separator (``sep``) so the substitution preserves the
# original shape (``client-secret: 3e76e…`` vs ``client-secret=3e76e…``).
_CREDENTIAL_LABEL_HEX_RE = re.compile(
    rf"(?P<key>\b(?:{_CREDENTIAL_LABEL_KEYWORDS})\b)"
    r"(?P<sep>\s*[:=]\s*|\s+|\"\s*:\s*\")"
    r"(?P<hex>[0-9a-f]{64})"
    r"|(?P<qhex>[\"\'\`])"            # any quoted 64-char hex blob: credential-shaped,
    r"(?P<qhexval>[0-9a-f]{64})"      # independent of the preceding keyword (catches
    r"(?P=qhex)",                     # shell ``CSEC="<hex>"``, ``Values:`<hex>``, etc.)
    re.IGNORECASE,
)


def _open_worker_log(task: Task, board: Optional[str]):
    """Append-mode per-task log (a re-run on unblock appends, never overwrites),
    rotated first. Anchored at the board root (not the shared kanban root) so
    `hermes kanban log` reads its own file and boards sharing task ids don't
    collide.

    The returned file handle is wrapped in ``_RedactingLog`` so every line is
    scrubbed before it reaches disk, and the dir + log are chmod'd to 0700/0600
    at open time so a future umask drift can't reopen the group-readable hole
    (t_ad15582c).
    """
    log_dir = _kb.worker_logs_dir(board=board)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{task.id}.log"
    from hermes_cli.kanban_worker_log import rotate_worker_log, worker_log_rotation_config
    rotate_worker_log(log_path, *worker_log_rotation_config())
    raw = open(log_path, "ab")
    _ensure_owner_only_perms(log_dir, log_path)
    return _RedactingLog(raw)


def _restart_safe_worker_argv(task: Task, command: list[str]) -> list[str]:
    """Wrap a systemd-hosted dispatcher's worker in the shared restart-safe scope.

    Kanban workers are long-lived agentic runs that outlive the dispatcher
    tick, so they never take cron's degraded mode under the managed gateway:
    ``require_restart_safe_scope=True`` makes the helper raise
    ``RestartSafeScopeUnavailable`` there (an infrastructure spawn failure the
    dispatcher does not charge to the card). Under any other systemd unit
    (``Type=oneshot`` dispatch timers, #113612) ``outlives_parent=True`` gets the
    worker its own scope so the unit's cgroup teardown cannot kill it.
    """
    from tools.process_registry import restart_safe_gateway_child_argv

    if task.current_run_id is None:
        # Outside managed systemd this is harmless, but a managed dispatch must
        # never mint an untraceable worker.  Check topology through the shared
        # helper first, using a placeholder suffix that cannot be launched.
        dispatch = restart_safe_gateway_child_argv(
            command,
            unit_suffix=f"kanban-{task.id}-run-missing",
            require_restart_safe_scope=True,
            outlives_parent=True,
        )
        if dispatch.mode != "in_process":
            raise RuntimeError(
                "cannot create restart-safe systemd scope for Kanban worker: "
                "the claimed task has no current run id"
            )
        return command

    return restart_safe_gateway_child_argv(
        command,
        unit_suffix=f"kanban-{task.id}-run-{task.current_run_id}",
        require_restart_safe_scope=True,
        outlives_parent=True,
    ).argv


def _default_spawn(task: Task, workspace: str, *, board: Optional[str] = None) -> Optional[int]:
    """Fire-and-forget ``hermes -p <profile> chat -q ...`` subprocess.

    Returns the child's PID so the dispatcher can detect crashes before the
    claim TTL expires; completion is still observed via the worker's own
    ``complete`` / ``block`` transitions. ``board`` pins the child's
    ``HERMES_KANBAN_DB`` / ``HERMES_KANBAN_BOARD`` / workspaces_root to the
    board the task was claimed from, so workers cannot see other boards.
    """
    if not task.assignee:
        raise ValueError(f"task {task.id} has no assignee")

    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    profile_arg = normalize_profile_name(task.assignee)

    from agent.secret_scope import is_multiplex_active
    from tools.environments.local import _is_routed_home, build_subprocess_env, strip_launch_profile_env

    try:
        profile_home = resolve_profile_env(profile_arg)
    except FileNotFoundError:
        # No profile dir (isolated test fixtures) — the CLI resolves it from
        # HERMES_PROFILE (set below) instead.
        profile_home = None

    # Scrub for a ROUTED home, not only under multiplex: the authority test is "does this worker act
    # for another profile", exactly as served_profile_child_env decides it (tools/environments/local.py).
    # Gating on the gateway-wide flag left B's worker inheriting the dispatcher's own OPENAI_API_KEY and
    # systemd-injected tokens on every single-profile host.
    routed = bool(profile_home) and _is_routed_home(profile_home)
    # build_subprocess_env's secret scrub resolves terminal.env_passthrough vars through get_secret(),
    # which without a bound scope reads the LAUNCH profile's ambient environment for a worker spawned
    # on B's behalf (and raises under multiplex) — so bind B's secret scope around the build.
    with (_worker_profile_scope(profile_home, bind_home=False) if profile_home
          else contextlib.nullcontext()):
        env = build_subprocess_env(
            scrub_secrets=is_multiplex_active() or routed,
            inherit_profile_home=True,
        )
    # The dispatcher is detached from every conversation; its worker must never
    # inherit routing mirrored by a previous gateway turn.
    from gateway.session_context import _VAR_MAP
    for key in _VAR_MAP:
        env.pop(key, None)

    # Inject HERMES_HOME so the worker reads the profile-scoped config.yaml:
    # without it the child's get_hermes_home() falls back to the DEFAULT
    # profile root because `hermes -p` applies its override before
    # hermes_constants is imported.
    if profile_home:
        env["HERMES_HOME"] = profile_home
        # A multiplexer dispatching for another profile must not hand it the launch
        # profile's .env settings / TERMINAL_* policy — a standalone dispatcher never would.
        strip_launch_profile_env(env, profile_home)
    if task.tenant:
        env["HERMES_TENANT"] = task.tenant
    env["HERMES_KANBAN_TASK"] = task.id
    env["HERMES_KANBAN_WORKSPACE"] = workspace
    # Tag the session `kanban` so session-browsing surfaces filter it out by
    # source instead of rendering one sidebar row per attempt.
    env["HERMES_SESSION_SOURCE"] = "kanban"
    # TERMINAL_CWD takes precedence over process cwd in file_tools and
    # build_context_files_prompt; without it relative writes land in the gateway
    # user's home and workers load the gateway's AGENTS.md. file_tools rejects
    # relative / sentinel values, so only set a real absolute directory.
    # Pin TERMINAL_CWD to the task's workspace so the worker's file tools and context-file loader anchor on
    # the workspace, not whatever cwd the dispatching gateway happened to export. The worker subprocess is
    # already launched with cwd=workspace, but TERMINAL_CWD takes precedence over the process cwd in both
    # file_tools._resolve_base_dir (#41312 — relative write_file paths were landing in the gateway user's
    # home) and build_context_files_prompt (#34619 — workers loaded the dispatching gateway's AGENTS.md
    # instead of the task's). Setting it to the workspace fixes both: the workspace is where the task's work
    # actually happens.
    if workspace and os.path.isabs(workspace) and os.path.isdir(workspace):
        env["TERMINAL_CWD"] = workspace
    if task.branch_name:
        env["HERMES_KANBAN_BRANCH"] = task.branch_name
    if task.current_run_id is not None:
        env["HERMES_KANBAN_RUN_ID"] = str(task.current_run_id)
    if task.claim_lock:
        env["HERMES_KANBAN_CLAIM_LOCK"] = task.claim_lock
    # Goal-loop mode (Ralph-style /goal judge loop in cli.py quiet-mode path).
    # Only set when enabled so non-goal tasks keep a clean env.
    if task.goal_mode:
        env["HERMES_KANBAN_GOAL_MODE"] = "1"
        if task.goal_max_turns is not None:
            env["HERMES_KANBAN_GOAL_MAX_TURNS"] = str(int(task.goal_max_turns))
    for var in ("TERMINAL_TIMEOUT", "TERMINAL_MAX_FOREGROUND_TIMEOUT"):
        override = _worker_terminal_timeout_env(task.max_runtime_seconds, env.get(var))
        if override is not None:
            env[var] = override
    # Pin the board DB + workspaces root so the worker's kanban paths still
    # match after `hermes -p` rewrites HERMES_HOME (symlink / Docker layouts).
    env["HERMES_KANBAN_DB"] = str(_kb.kanban_db_path(board=board))
    env["HERMES_KANBAN_WORKSPACES_ROOT"] = str(_kb.workspaces_root(board=board))
    # Board slug — defense-in-depth pin if a path is resolved without the
    # DB / workspaces env vars.
    env["HERMES_KANBAN_BOARD"] = _kb._normalize_board_slug(board) or _kb.get_current_board()
    # kanban_comment reads HERMES_PROFILE for its default author; `-p` alone
    # doesn't set the env var.
    env["HERMES_PROFILE"] = profile_arg
    # This is the grant boundary: the dispatcher assigned this new worker's task.
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
    env.pop(DELEGATED_CHILD_ENV_MARKER, None)
    # `--cli` is the highest-precedence TUI override; dropping HERMES_TUI covers
    # older hermes builds on PATH that predate the flag's precedence.
    env.pop("HERMES_TUI", None)

    cmd = _worker_argv(task, profile_arg, env.get("HERMES_HOME"))
    # The worker is `-m hermes_cli.kanban_worker_client`: Hermes itself, with no console-script
    # bootstrap. The routed-profile scrub above strips Hermes-owned PYTHONPATH entries (user
    # children must not see our tree), so a PYTHONPATH-launched dispatcher spawned a child that
    # died on `No module named 'hermes_cli'` before it ever reached the owner. Same pin as cron's
    # external worker (#112729): applied to the sanitized env, after every other decision stands.
    from cron.scheduler_worker_env import pin_hermes_tree_on_pythonpath
    env = pin_hermes_tree_on_pythonpath(env, Path(__file__).resolve().parent.parent)
    # A worktree worker imports hermes_cli from its OWN worktree (sys.path[0] is the
    # cwd, and cwd outranks the pinned PYTHONPATH). A worktree cut before the pm
    # borrow fix therefore resolves an install key with no facts.json, and PM's store
    # Python refuses the process: "no dependency environment is committed for this
    # install" -- the worker dies before it does any work (t_boot_defect_619cbb).
    # Provision the borrow as DATA so the worker boots whatever pm its worktree
    # carries.
    _provision_worktree_install_state(task, workspace)
    # A worker spawned by a managed systemd gateway must leave the gateway's
    # cgroup before startup; otherwise restarting the service kills the worker
    # that is performing the handoff.
    cmd = _restart_safe_worker_argv(task, cmd)
    from tools.process_registry import systemd_user_bus_env
    env = systemd_user_bus_env(env)
    log_f = _open_worker_log(task, board)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=workspace if os.path.isdir(workspace) else None,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,  # detached-spawn: ok — restart-safe kanban worker, must survive the dispatcher
            creationflags=subprocess.CREATE_NO_WINDOW if _kb._IS_WINDOWS else 0,
        )
    except FileNotFoundError:
        log_f.close()
        raise RuntimeError(
            "`hermes` executable not found on PATH. "
            "Install Hermes Agent or activate its venv before running the kanban dispatcher."
        )
    # Intentionally NOT closing log_f: the child keeps writing after return;
    # the OS-level FD stays open in the child until it exits.
    if _kb._IS_WINDOWS:
        _live_worker_procs[proc.pid] = proc
    return proc.pid


# ---------------------------------------------------------------------------
# Long-lived dispatcher daemon
# ---------------------------------------------------------------------------

def run_daemon(
    *,
    interval: float = 60.0,
    max_spawn: Optional[int] = None,
    failure_limit: int = DEFAULT_FAILURE_LIMIT,
    stop_event=None,
    on_tick=None,
) -> None:
    """Run the dispatcher in a loop until interrupted.

    Calls :func:`dispatch_once` every ``interval`` seconds; exits cleanly on
    SIGINT / SIGTERM so it is systemd-friendly. ``stop_event`` and ``on_tick``
    are test hooks. Each tick resolves ``kanban.max_in_progress`` exactly like
    the gateway dispatcher and ``hermes kanban dispatch`` — the standalone
    daemon must not be the one uncapped entry point.
    """
    import threading

    if stop_event is None:
        stop_event = threading.Event()

    def _handle(_signum, _frame):
        stop_event.set()

    # Install handlers only on the main thread — tests call this inline from
    # worker threads and signal() would raise there.
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, _handle)

    while not stop_event.is_set():
        try:
            # Re-resolved every tick (config load is mtime-cached) so operator
            # edits apply without a restart.
            max_in_progress = resolve_max_in_progress(configured_max_in_progress())
            with contextlib.closing(_kbc.connect()) as conn:
                res = dispatch_once(
                    conn,
                    max_spawn=max_spawn,
                    max_in_progress=max_in_progress,
                    failure_limit=failure_limit,
                )
            if on_tick is not None:
                with contextlib.suppress(Exception):
                    on_tick(res)
        except Exception:
            # Don't let any single tick kill the daemon.
            import traceback
            traceback.print_exc()
        stop_event.wait(timeout=interval)


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc
from hermes_cli import kanban_db_workspace as _kbw
from hermes_cli import kanban_retired_assignee as _kra
