"""A worker's exit code is read from a RUN-SCOPED trailer, never a previous run's.

The per-task worker log is append-mode and SHARED by every run of the same card, so
"the last trailer in the log" is not necessarily the trailer of the run being classified.
A run that died SILENTLY (killed, OOM, no exit epilogue) leaves no trailer of its own, so
the sweep read the PREVIOUS run's trailer and booked a confident, wrong verdict -- a clean
``rc=0`` "protocol violation" for a run that never produced output. The false-success then
flatters the dispatcher's ``crashed=N`` counter.

These tests pin the run-scoped behaviour:

  A1  a stamped trailer is only read for the run it names;
  A2  a re-run whose predecessor wrote ``rc=0`` is NOT booked ``rc=0``;
  A3  a re-run that succeeds reports ITS OWN exit code, never the first run's;
  A4  legacy (unstamped) trailers still work when the log holds no stamped trailer;
  A5  the worker's last output is sliced to the run that wrote it.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import (
    KANBAN_WORKER_EXIT_TRAILER,
    exit_single_query,
    worker_exit_trailer,
)


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _write_log(tid: str, *lines: str) -> None:
    """Append ``lines`` to the shared per-task worker log (append-mode, one file per card)."""
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def _current_run_id(conn, tid: str) -> int:
    row = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()
    return int(row["current_run_id"])


def _claim_running(conn, tid: str, pid: int) -> int:
    """Put ``tid`` in ``running`` with a dead worker pid, as a crashed attempt leaves it.

    Claiming creates the run row, so the card's ``current_run_id`` is the run the
    worker would have been spawned for.
    """
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()
    return _current_run_id(conn, tid)


def _reclaim(conn, tid: str, pid: int) -> int:
    """Release the card and claim it again -- the shape of a crash followed by a re-run."""
    kb.reclaim_task(conn, tid, reason="test rerun")
    conn.commit()
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()
    return _current_run_id(conn, tid)


def _latest_run(conn, tid: str):
    return conn.execute(
        "SELECT outcome, error, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (tid,),
    ).fetchone()


# --- the reader -------------------------------------------------------------

def test_reader_ignores_a_trailer_written_by_another_run(kanban_home):
    """A1: a stamped trailer is only read for the run it names."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        run_id = _claim_running(conn, tid, 70001)
        _write_log(tid, "run one said hello", worker_exit_trailer(0, run_id="100"))

        # The log's trailer names run 100; the card's current run is something else.
        assert kbd._worker_log_exit_code(tid, run_id=100) == 0
        assert kbd._worker_log_exit_code(tid, run_id=run_id) is None


def test_reader_matches_the_trailer_of_the_run_it_is_evaluating(kanban_home):
    """A1: with several trailers, only the matching run's code comes back."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70002)
        _write_log(
            tid,
            "first run", worker_exit_trailer(0, run_id="100"),
            "second run", worker_exit_trailer(75, run_id="200"),
        )
        assert kbd._worker_log_exit_code(tid, run_id=100) == 0
        assert kbd._worker_log_exit_code(tid, run_id=200) == 75


def test_legacy_trailer_still_reads_when_no_stamped_trailer_exists(kanban_home):
    """A4: a log written before the run id was stamped keeps working.

    On the card's FIRST run the unstamped trailer is the only witness, so it is
    accepted -- refusing it would lose a real exit code for no gain.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70003)
        _write_log(tid, "old worker said something", f"{KANBAN_WORKER_EXIT_TRAILER}75")
        assert kbd._worker_log_exit_code(tid, run_id=1, runs_before=0) == 75


def test_a_legacy_trailer_is_refused_on_a_later_run(kanban_home):
    """A4: on a RE-RUN, an unstamped trailer belongs to an earlier run and is refused.

    The card has had more than one run, so the unstamped trailer in the shared log
    cannot be attributed to this run. Reporting it would be the false-success path
    the card is about; the honest answer is "this run left no exit evidence",
    which books it as a plain crash.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70014)
        _write_log(tid, "old worker said something", f"{KANBAN_WORKER_EXIT_TRAILER}0")
        assert kbd._worker_log_exit_code(tid, run_id=2, runs_before=1) is None


def test_stamped_trailer_overrides_a_legacy_one_in_the_same_log(kanban_home):
    """A4: once any stamped trailer exists, the stamp is authoritative."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70004)
        _write_log(
            tid,
            f"{KANBAN_WORKER_EXIT_TRAILER}0",
            "newer run", worker_exit_trailer(1, run_id="200"),
        )
        # The legacy rc=0 is NOT the answer for any run: it is unstamped.
        assert kbd._worker_log_exit_code(tid, run_id=999) is None
        assert kbd._worker_log_exit_code(tid, run_id=200) == 1


# --- the booking path -------------------------------------------------------

