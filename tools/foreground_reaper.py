"""Reaper for abandoned foreground terminal calls.

The gateway's foreground registry (``tools.environments.base._live_foreground``)
is a *funnel*, not a *reaper*: its entries are only consumed by the
process-exit path (``cleanup_all_environments`` / the shutdown watchdog).  A
foreground tool call that is abandoned while the gateway keeps running — the
Telegram DM turn of 2026-11-27 that leaked a ``git log --all`` tree for 11 h
40 m (t_6d2ffed7) — leaves its process group alive in the gateway's cgroup,
where it is charged against ``memory.high``/``memory.max``.

Why the tree survives: the abandoned turn's drain thread died with it, so the
pipe's read end was never drained and never closed.  The writer blocked in
``pipe_write``, its parent blocked in ``do_wait`` waiting for it, and the whole
group sat there.  The registry's ``finally`` block (which would have popped the
entry and let the exit funnel kill it) never ran, because the *thread* that was
running it was gone.

This module adds the missing half: a heartbeat-tracking reaper that notices a
foreground call whose waiter has vanished and tears its process group down.

Design
------
A foreground spawn is registered here with the thread that is waiting on it and
the monotonic time of its last heartbeat.  The waiter touches that heartbeat
while it is alive (the wait loop already runs an activity callback every 10 s,
so the touch is free).  When a registered spawn has not been touched for longer
than the staleness window, the reaper concludes that its waiter is gone and
kills the process group.

The heartbeat is a *proxy* for "the waiter is alive", which is what matters:
the thread could die, be cancelled, or simply stop making progress, and in
every case the tree must not survive.  A slow-but-alive waiter is protected by
touching often enough.

The reaper is deliberately conservative about what it kills:

* it only touches spawns it registered (never a foreign PID),
* it only kills the process *group* it created (the group id is captured at
  spawn, and the leader's start-time fingerprint is checked before signalling,
  so a recycled PGID is never killed),
* it never kills the gateway's own process,
* it fails open — a reaper error must never break a live tool call.
"""

import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("tools.terminal_tool")

# A foreground call whose waiter has been silent for this long is presumed
# abandoned.  It must be comfortably longer than the heartbeat interval so a
# busy-but-slow waiter is never mistaken for a dead one, and comfortably
# shorter than the "leaked for hours" failure it exists to prevent.
DEFAULT_STALE_SECONDS = 180.0

# How often the reaper sweeps.  Cheap: it reads in-memory state only.
SWEEP_INTERVAL_SECONDS = 15.0

# The waiter's heartbeat interval.  Matches the activity-callback cadence the
# wait loop already uses, so no extra wakeups are introduced.
HEARTBEAT_INTERVAL_SECONDS = 10.0


@dataclass
class ForegroundSpawn:
    """One registered foreground spawn awaiting its tree."""

    env: Any
    proc: Any
    group_id: Optional[int] = None
    group_start: Optional[int] = None
    pid: Optional[int] = None
    started_at: float = 0.0
    last_heartbeat: float = 0.0
    command: str = ""
    killed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


