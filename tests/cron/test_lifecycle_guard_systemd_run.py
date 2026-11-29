"""The gateway lifecycle guard must catch a ``systemd-run`` that can take the gateway down.

The 2026-10-23 incident (t_1915c9a3): a worker ran

    systemd-run --user --on-active=30 --unit=gw-cycle-20261023 \\
        --description="Controlled gateway cycle to clear a wedged event loop" \\
        /home/serveradmin/.../gw-cycle.sh

from inside the gateway. Every existing lifecycle pattern requires a VERB adjacent to a GATEWAY
LABEL in the same text, and this command has neither: the unit is DEFERRED (``--on-active``) and
the payload is an opaque script. So the command sailed past the guard.

Two shapes are blocked here:

* a transient unit whose ``--unit`` names the gateway (``hermes-gateway.service`` and friends);
* a DEFERRED unit (``--on-active`` / ``--on-calendar`` / ``--on-boot``) carrying a payload, which
  is the incident shape: the payload runs later, outside the gateway and outside the turn.

``--scope`` units stay ALLOWED: they are transient cgroups with no ExecStart that cannot restart
a service, and Hermes uses them for managed-worker isolation
(``gateway/session_worker_scope.py``).
"""

import pytest

from cron.lifecycle_guard import (
    contains_systemd_run_gateway_restart,
    scan_gateway_lifecycle,
)

# The incident command, verbatim in shape.
INCIDENT_COMMAND = (
    'systemd-run --user --on-active=30 --unit=gw-cycle-20261023 '
    '--description="Controlled gateway cycle to clear a wedged event loop (stalled cron ticker)" '
    '/home/serveradmin/.hermes/scripts/gw-cycle.sh'
)

# The legitimate managed-worker scope from gateway/session_worker_scope.py.
WORKER_SCOPE_COMMAND = (
    'systemd-run --user --scope --quiet --unit hermes-worker-abc123.scope --collect '
    '--property MemoryAccounting=yes --property MemoryMax=1073741824 -- '
    '/bin/sh -c "head -c 1 >/dev/null"'
)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(INCIDENT_COMMAND, id="incident-on-active"),
        pytest.param(
            'systemd-run --user --on-active=30 --unit=gw-cycle-20261023 /bin/true',
            id="on-active-simple",
        ),
        pytest.param(
            "systemd-run --user --on-active 30 --unit=gw-cycle-1 /bin/true",
            id="on-active-space-separated",
        ),
        pytest.param(
            "systemd-run --user --on-calendar=weekly --unit=gw-cycle /bin/true",
            id="on-calendar",
        ),
        pytest.param(
            "systemd-run --user --on-boot --unit=gw-cycle /bin/true",
            id="on-boot",
        ),
        pytest.param(
            "systemd-run --user --unit=hermes-gateway.service /bin/true",
            id="unit-names-gateway",
        ),
        pytest.param(
            "systemd-run --user --unit hermes-gateway.service /bin/true",
            id="unit-names-gateway-space-separated",
        ),
        pytest.param(
            "systemd-run --user --unit=hermes-gateway-friday.service /bin/true",
            id="unit-names-profile-gateway",
        ),
        pytest.param(
            "systemd-run --user --unit=gateway.service /bin/true",
            id="unit-names-legacy-gateway",
        ),
        pytest.param(
            "sudo systemd-run --user --on-active=30 --unit=gw-cycle-1 /bin/true",
            id="sudo-wrapper",
        ),
    ],
)
def test_systemd_run_gateway_restart_is_blocked(command):
    """Every laundered-restart shape is refused by the direct scan."""
    assert contains_systemd_run_gateway_restart(command) is True
    unsafe, refusal = scan_gateway_lifecycle(command, cwd="/tmp")
    assert unsafe is True
    # A real lifecycle verdict, not a "could not scan" refusal.
    assert refusal is None


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(WORKER_SCOPE_COMMAND, id="worker-scope"),
        pytest.param(
            "systemd-run --user --scope --unit hermes-worker-x.scope --collect -- /bin/sh -c 'head -c 1'",
            id="worker-scope-simple",
        ),
        pytest.param(
            "systemd-run --user --unit=my-job.service /bin/echo hi",
            id="neutral-transient-unit",
        ),
        pytest.param(
            "systemd-run --user --on-active=30 --unit=gw-cycle-20261023",
            id="deferred-with-no-payload",
        ),
        pytest.param(
            'echo "systemd-run --user --on-active=30 --unit=gw-cycle /bin/true"',
            id="quoted-mention-is-not-executed",
        ),
        pytest.param(
            "systemctl --user status hermes-gateway.service",
            id="status-is-not-a-restart",
        ),
    ],
)
def test_benign_systemd_run_is_allowed(command):
    """Benign ``systemd-run`` shapes stay allowed — especially the managed-worker scope."""
    assert contains_systemd_run_gateway_restart(command) is False
    unsafe, _refusal = scan_gateway_lifecycle(command, cwd="/tmp")
    assert unsafe is False


def test_guard_never_raises_on_pathological_input():
    """The guard is total: a crash would break every terminal command until a gateway restart."""
    for command in (
        "",
        "systemd-run",
        "systemd-run --user",
        "systemd-run --unit=",
        "systemd-run --on-active=",
        "systemd-run --user --scope",
        "sudo sudo sudo systemd-run --user --on-active=1 --unit=x /bin/true",
        "systemd-run " + "--property " * 50 + "/bin/true",
    ):
        unsafe, refusal = scan_gateway_lifecycle(command, cwd="/tmp")
        assert isinstance(unsafe, bool)
        assert refusal is None or isinstance(refusal, str)


def test_direct_lifecycle_scan_includes_systemd_run():
    """The systemd-run check is wired into the single choke point every scan path uses."""
    from cron.lifecycle_guard import _direct_lifecycle_scan

    assert _direct_lifecycle_scan(INCIDENT_COMMAND) is True
    assert _direct_lifecycle_scan(WORKER_SCOPE_COMMAND) is False
