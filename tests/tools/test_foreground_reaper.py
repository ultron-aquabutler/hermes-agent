"""Regression tests for the abandoned-foreground-call reaper (t_6d2ffed7).

The gateway's foreground registry was a *funnel* (drained only at process
exit), so a foreground tool call that was abandoned while the gateway kept
running left its process tree alive in the gateway's cgroup, charged against
``memory.high``/``memory.max``. That is how a ``git log --all`` tree lived for
11 h 40 m.

These tests pin the two properties that matter:
  * an abandoned tree is reaped,
  * a LIVE tree is never reaped (a false positive would kill healthy commands).
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.foreground_reaper import ForegroundReaper  # noqa: E402


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _descendants(root_pid: int) -> list[int]:
    res = subprocess.run(
        ["bash", "-c", f"ps -eo pid,ppid | awk '$2=={root_pid} {{print $1}}'"],
        capture_output=True, text=True,
    )
    return [int(x) for x in res.stdout.split() if x.strip().isdigit()]


class _FakeEnv:
    """Minimal environment stand-in for the reaper's kill path."""

    def __init__(self):
        self.killed = []

    def _kill_process(self, proc):
        self.killed.append(proc)


class _FakeProc:
    def __init__(self, pid: int):
        self.pid = pid
        self._returncode = None

    def poll(self):
        return self._returncode

    def kill(self):
        self._returncode = -9
        try:
            os.kill(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


import signal  # noqa: E402  (used by _FakeProc.kill)


def _spawn_isolated():
    """A child in its OWN process group, like the local backend really spawns.

    ``LocalEnvironment._run_bash`` uses ``start_new_session=True``, so the
    command leads its own group and the reaper can signal that group. A plain
    ``Popen`` would inherit the test runner's group, which the reaper
    deliberately refuses to signal (it is the reaper's own group) — so the
    tests must reproduce the real shape.
    """
    return subprocess.Popen(["sleep", "300"], start_new_session=True)


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _pid_alive(pid)


def test_abandoned_spawn_is_reaped():
    """A spawn whose waiter stopped reporting has its tree torn down."""
    reaper = ForegroundReaper(stale_seconds=0.05)
    proc = _spawn_isolated()
    env = _FakeEnv()
    spawn = reaper.register(env, proc, command="sleep 300")
    assert spawn is not None
    assert spawn.pid == proc.pid
    assert spawn.group_id == proc.pid  # leads its own group

    # The waiter abandons the call: no more heartbeats.
    spawn.last_heartbeat = time.monotonic() - 60

    reaped = reaper.sweep()
    assert len(reaped) == 1
    assert reaped[0].pid == proc.pid

    # The tree is gone and the registry no longer holds the entry.
    assert _wait_gone(proc.pid), "the abandoned tree survived the reap"
    assert reaper.live_count() == 0


def test_live_spawn_is_never_reaped():
    """A spawn whose waiter is still heartbeating is left alone.

    The stale window must comfortably exceed the heartbeat interval, or a
    healthy command looks abandoned between heartbeats.
    """
    reaper = ForegroundReaper(stale_seconds=30)
    proc = _spawn_isolated()
    env = _FakeEnv()
    spawn = reaper.register(env, proc, command="sleep 300")
    assert spawn is not None

    # The waiter is alive and heartbeating.
    for _ in range(5):
        reaper.heartbeat(proc)
        reaper.sweep()
        time.sleep(0.05)

    assert reaper.sweep() == [], "a live spawn was reaped"
    assert reaper.live_count() == 1
    assert _pid_alive(proc.pid), "a live spawn was killed"

    reaper.forget(proc)
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def test_forget_removes_the_entry():
    reaper = ForegroundReaper(stale_seconds=60)
    proc = _spawn_isolated()
    reaper.register(_FakeEnv(), proc)
    assert reaper.live_count() == 1
    reaper.forget(proc)
    assert reaper.live_count() == 0
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def test_sweep_never_reaps_a_fresh_heartbeat_even_with_an_injected_clock():
    """An injected future clock must not be able to reap a live spawn.

    The staleness decision is made against the REAL clock, so a caller that
    passes a fabricated ``now`` cannot turn a healthy command into a kill.
    """
    reaper = ForegroundReaper(stale_seconds=180)
    proc = _spawn_isolated()
    reaper.register(_FakeEnv(), proc)
    reaper.heartbeat(proc)

    reaped = reaper.sweep(now=time.monotonic() + 10_000)
    assert reaped == [], "an injected clock reaped a live spawn"
    assert reaper.live_count() == 1
    assert _pid_alive(proc.pid)

    reaper.forget(proc)
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def test_reaper_never_kills_its_own_process_group():
    """The reaper must not signal the group it is running in.

    A spawn that somehow shares the reaper's own process group must be left
    alone: signalling it would take down the gateway itself.
    """
    reaper = ForegroundReaper(stale_seconds=0.05)
    proc = subprocess.Popen(["sleep", "300"])  # inherits OUR group
    spawn = reaper.register(_FakeEnv(), proc)
    assert spawn is not None
    assert spawn.group_id == os.getpgrp()
    spawn.last_heartbeat = time.monotonic() - 60

    reaper.sweep()
    # The reaper (and therefore this test) is still running: signalling our
    # own group would have killed the test process.
    assert os.getpid() > 0
    reaper.forget(proc)
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def test_end_to_end_through_the_real_environment():
    """The real LocalEnvironment path registers with the reaper.

    This is the wiring test: if the registration in
    ``tools/environments/base.py`` were removed, the reaper would never see a
    foreground spawn and an abandoned tree would leak again.
    """
    import tools.foreground_reaper as fr
    from tools.environments.local import LocalEnvironment

    original = fr.REAPER
    reaper = ForegroundReaper(stale_seconds=60)
    fr.REAPER = reaper
    try:
        env = LocalEnvironment(cwd="/tmp", timeout=60)
        holder = {}

        def run():
            try:
                holder["result"] = env.execute("sleep 30", timeout=60)
            except Exception as exc:  # pragma: no cover - diagnostic only
                holder["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while reaper.live_count() == 0 and time.monotonic() < deadline:
            time.sleep(0.1)

        assert reaper.live_count() == 1, "the foreground spawn was never registered"
        spawn = reaper.snapshot()[0]
        assert spawn.pid and _pid_alive(spawn.pid)

        # The waiter's heartbeat keeps it fresh.
        time.sleep(2)
        age = time.monotonic() - spawn.last_heartbeat
        assert age < 60, "the waiter is not heartbeating"

        reaper.forget(spawn.proc)
    finally:
        fr.REAPER = original
