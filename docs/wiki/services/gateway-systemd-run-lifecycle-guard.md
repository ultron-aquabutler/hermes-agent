# Gateway Lifecycle Guard — `systemd-run` Laundered Restart (t_1915c9a3)

> Wiki page for the C1 code fix on the live branch.
>
> Status: **CODE LANDED ON `canonical-deploy-live`.** The guard is in the
> running gateway's code path, but the running gateway process has **not** been
> restarted, so a change to `cron/lifecycle_guard.py` and
> `tools/terminal_tool_guards.py` only takes effect for turns started after
> that restart. A restart reclaims the unit's cgroup and kills in-flight
> turns — it is a separate, human-gated step for a maintenance window.
>
> Scope: **one defect** — a `systemd-run` invocation issued from inside the
> gateway could take the gateway down without tripping the lifecycle guard.
> The other two defects this card carries (C2 stale turn leases, C3 silently
> dropped inbound DMs) were **already present in the live tree** under
> different names; see [See Also](#see-also).

## Overview

The gateway lifecycle guard refuses commands that would stop or restart the
gateway. Every pattern it used required a **verb adjacent to a gateway label**
in the same command text:

```
systemctl --user restart hermes-gateway.service     <- caught
systemctl --user stop hermes-gateway.service         <- caught
hermes gateway restart                              <- caught
```

`systemd-run` defeated all of them, because it names the gateway *without a
verb*:

```bash
systemd-run --user --on-active=30 --unit=gw-cycle-20261023 \
  --description="Controlled gateway cycle to clear a wedged event loop" \
  /home/serveradmin/.../gw-cycle.sh
```

That is the shape the 2026-10-23 incident used. Two properties made it
dangerous:

1. **The unit is DEFERRED.** `--on-active=30` means systemd runs the payload
   thirty seconds later, on systemd's schedule — outside the gateway process
   and outside the turn that issued it.
2. **The payload is opaque.** The command text contains no lifecycle verb and
   no gateway label, so neither the direct regexes nor the referenced-script
   walk (which reads the script *now*) can see the restart the script performs.

The result is a restart that **outlives the turn that issued it**. The turn
believes it scheduled a cleanup job; the gateway is SIGTERMed seconds later,
taking the live turn and Bryan's DM with it.

A second shape was equally uncaught:

```bash
systemd-run --user --unit=hermes-gateway.service /bin/true
```

systemd refuses to create a transient unit whose name collides with a running
unit, so this unit never starts — but the intent is a restart laundered
through a different binary, and the failure is late and opaque.

### What this is NOT

The `gw-cycle-20261023` unit **did not** kill the gateway in that incident.
The journal shows it finished at 22:48:46, four minutes *after* the gateway
was already back up at 22:44:33. The stop was systemd's own restart of a
gateway that had died **uncleanly** at 22:18:34 (host OOM under exhausted
swap is the strongest candidate).

So the defect here is not "a worker's command took the gateway down". It is
that the guard has a hole of exactly the shape the incident command used, and
a hole like that is a hole any future command can walk through.

## Architecture

### Where the guard lives

```
tools/terminal_tool.py
  -> tools/terminal_tool_guards.py
       gateway_lifecycle_block(command, env, env_type, cwd, workdir, session_key)
         -> cron/lifecycle_guard.py
              scan_gateway_lifecycle(command, cwd)
                -> contains_gateway_lifecycle_command_or_referenced_script()
                -> _direct_lifecycle_scan(command)
                     _lifecycle_command_scan_with_data_exemption(command)
                     contains_launchctl_submit_command(command)
                     contains_systemd_run_gateway_restart(command)   <- NEW
```

`gateway_lifecycle_block` runs **before** the shell is invoked, so a refused
command never executes. The refusal is returned to the caller as a JSON
`{"exit_code": 1, "error": ...}` and logged.

The guard is **active only inside the supervised gateway process**
(`tools/process_registry._is_supervised_gateway_process()`). Outside it — the
CLI, the web server, an operator's own shell — the guard does not fire, so
authorized maintenance is still possible.

### The new check

```python
# cron/lifecycle_guard.py
_GATEWAY_UNIT_NAMES = frozenset({
    "hermes-gateway.service",
    "gateway.service",
    "gateway-default.service",
})

_SYSTEMD_RUN_TIMER_OPTIONS = frozenset({
    "--on-active", "--on-calendar", "--on-boot", "--on-startup",
    "--timer-property", "--on-unit-active", "--on-unit-inactive",
})

def contains_systemd_run_gateway_restart(command: str) -> bool:
    for segment in _iter_command_segments(command):
        arguments = _systemd_run_arguments(segment)
        if not arguments:
            continue
        if _systemd_run_has_flag(arguments, "--scope"):
            continue                      # a scope is a cgroup, not a service
        unit = _systemd_run_option_value(arguments, "--unit")
        if unit and _names_the_gateway(unit):
            return True                  # shape 1: transient unit named after the gateway
        if any(_systemd_run_has_option(arguments, o) for o in _SYSTEMD_RUN_TIMER_OPTIONS):
            if _systemd_run_payload(arguments):
                return True              # shape 2: deferred unit with a payload
    return False
```

Three design points, each of which is load-bearing:

**Detection is execution-aware.** `_iter_command_segments` yields only the
segments that are actually *executed*; a `systemd-run` quoted inside a string
is not a command. The guard does not fire on `echo "systemd-run ..."`.

**The wrapper chain is walked one step at a time.** `systemd-run` is itself a
*transparent wrapper* in `_TRANSPARENT_COMMAND_PREFIXES` — the existing
machinery peels it off to find the payload it runs. That is correct for the
payload scan, but it hides the `systemd-run` invocation itself, which is
exactly what this guard is about. `_peel_transparent_prefixes(..., single_step=True)`
was added so the walk can stop *at* `systemd-run` instead of stepping over it.
Without that, `sudo systemd-run ...` peels straight past the token it needs
to see.

**Scope units are exempt.** `systemd-run --user --scope` creates a transient
**cgroup**, not a service: it has no `ExecStart`, it cannot restart anything,
and `--collect` reaps it when its holder exits. Hermes uses it legitimately
for managed-worker isolation:

```bash
# gateway/session_worker_scope.py
systemd-run --user --scope --quiet --unit hermes-worker-<suffix>.scope --collect \
  --property MemoryAccounting=yes --property MemoryMax=... -- \
  /bin/sh -c "head -c 1 >/dev/null"
```

Blocking that would break every managed worker's cgroup isolation — which is
itself a memory-containment measure. The exemption is narrow: it requires the
literal `--scope` token.

### Why the unit-name rule alone is not enough

A NEW unit's name is attacker-chosen, exactly like the `launchctl submit` job
label the guard already documents (#62891). A neutral name defeats any
label-anchored regex. That is why the DEFERRED rule is **label-independent**:
it catches the neutral-name shape (`--unit=gw-cycle-20261023`) that the
gateway-name rule cannot see, and the gateway-name rule catches the immediate
shape (`--unit=hermes-gateway.service`) that the deferred rule would miss.

The two rules together close the space between them.

## Operation

### Verify the guard is on the live branch

```bash
cd /home/serveradmin/.hermes/hermes-agent
git rev-parse --abbrev-ref HEAD                          # canonical-deploy-live
git grep -c 'contains_systemd_run_gateway_restart' -- cron/lifecycle_guard.py
git grep -c 'contains_systemd_run_gateway_restart' -- tools/terminal_tool_guards.py
```

Both probes must be non-zero. **A fix that is green on a branch the gateway
does not execute is not a fix** — that is how this card came to exist.

### Run the regression tests

```bash
cd /home/serveradmin/.hermes/hermes-agent
.venv/bin/python -m pytest tests/cron/test_lifecycle_guard_systemd_run.py -q
.venv/bin/python -m pytest tests/tools/test_systemd_run_gateway_guard.py -q
```

The pre-existing lifecycle-guard suites must also stay green:

```bash
.venv/bin/python -m pytest \
  tests/cron/test_lifecycle_guard_budget.py \
  tests/cron/test_lifecycle_guard_heredoc_walk.py \
  tests/cron/test_lifecycle_guard_profile_scan.py \
  tests/tools/test_approval_lifecycle_guard_parity.py \
  tests/hermes_cli/test_gateway_restart_loop.py -q
```

### Confirm the guard fires against the incident command

```bash
cd /home/serveradmin/.hermes/hermes-agent
.venv/bin/python - <<'PY'
from cron.lifecycle_guard import scan_gateway_lifecycle
cmd = ('systemd-run --user --on-active=30 --unit=gw-cycle-20261023 '
       '--description="Controlled gateway cycle" /home/serveradmin/gw-cycle.sh')
print(scan_gateway_lifecycle(cmd, cwd="/tmp"))
PY
```

Expected: `(True, None)` — refused, with no "could not scan" refusal.

### Watch the refusals

```bash
grep -E 'systemd-run is restricted|systemd-run' ~/.hermes/logs/gateway.log | tail
```

A refusal is a **good** sign: it means something tried to restart the gateway
from inside the gateway and was stopped.

## Configuration

There is no configuration. The guard is unconditional and fail-closed: it
refuses when it cannot prove the command is safe.

| Setting | Default | Meaning |
|---|---|---|
| `_GATEWAY_UNIT_NAMES` | `hermes-gateway.service`, `gateway.service`, `gateway-default.service` | Transient unit names that name the gateway. Per-profile units (`hermes-gateway-<profile>.service`) are matched by prefix. |
| `_SYSTEMD_RUN_TIMER_OPTIONS` | `--on-active`, `--on-calendar`, `--on-boot`, `--on-startup`, `--timer-property`, `--on-unit-active`, `--on-unit-inactive` | Options that make a transient unit DEFERRED. Both the `--opt=v` and `--opt v` spellings are recognised. |
| `_MAX_REFERENCED_SCRIPT_BYTES` | unchanged | The referenced-script walk budget. Unchanged by this fix. |

## Troubleshooting

### Symptom: a legitimate worker scope is refused

Check that the command uses `--scope` as a **standalone token**. `--scope=true`
is not the `--scope` flag and will not be exempted. Also confirm the refusal
message mentions `--scope` — that is the exemption's diagnostic.

### Symptom: an authorized gateway restart from inside a turn is refused

This is the guard doing its job. The guard exists because a restart issued
from inside a turn kills that turn. Run authorized maintenance from a shell
**outside** the running gateway, where `_is_supervised_gateway_process()` is
False and the guard does not fire.

### Symptom: the guard does not fire at all

The guard only runs inside the supervised gateway process. Check:

```bash
grep -n '_is_supervised_gateway_process' ~/.hermes/hermes-agent/tools/process_registry.py
systemctl --user show hermes-gateway.service -p MainPID
```

If the command you expected to be refused produced no log line, confirm the
process you are looking at is the one the gateway runs.

### Symptom: a `systemd-run` was refused but the unit still exists

The guard refuses the **command**, so no unit is created. A unit named
`gw-cycle-*` that already exists was created by an earlier turn — before the
guard was active, or from outside the gateway. List and clean up manually:

```bash
systemctl --user list-units 'gw-cycle-*'
systemctl --user list-timers 'gw-cycle-*'
```

## Dependencies

- `cron/lifecycle_guard.py` — stdlib only (`shlex`, `re`, `pathlib`). No new
  third-party dependency.
- `tools/terminal_tool_guards.py` — imports the new check from
  `cron.lifecycle_guard` inside the guard function, matching the existing
  `contains_launchctl_submit_command` import pattern.
- `gateway/session_worker_scope.py` — **unchanged**; it is the consumer the
  `--scope` exemption exists to protect.
- `tools/process_registry.py` — **unchanged**; it supplies
  `_is_supervised_gateway_process()`.

## See Also

- `docs/wiki/services/gateway-state-db-integrity-bounds-and-turn-lease-reclaim.md`
  — the live-branch port of the F2/F4 work, including the C2 turn-liveness
  registry (`agent/turn_liveness_registry.py`) and the refresher's
  `_turn_thread_is_gone()` escape hatch that releases an orphaned lease.
- `docs/wiki/services/gateway-watchdog-and-turn-reset.md` — the watchdog and
  unclean-exit classification (C3's diagnostic half).
- `docs/wiki/services/managed-worker-cgroup-isolation.md` — the `--scope`
  cgroup isolation this fix explicitly does NOT break.
- `hermes_cli/gateway_lifecycle_guards.py` — the CLI-verb guard
  (`refuse_while_sessions_live()`) for `hermes gateway stop|restart`.
- `cron/lifecycle_guard.py` → `contains_launchctl_submit_command()` — the
  launchd analogue of this guard, and the source of the label-independent
  design.