def test_a_rerun_is_not_booked_with_the_previous_runs_clean_exit(kanban_home):
    """A2: a card that crashed and was re-run must not be recorded as rc=0.

    The first run wrote ``rc=0``; the second run died SILENTLY (no trailer of its own,
    so no session marker and no output either). The old reader took the last trailer in
    the file -- the FIRST run's -- and booked a clean exit for a run that never even
    produced output. That is the false-success path, and it flatters ``crashed=N``.
    """
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        first_run = _claim_running(conn, tid, 70005)
        _write_log(tid, "first run output", worker_exit_trailer(0, run_id=str(first_run)))

        # The first run dies and is re-claimed as a new run.
        second_run = _reclaim(conn, tid, 70006)
        assert second_run != first_run

        kbd.detect_crashed_workers(conn)

        run = _latest_run(conn, tid)
        metadata = kb._json_dict(run["metadata"])
        # The silent second run is a plain crash -- NOT a clean exit from the first run.
        assert metadata.get("exit_code") != 0
        assert metadata.get("protocol_violation") is not True
        assert run["outcome"] == "crashed"


def test_a_rerun_reports_its_own_exit_code_not_the_first_runs(kanban_home):
    """A3: a card that crashed, was re-run and failed differently reports the SECOND code."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        first_run = _claim_running(conn, tid, 70007)
        _write_log(tid, "first run output", worker_exit_trailer(0, run_id=str(first_run)))

        second_run = _reclaim(conn, tid, 70008)
        _write_log(tid, "second run output", worker_exit_trailer(1, run_id=str(second_run)))

        kbd.detect_crashed_workers(conn)

        run = _latest_run(conn, tid)
        metadata = kb._json_dict(run["metadata"])
        assert metadata.get("exit_code") == 1
        assert metadata.get("exit_kind") == "nonzero_exit"


def test_the_sweep_bookings_match_the_runs_own_trailers(kanban_home):
    """A3: two cards, two logs -- each run is booked with ITS OWN trailer.

    The dispatcher log's ``crashed=N`` counter is derived from these exit codes, so the
    counter must reflect the per-run trailers and not the last trailer in each file.

    The rate-limited card is requeued rather than counted as a crash -- it is in the
    board, but not in the ``crashed`` set.
    """
    with kbc.connect() as conn:
        quiet = kb.create_task(conn, title="quiet", assignee="a")
        loud = kb.create_task(conn, title="loud", assignee="a")
        quiet_run = _claim_running(conn, quiet, 70009)
        loud_run = _claim_running(conn, loud, 70010)
        _write_log(quiet, "quiet run", worker_exit_trailer(1, run_id=str(quiet_run)))
        _write_log(loud, "loud run", worker_exit_trailer(75, run_id=str(loud_run)))

        crashed = kbd.detect_crashed_workers(conn)

        # The rate-limited card was requeued, not crashed.
        assert set(crashed) == {quiet}
        for tid, expected in ((quiet, 1), (loud, kb.KANBAN_RATE_LIMIT_EXIT_CODE)):
            metadata = kb._json_dict(_latest_run(conn, tid)["metadata"])
            assert metadata.get("exit_code") == expected


# --- the output slice -------------------------------------------------------

def test_the_worker_output_is_sliced_to_its_own_run(kanban_home):
    """A5: a run is not quoted the previous run's last words as its own."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70011)
        _write_log(
            tid,
            "the first run explained itself", worker_exit_trailer(0, run_id="100"),
            "the second run explained itself", worker_exit_trailer(0, run_id="200"),
        )
        assert "first run" in kbd._worker_final_output(tid, run_id=100)
        assert "first run" not in kbd._worker_final_output(tid, run_id=200)
        assert "second run" in kbd._worker_final_output(tid, run_id=200)


def test_a_silent_run_gets_no_previous_runs_output(kanban_home):
    """A5: a run with no trailer of its own is quoted nothing from the previous run."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _claim_running(conn, tid, 70012)
        _write_log(tid, "the first run explained itself", worker_exit_trailer(0, run_id="100"))
        assert kbd._worker_final_output(tid, run_id=999) == ""


# --- the writers ------------------------------------------------------------

def test_the_quiet_worker_stamps_its_trailer_with_the_run_id(monkeypatch, capsys):
    """The writer stamps the run id the dispatcher exported at spawn time."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "4242")
    with pytest.raises(SystemExit):
        exit_single_query(kb.KANBAN_RATE_LIMIT_EXIT_CODE)
    err = capsys.readouterr().err
    assert f"{KANBAN_WORKER_EXIT_TRAILER}{kb.KANBAN_RATE_LIMIT_EXIT_CODE} run=4242" in err


def test_the_trailer_without_a_run_id_stays_legacy_shaped(monkeypatch, capsys):
    """A worker with no run id in its environment still writes a readable trailer."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    with pytest.raises(SystemExit):
        exit_single_query(1)
    err = capsys.readouterr().err
    assert f"{KANBAN_WORKER_EXIT_TRAILER}1" in err
    assert " run=" not in err