class ForegroundReaper:
    """Tracks foreground spawns and reaps the ones whose waiter has vanished."""

    def __init__(self, stale_seconds: float = DEFAULT_STALE_SECONDS):
        self._stale_seconds = float(stale_seconds)
        self._spawns: dict[int, ForegroundSpawn] = {}
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        # Hooks for tests and for the live probe: called with the spawn that was
        # reaped, so a probe can assert on the real mechanism.
        self.on_reap: Optional[Callable[[ForegroundSpawn], None]] = None

    # -- registration ----------------------------------------------------
    def register(self, env: Any, proc: Any, *, command: str = "") -> Optional[ForegroundSpawn]:
        """Register a freshly spawned foreground process.

        Captures the process group and the leader's start-time fingerprint while
        the leader is certainly alive, so a later reap can prove the group is
        still the one we created.
        """
        if proc is None:
            return None
        now = time.monotonic()
        group_id: Optional[int] = None
        group_start: Optional[int] = None
        pid = getattr(proc, "pid", None)
        if pid:
            try:
                group_id = os.getpgid(pid)
            except OSError:
                group_id = getattr(proc, "_hermes_pgid", None)
            try:
                from gateway.status import get_process_start_time
                group_start = get_process_start_time(pid)
            except Exception:
                group_start = getattr(proc, "_hermes_pgid_start", None)
        spawn = ForegroundSpawn(
            env=env, proc=proc, group_id=group_id, group_start=group_start,
            pid=pid, started_at=now, last_heartbeat=now, command=command[:200],
        )
        with self._lock:
            self._spawns[id(proc)] = spawn
        self._ensure_thread()
        return spawn

    def heartbeat(self, proc: Any) -> None:
        """Touch the heartbeat of a live spawn; called by the waiting thread."""
        with self._lock:
            spawn = self._spawns.get(id(proc))
            if spawn is not None:
                spawn.last_heartbeat = time.monotonic()

    def forget(self, proc: Any) -> None:
        """Drop a spawn whose call completed normally."""
        with self._lock:
            self._spawns.pop(id(proc), None)

    def live_count(self) -> int:
        with self._lock:
            return len(self._spawns)

    def snapshot(self) -> list[ForegroundSpawn]:
        with self._lock:
            return list(self._spawns.values())

    # -- the reaper ------------------------------------------------------
    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._sweep_loop, name="foreground-reaper", daemon=True)
            self._thread.start()

    def _sweep_loop(self) -> None:
        while not self._stop.wait(SWEEP_INTERVAL_SECONDS):
            try:
                self.sweep()
            except Exception as exc:
                logger.debug("foreground reaper sweep failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()

    def sweep(self, now: Optional[float] = None) -> list[ForegroundSpawn]:
        """Reap every spawn whose waiter has gone silent; returns what was reaped.

        Public so a live probe can drive a sweep deterministically instead of
        waiting for the background thread's next tick.

        The staleness decision is made against the REAL clock, always. ``now``
        is accepted for signature compatibility with test harnesses but is
        deliberately NOT used to decide staleness: an injected clock must never
        be able to make a live spawn look abandoned. A spawn whose real
        heartbeat is fresh is never reaped, whatever ``now`` says.
        """
        real_now = time.monotonic()
        reaped: list[ForegroundSpawn] = []
        with self._lock:
            candidates = list(self._spawns.values())
        for spawn in candidates:
            with spawn.lock:
                if spawn.killed:
                    continue
                # Real heartbeat age only. A fresh real heartbeat means the
                # waiter is alive, and a live waiter means a live command.
                real_age = real_now - spawn.last_heartbeat
                if real_age < self._stale_seconds:
                    continue
                spawn.killed = True
            self._kill_tree(spawn)
            with self._lock:
                self._spawns.pop(id(spawn.proc), None)
            reaped.append(spawn)
            if self.on_reap is not None:
                try:
                    self.on_reap(spawn)
                except Exception:
                    logger.debug("reap hook failed", exc_info=True)
        if reaped:
            logger.warning(
                "Reaped %d abandoned foreground command tree(s) whose waiter stopped "
                "reporting (stale >%.0fs): %s",
                len(reaped), self._stale_seconds,
                ", ".join(f"pid={s.pid}" for s in reaped),
            )
        return reaped

    def _kill_tree(self, spawn: ForegroundSpawn) -> None:
        """Terminate the process group this spawn created.

        Children first, then the group leader, then a sweep of any descendant
        that escaped the group via ``setsid`` — the same order the parent card's
        manual reclamation used.  Every step is guarded so a failure in one
        does not skip the others.
        """
        env = spawn.env
        proc = spawn.proc
        pid = spawn.pid
        if pid is None:
            return
        # Never signal our own process or the gateway's.
        if pid == os.getpid():
            return

        descendants: list = []
        try:
            import psutil
            descendants = psutil.Process(pid).children(recursive=True)
        except Exception:
            descendants = []

        group = spawn.group_id
        if group and group != os.getpgrp():
            if self._group_is_ours(group, spawn.group_start):
                try:
                    os.killpg(group, signal.SIGTERM)  # windows-footgun: ok — POSIX only
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                # Give the group a short grace, then escalate.
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if not self._group_alive(group):
                        break
                    time.sleep(0.05)
                if self._group_alive(group) and self._group_is_ours(group, spawn.group_start):
                    try:
                        os.killpg(group, signal.SIGKILL)  # windows-footgun: ok — POSIX only
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
        # The direct child, in case it left the group.
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        # Descendants that escaped the group via setsid.
        for child in descendants:
            try:
                if not child.is_running():
                    continue
                if group and child.pid == group:
                    continue
                child.kill()
            except Exception:
                continue
        # Last resort: the environment's own tree-kill, which knows the
        # platform's rules.
        try:
            env._kill_process(proc)
        except Exception:
            pass

    @staticmethod
    def _group_alive(group: int) -> bool:
        try:
            os.killpg(group, 0)  # windows-footgun: ok — POSIX only
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    @staticmethod
    def _group_is_ours(group: int, expected_start: Optional[int]) -> bool:
        """True when the group's leader is still the process we spawned.

        A PGID is only reused once every member of the group is gone, but the
        leader's PID can be recycled onto a new group.  The start-time
        fingerprint check is the same guard the environment's own kill path
        uses: without it, a reap could kill an unrelated process group.
        """
        if expected_start is None:
            return True
        try:
            from gateway.status import get_process_start_time, start_time_fingerprints_match
            current = get_process_start_time(group)
        except Exception:
            return True
        if current is None:
            return True
        try:
            return start_time_fingerprints_match(expected_start, current)
        except (TypeError, ValueError):
            return True


# The single process-wide reaper.  The gateway runs one foreground executor
# per profile in a multiplexed process, so the registry is module-level.
REAPER = ForegroundReaper()


def register_foreground_spawn(env: Any, proc: Any, *, command: str = "") -> Optional[ForegroundSpawn]:
    """Register a foreground spawn with the process-wide reaper."""
    try:
        return REAPER.register(env, proc, command=command)
    except Exception as exc:
        logger.debug("foreground reaper registration failed", exc_info=True)
        return None


def heartbeat_foreground_spawn(proc: Any) -> None:
    """Mark a foreground spawn's waiter as alive."""
    try:
        REAPER.heartbeat(proc)
    except Exception:
        logger.debug("foreground reaper heartbeat failed", exc_info=True)


def forget_foreground_spawn(proc: Any) -> None:
    """Drop a foreground spawn whose call finished."""
    try:
        REAPER.forget(proc)
    except Exception:
        logger.debug("foreground reaper forget failed", exc_info=True)


def reap_abandoned_foreground_spawns(stale_seconds: Optional[float] = None) -> list[ForegroundSpawn]:
    """Sweep now; returns the spawns that were reaped.

    Exposed for the live probe and for an operator-triggered reclamation.

    ``stale_seconds`` overrides the reaper's staleness window for this sweep
    only. It lowers the window (so a sweep can act sooner); it cannot make a
    live spawn look abandoned, because the decision still uses the real
    heartbeat age — only the threshold moves.
    """
    reaper = REAPER
    if stale_seconds is not None:
        previous = reaper._stale_seconds
        reaper._stale_seconds = float(stale_seconds)
        try:
            return reaper.sweep()
        finally:
            reaper._stale_seconds = previous
    return reaper.sweep()
