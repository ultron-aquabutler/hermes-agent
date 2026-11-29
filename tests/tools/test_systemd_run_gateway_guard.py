"""The terminal tool must refuse a ``systemd-run`` that can take the gateway down.

End-to-end path for t_1915c9a3: ``tools.terminal_tool_guards.gateway_lifecycle_block`` is the
pre-execution guard every terminal command passes through. It must refuse the 2026-10-23 incident
command (``systemd-run --user --on-active=30 --unit=gw-cycle-20261023 ...``) and every other
laundered-restart shape, while leaving the managed-worker ``--scope`` unit alone.

The refusal is what keeps the gateway alive: the command never runs, so the gateway is never
SIGTERMed mid-turn.
"""

import json

import pytest

from tools.terminal_tool_guards import gateway_lifecycle_block

# The incident command, verbatim in shape.
INCIDENT_COMMAND = (
    'systemd-run --user --on-active=30 --unit=gw-cycle-20261023 '
    '--description="Controlled gateway cycle to clear a wedged event loop (stalled cron ticker)" '
    '/home/serveradmin/.hermes/scripts/gw-cycle.sh'
)

WORKER_SCOPE_COMMAND = (
    'systemd-run --user --scope --quiet --unit hermes-worker-abc123.scope --collect '
    '--property MemoryAccounting=yes --property MemoryMax=1073741824 -- '
    '/bin/sh -c "head -c 1 >/dev/null"'
)


@pytest.fixture
def supervised_gateway(monkeypatch):
    """Pretend this process IS the live supervised gateway, so the guard is active."""
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)


def _run(command, tmp_path):
    return gateway_lifecycle_block(
        command=command,
        env=None,
        env_type="local",
        cwd=str(tmp_path),
        workdir=None,
        session_key="systemd-run-guard-test",
    )


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(INCIDENT_COMMAND, id="incident-on-active"),
        pytest.param(
            "systemd-run --user --on-active=30 --unit=gw-cycle-20261023 /bin/true",
            id="on-active-simple",
        ),
        pytest.param(
            "systemd-run --user --unit=hermes-gateway.service /bin/true",
            id="unit-names-gateway",
        ),
        pytest.param(
            "sudo systemd-run --user --on-active=30 --unit=gw-cycle-1 /bin/true",
            id="sudo-wrapper",
        ),
    ],
)
def test_terminal_tool_refuses_systemd_run_gateway_restart(command, tmp_path, supervised_gateway):
    """The attempt is refused, logged as an error, and never executes."""
    blocked = _run(command, tmp_path)
    assert blocked is not None, "the laundered gateway restart must be refused"
    result = json.loads(blocked)
    assert result["exit_code"] == 1
    assert result["error"]
    assert "systemd-run" in result["error"]


def test_terminal_tool_allows_managed_worker_scope(tmp_path, supervised_gateway):
    """The managed-worker cgroup scope is NOT a restart vector and must keep working."""
    assert _run(WORKER_SCOPE_COMMAND, tmp_path) is None


def test_terminal_tool_allows_benign_systemd_run(tmp_path, supervised_gateway):
    """A plain transient unit with a neutral name and no deferral stays allowed."""
    assert _run("systemd-run --user --unit=my-job.service /bin/echo hi", tmp_path) is None


def test_guard_inactive_outside_a_supervised_gateway(tmp_path, monkeypatch):
    """Outside the supervised gateway the guard does not fire — the CLI and web server must still
    be able to manage the gateway."""
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: False)
    assert _run(INCIDENT_COMMAND, tmp_path) is None
