"""Heartbeat writes require the identity of the current attempt."""
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


def test_unbound_heartbeat_cannot_be_attributed_to_current_run(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title='heartbeat test', assignee='worker')
        kb.claim_task(conn, tid)
        run = kb.latest_run(conn, tid)
        assert run is not None
        current_run = run.id
        assert not kbd.heartbeat_worker(conn, tid, expected_run_id=None)
        hb = conn.execute('SELECT last_heartbeat_at FROM task_runs WHERE id = ?', (current_run,)).fetchone()[0]
        assert hb is None
        assert not kb.heartbeat_claim(conn, tid, expected_run_id=None)
        assert kbd.heartbeat_worker(conn, tid, expected_run_id=current_run)
        assert kb.heartbeat_claim(conn, tid, expected_run_id=current_run)
    finally:
        conn.close()
