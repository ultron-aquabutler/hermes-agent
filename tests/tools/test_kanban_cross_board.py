"""Cross-board kanban tool access for a dispatcher-spawned worker (t_53d7b5d8).

A dispatcher worker always runs with ``HERMES_KANBAN_DB`` pinned to its own
board. Before this fix the pinned path also overrode an explicit ``board=``
argument for every fenced caller, so inside a worker:

* ``kanban_show(board="other", task_id=...)`` reported a real card on the
  other board as missing (the read resolved to the worker's own board), and
* ``kanban_create(board="other", ...)`` filed the card on the worker's OWN
  board — a silent misroute, which is how the Cross-Agent Documentation
  Handoff lost cards.

The explicit board is now honoured for a dispatched worker. Two fences stay
exactly as they were:

* delegated children and their descendants (``HERMES_DELEGATED_CHILD_CONTEXT``)
  remain pinned to their own board and write-denied, and
* machine flows that enumerate boards (gateway notifier / watcher / dispatcher
  ticks) remain env-pin-first via ``pin_first_board_resolution()``.

These tests drive the real tool handlers, so the comment is written through
the tool's own path — never by hand-writing to ``task_comments``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """No ambient board pin: every test states the env it wants."""
    for var in (
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_HOME",
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_ATTACHMENTS_ROOT",
        "HERMES_DELEGATED_CHILD_CONTEXT",
    ):
        monkeypatch.delenv(var, raising=False)


def _seed_board(slug: str, workspace: Path) -> tuple[str, Path]:
    """Create ``slug`` with one card; return ``(task_id, db_path)``."""
    from hermes_cli import kanban_db_boards as boards

    boards.create_board(slug)
    conn = kbc.connect(board=slug)
    try:
        tid = kb.create_task(
            conn,
            title=f"card on {slug}",
            assignee="ultron",
            workspace_kind="scratch",
            workspace_path=str(workspace),
        )
    finally:
        conn.close()
    return tid, kb.kanban_db_path(board=slug)


def _comments(db_path: Path, task_id: str) -> list[str]:
    conn = kbc.connect(db_path=db_path)
    try:
        return [c.body for c in kb.list_comments(conn, task_id)]
    finally:
        conn.close()


def _tasks(db_path: Path) -> set[str]:
    conn = kbc.connect(db_path=db_path)
    try:
        return {row["title"] for row in conn.execute("SELECT title FROM tasks")}
    finally:
        conn.close()


def _pin_worker(monkeypatch, board_db: Path, task_id: str) -> None:
    """The dispatcher's own env injection, exactly as session_kanban.py mints it."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(board_db))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", board_db.parent.name)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)


def test_dispatched_worker_reads_a_card_on_another_board(monkeypatch, tmp_path):
    """kanban_show(board=...) must reach the board it names, not the pinned one."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    worker_tid, worker_db = _seed_board("worker-board", tmp_path / "ws-worker")
    other_tid, _other_db = _seed_board("other-board", tmp_path / "ws-other")
    _pin_worker(monkeypatch, worker_db, worker_tid)

    import tools.kanban_tools as kt

    # The worker's DEFAULT board is still the pinned one.
    assert kb.kanban_db_path() == worker_db

    shown = json.loads(kt._handle_show({"task_id": other_tid, "board": "other-board"}))
    assert shown["task"]["id"] == other_tid, shown
    assert shown["task"]["title"] == "card on other-board", shown


def test_dispatched_worker_comments_on_a_card_on_another_board(monkeypatch, tmp_path):
    """kanban_comment(board=...) must land on the board it names."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    worker_tid, worker_db = _seed_board("worker-board", tmp_path / "ws-worker")
    other_tid, other_db = _seed_board("other-board", tmp_path / "ws-other")
    _pin_worker(monkeypatch, worker_db, worker_tid)

    import tools.kanban_tools as kt

    out = json.loads(
        kt._handle_comment({
            "task_id": other_tid,
            "board": "other-board",
            "body": "cross-board handoff pointer",
        })
    )
    assert out.get("ok"), out

    assert "cross-board handoff pointer" in _comments(other_db, other_tid)
    # ...and did NOT land on the worker's own board.
    assert _comments(worker_db, other_tid) == []


def test_dispatched_worker_creates_a_card_on_the_named_board(monkeypatch, tmp_path):
    """The silent misroute: a card created for another board must be created
    THERE, not on the worker's own board."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    worker_tid, worker_db = _seed_board("worker-board", tmp_path / "ws-worker")
    _other_tid, other_db = _seed_board("other-board", tmp_path / "ws-other")
    _pin_worker(monkeypatch, worker_db, worker_tid)

    import tools.kanban_tools as kt

    out = json.loads(
        kt._handle_create({
            "title": "card for the other board",
            "assignee": "librarian",
            "board": "other-board",
        })
    )
    assert out.get("ok"), out

    assert "card for the other board" in _tasks(other_db)
    assert "card for the other board" not in _tasks(worker_db)


def test_delegated_child_stays_pinned_to_its_own_board(monkeypatch, tmp_path):
    """A delegate_task child / descendant must NOT be able to name another board."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, kanban_path_is_fenced

    kanban_home = tmp_path / "kanban-home"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(kanban_home))
    worker_tid, worker_db = _seed_board("worker-board", tmp_path / "ws-worker")
    _other_tid, _other_db = _seed_board("other-board", tmp_path / "ws-other")
    _pin_worker(monkeypatch, worker_db, worker_tid)
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, str(kanban_home))

    path = kb.kanban_db_path(board="other-board")
    assert path == worker_db, path
    assert kanban_path_is_fenced(path)


def test_machine_flow_enumeration_stays_env_pin_first(monkeypatch, tmp_path):
    """A flow that enumerates board slugs (notifier / watcher / dispatcher tick)
    is not caller intent: every slug maps to the pinned DB."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-home"))
    worker_tid, worker_db = _seed_board("worker-board", tmp_path / "ws-worker")
    _seed_board("other-board", tmp_path / "ws-other")
    _pin_worker(monkeypatch, worker_db, worker_tid)

    with kb.pin_first_board_resolution():
        assert kb.kanban_db_path(board="other-board") == worker_db
        assert kb.kanban_db_path(board=None) == worker_db
    # Outside the machine-flow context the explicit board wins again.
    assert kb.kanban_db_path(board="other-board") != worker_db
