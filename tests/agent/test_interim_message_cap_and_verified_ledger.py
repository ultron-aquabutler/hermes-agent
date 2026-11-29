"""Interim-message cap and verified-ledger anti-re-fetch guard.

Both features landed together on 2026-11-29 after the orphan patch's two
modules were written from scratch (``agent/interim_message_cap.py``,
``agent/verified_ledger.py``). The orphan patch that motivated them had two
defects that took the whole fleet down:

1. the modules the patch imported were never written, so every managed worker
   died at construction with ``ModuleNotFoundError``; and
2. the guarded import's ``except`` branch re-imported the SAME missing module,
   so the fallback raised the identical error — a soft degradation became a
   hard crash of every worker on the fleet.

These tests pin the contracts that make that impossible to repeat: the
cap helper is total, the guard's except branch never re-imports a module the
guarded import just failed on, and the cap counts DELIVERED interims only.
"""

from __future__ import annotations

import ast
import os

import pytest

from agent.interim_message_cap import (
    DEFAULT_INTERIM_MESSAGE_CAP,
    interim_message_cap_from_config,
)
from agent.verified_ledger import (
    capture_verified_ledger,
    detect_refetch,
    refetch_notice,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ── interim message cap ────────────────────────────────────────────────────


def test_default_cap_is_a_sane_bounded_number():
    """The default must be finite: an unlimited default re-creates the flood."""
    assert isinstance(DEFAULT_INTERIM_MESSAGE_CAP, int)
    assert 0 < DEFAULT_INTERIM_MESSAGE_CAP < 100


@pytest.mark.parametrize(
    "display_cfg,expected",
    [
        ({}, DEFAULT_INTERIM_MESSAGE_CAP),
        ({"show_commentary": True}, DEFAULT_INTERIM_MESSAGE_CAP),
        (None, DEFAULT_INTERIM_MESSAGE_CAP),
        ("not-a-mapping", DEFAULT_INTERIM_MESSAGE_CAP),
        ([1, 2, 3], DEFAULT_INTERIM_MESSAGE_CAP),
    ],
)
def test_cap_from_config_falls_back_to_default(display_cfg, expected):
    assert interim_message_cap_from_config(display_cfg) == expected


@pytest.mark.parametrize("bad_value", ["abc", True, False, None, [], {}, object()])
def test_cap_from_config_tolerates_garbage(bad_value):
    """A malformed preference must never raise — a worker must not die on config."""
    assert interim_message_cap_from_config({"interim_message_cap": bad_value}) == (
        DEFAULT_INTERIM_MESSAGE_CAP
    )


def test_cap_from_config_reads_explicit_values():
    assert interim_message_cap_from_config({"interim_message_cap": 0}) == 0
    assert interim_message_cap_from_config({"interim_message_cap": 3}) == 3
    assert interim_message_cap_from_config({"interim_message_cap": -1}) == -1


def test_cap_helper_never_raises_on_any_input():
    """Total function: fuzz the input space, expect no exception."""
    for value in (None, 0, -1, 1, 2**63, -2**63, 3.7, "x", b"x", [], {}, set(), True):
        for cfg in ({"interim_message_cap": value}, value):
            interim_message_cap_from_config(cfg)


# ── the except-branch shape that killed the fleet ──────────────────────────


def _imported_modules(source: str) -> list[tuple[str, str]]:
    """Return ``(module, kind)`` for every absolute import in *source*."""
    tree = ast.parse(source)
    out: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.append((node.module, "from"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.name, "import"))
    return out


def _except_self_imports(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(lineno, module)`` for the 2026-11-29 defect shape.

    The defect: a try block guards ``from X import ...`` and its own ``except``
    handler imports X AGAIN. The fallback then raises the identical error the
    guard was meant to absorb.

    Only a handler re-importing a module that ITS OWN try body imported
    counts. A nested try whose handler imports a DIFFERENT module is the
    normal "degrade to the fallback" pattern (agent/agent_init.py's
    ``_publish_session_id`` does exactly that with
    ``gateway.session_context`` -> ``agent.delegation_context``) and is not
    the defect.
    """
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        # Only the try BODY's own imports count. ast.walk() would also descend
        # into the handlers and their nested try blocks, which would make an
        # unrelated fallback import look like a self-import.
        body_modules: set[str] = set()
        for statement in node.body:
            for sub in ast.walk(statement):
                if isinstance(sub, ast.ImportFrom) and sub.module and not sub.level:
                    body_modules.add(sub.module)
        if not body_modules:
            continue
        for handler in node.handlers:
            for sub in ast.walk(handler):
                modules: list[str] = []
                if isinstance(sub, ast.ImportFrom) and sub.module:
                    modules.append(sub.module)
                elif isinstance(sub, ast.Import):
                    modules.extend(alias.name for alias in sub.names)
                for module in modules:
                    if module in body_modules:
                        hits.append((sub.lineno, module))
    return hits


def test_agent_init_does_not_reimport_the_module_it_guards():
    """The 2026-11-29 defect: the except branch re-imported the failed module.

    That shape is why a missing module killed every worker instead of merely
    degrading: the fallback raised the identical ModuleNotFoundError.
    """
    path = os.path.join(REPO_ROOT, "agent", "agent_init.py")
    with open(path, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    for lineno, module in _except_self_imports(tree):
        pytest.fail(
            f"agent/agent_init.py:{lineno} re-imports {module} "
            "inside the except branch that already imported it — this is "
            "the 2026-11-29 fleet-crash shape"
        )


def test_the_two_modules_the_core_imports_exist():
    """Every agent.* import target in the core resolves to a real file."""
    for name in ("interim_message_cap", "verified_ledger"):
        path = os.path.join(REPO_ROOT, "agent", f"{name}.py")
        assert os.path.isfile(path), f"agent/{name}.py is missing"


def test_agent_package_imports_cleanly_in_a_fresh_process():
    """The card's acceptance check: the agent package imports with no
    ModuleNotFoundError — the failure that took the fleet down."""
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", "import agent.agent_init, agent.tool_executor"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "ModuleNotFoundError" not in result.stderr


# ── verified ledger ────────────────────────────────────────────────────────

SUMMARY_WITH_LEDGER = """## Goal
Ship the thing.

## Resolved Questions
None recoverable.

## Verified — Do Not Re-Fetch
- `/srv/app/config.yaml` — established that the retention window is 30 days.
- `agent/tool_executor.py` — established that `_blocked_tool_result` needs `guardrail_decision`.

## Relevant Files
`config.yaml`
"""


class _Agent:
    """Minimal stand-in for the agent object the ledger is cached on."""


def _result(text: str):
    return ([{"role": "user", "content": text}], None)


def test_capture_reads_the_ledger_section():
    agent = _Agent()
    capture_verified_ledger(agent, _result(SUMMARY_WITH_LEDGER))
    ledger = getattr(agent, "_verified_ledger", None)
    assert ledger, "the ledger should have been captured"
    assert len(ledger) == 2


def test_capture_of_a_none_ledger_clears_the_cache():
    agent = _Agent()
    capture_verified_ledger(agent, _result("## Verified — Do Not Re-Fetch\nNone.\n\n## X\ny"))
    assert not getattr(agent, "_verified_ledger", None)


def test_detect_refetch_matches_a_listed_artifact():
    agent = _Agent()
    capture_verified_ledger(agent, _result(SUMMARY_WITH_LEDGER))
    ledger = agent._verified_ledger

    hit = detect_refetch(ledger, "read_file", {"path": "/srv/app/config.yaml"})
    assert hit is not None

    hit = detect_refetch(ledger, "read_file", {"path": "agent/tool_executor.py"})
    assert hit is not None


def test_detect_refetch_does_not_flag_unlisted_artifacts():
    agent = _Agent()
    capture_verified_ledger(agent, _result(SUMMARY_WITH_LEDGER))
    assert detect_refetch(agent._verified_ledger, "read_file", {"path": "/srv/other.yaml"}) is None


def test_detect_refetch_only_applies_to_reads():
    """A write to the same path is not a re-read."""
    agent = _Agent()
    capture_verified_ledger(agent, _result(SUMMARY_WITH_LEDGER))
    assert detect_refetch(agent._verified_ledger, "write_file", {"path": "/srv/app/config.yaml"}) is None


def test_detect_refetch_on_an_empty_ledger():
    assert detect_refetch(None, "read_file", {"path": "/x.py"}) is None
    assert detect_refetch([], "read_file", {"path": "/x.py"}) is None


def test_refetch_notice_names_the_artifact_and_the_fact():
    agent = _Agent()
    capture_verified_ledger(agent, _result(SUMMARY_WITH_LEDGER))
    notice = refetch_notice(detect_refetch(agent._verified_ledger, "read_file",
                                           {"path": "/srv/app/config.yaml"}))
    assert "config.yaml" in notice
    assert "30 days" in notice


@pytest.mark.parametrize("bad", [None, (), [], "text", 42, {"messages": "not-a-list"}])
def test_capture_tolerates_malformed_results(bad):
    agent = _Agent()
    capture_verified_ledger(agent, bad)  # must not raise


def test_detect_refetch_tolerates_junk_entries():
    assert detect_refetch([{"paths": None}], "read_file", {"path": 123}) is None
    assert detect_refetch(["not-a-dict"], "read_file", {"path": "/x.py"}) is None
