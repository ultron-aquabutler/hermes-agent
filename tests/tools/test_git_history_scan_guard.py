"""Regression tests for the unbounded partial-clone git scan guard (t_6d2ffed7).

A ``blob:none`` partial clone makes ``git log --all --find-object`` / ``-S`` /
``-G`` fetch every missing blob from the promisor remote, one network fetch
per blob. The scan is unbounded, its process tree outlives the tool call, and
it is charged against the gateway's memory budget.

These tests pin the refusal: an unbounded scan is blocked with a message that
names the bounded alternative, and a bounded scan is left alone.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.git_history_scan_guard import (  # noqa: E402
    find_unbounded_history_scan, git_history_scan_block,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_partial_clone(tmp_path: Path) -> Path:
    """A real partial clone with a promisor remote.

    Built with real git so the config is exactly what git writes — the guard
    reads the config through ``git config``, and the live repo records the
    filter as ``remote.origin.partialclonefilter`` (not
    ``extensions.partialclone``), so a hand-written config file would not
    exercise the real detection path.
    """
    repo = tmp_path / "partial"
    repo.mkdir()
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    })
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"],
                   check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"],
                   check=True, env=env)
    (repo / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"],
                   check=True, env=env)
    # Mark it as a partial clone with a promisor remote.
    subprocess.run(
        ["git", "-C", str(repo), "config", "remote.origin.promisor", "true"],
        check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "config", "remote.origin.partialclonefilter",
         "blob:none"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "config", "remote.origin.url",
         "https://example.invalid/nothing.git"], check=True, env=env)
    return repo


def test_partial_clone_is_detected(tmp_path):
    repo = _make_partial_clone(tmp_path)
    from tools.git_history_scan_guard import _is_partial_clone
    assert _is_partial_clone(repo) is True


def test_normal_repo_is_not_a_partial_clone(tmp_path):
    repo = tmp_path / "plain"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    from tools.git_history_scan_guard import _is_partial_clone
    assert _is_partial_clone(repo) is False


@pytest.mark.parametrize("command", [
    "git log --all --format=%h --find-object=dfda421a3 | head -1",
    "git log --all --oneline -S'latch the store shut' -- agent/ gateway/",
    "git log --all -G'patroni'",
    "git rev-list --all --find-object=abc123",
])
def test_unbounded_scan_is_flagged(command, tmp_path):
    repo = _make_partial_clone(tmp_path)
    hit = find_unbounded_history_scan(command, repo)
    assert hit is not None, f"should have flagged: {command}"
    assert hit["repo"] == str(repo.resolve())


@pytest.mark.parametrize("command", [
    # Bounded by a count.
    "git log --all --oneline -S'x' --max-count=20",
    # Bounded by a date window.
    "git log --all --since='2 weeks ago' -S'x'",
    "git log --all --until='2026-01-01' -S'x'",
    # Bounded by an explicit ref range.
    "git log HEAD~10..HEAD -S'x'",
    # The pickaxe is explicitly off.
    "git log --all --no-pickaxe --oneline",
    # No pickaxe at all: the commit list alone.
    "git log --all --oneline",
    # No --all: a single ref.
    "git log -S'x' --oneline",
])
def test_bounded_scan_is_not_flagged(command, tmp_path):
    repo = _make_partial_clone(tmp_path)
    assert find_unbounded_history_scan(command, repo) is None, command


def test_unbounded_scan_is_blocked_with_a_bounded_alternative(tmp_path):
    repo = _make_partial_clone(tmp_path)
    blocked = git_history_scan_block(
        command="git log --all --oneline -S'latch the store shut'",
        cwd=str(repo), workdir=None,
    )
    assert blocked is not None
    assert "partial clone" in blocked
    assert "max-count" in blocked or "bounded" in blocked


def test_block_is_a_terminal_tool_blocked_envelope(tmp_path):
    """The guard's output must be consumable by the terminal tool's blocked path."""
    from tools.terminal_tool_guards import _blocked_json
    repo = _make_partial_clone(tmp_path)
    blocked = git_history_scan_block(
        command="git log --all --find-object=dfda421a3", cwd=str(repo), workdir=None,
    )
    assert blocked is not None
    import json
    payload = json.loads(_blocked_json(blocked, "blocked"))
    assert payload["status"] == "blocked"
    assert payload["exit_code"] == 1
    assert "partial clone" in payload["error"]


def test_non_git_command_is_untouched(tmp_path):
    repo = _make_partial_clone(tmp_path)
    assert git_history_scan_block(
        command="ls -la /tmp", cwd=str(repo), workdir=None) is None


def test_lazily_fetching_is_disabled_for_local_spawns():
    """Every local spawn must carry GIT_NO_LAZY_FETCH so no fetch storm can start."""
    from tools.environments.local import _make_run_env
    env = _make_run_env({})
    assert env.get("GIT_NO_LAZY_FETCH") == "1"


def test_caller_can_opt_back_in_to_fetching():
    """An explicit GIT_NO_LAZY_FETCH=0 wins — a deliberate fetch is allowed."""
    from tools.environments.local import _make_run_env
    env = _make_run_env({"GIT_NO_LAZY_FETCH": "0"})
    assert env.get("GIT_NO_LAZY_FETCH") == "0"


def test_terminal_tool_pre_exec_refuses_the_unbounded_scan(tmp_path):
    """End-to-end: the terminal tool's own pre-exec chain refuses the scan.

    This is the wiring test. If the guard were not hooked into
    ``tools.terminal_tool._pre_exec_block``, the refusal would be a module
    nobody calls and the scan would still run.
    """
    from tools.terminal_tool import _pre_exec_block, _Rejected

    repo = _make_partial_clone(tmp_path)
    command = "git log --all --oneline -S'latch the store shut'"

    with pytest.raises(_Rejected) as excinfo:
        _pre_exec_block(
            command, env=None, env_type="local", cwd=str(repo),
            workdir=None, session_key="test-session",
        )
    import json
    payload = json.loads(str(excinfo.value))
    assert payload["status"] == "blocked"
    assert "partial clone" in payload["error"]


def test_terminal_tool_pre_exec_allows_the_bounded_scan(tmp_path):
    """The wiring must not block a legitimate bounded query."""
    from tools.terminal_tool import _pre_exec_block

    repo = _make_partial_clone(tmp_path)
    command = "git log --all --oneline -S'latch the store shut' --max-count=20"

    # No exception: the bounded scan is allowed through.
    _pre_exec_block(
        command, env=None, env_type="local", cwd=str(repo),
        workdir=None, session_key="test-session",
    )
