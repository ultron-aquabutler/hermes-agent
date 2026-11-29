# Gateway `TimeoutStartSec` — Derived From the Local state.db (t_1915c9a3)

> Wiki page for the boot-budget fix on the live branch.
>
> Status: **CODE LANDED ON `canonical-deploy-live`.** The generator now
> derives `TimeoutStartSec` from the local `state.db` size instead of using a
> fixed constant, and the **installed** unit already carries the derived
> value (`4200s`) — so the generator and the installed unit agree. The running
> gateway process has **not** been restarted, so the *code* change takes effect
> only for units regenerated after that restart; the unit that is installed
> today already has the correct number in it.
>
> Scope: **one defect** — a fixed `TimeoutStartSec` that was too small for a
> large `state.db`, so systemd SIGKILLed the gateway mid-boot and
> restart-looped it. The `systemd-run` laundered-restart guard is a separate
> fix with its own page; see [See Also](#see-also).

## Overview

`hermes-gateway.service` is a `Type=notify` unit. systemd waits for the
service to send `READY=1`, and **SIGKILLs it** if that has not happened
within `TimeoutStartSec`. A unit that is killed before `READY=1` is restarted
— and if the boot is killed at the same point every time, the unit
**restart-loops** instead of ever coming up.

The budget has to cover the slowest *legitimate* boot. The dominant cost in
that boot is the **unclean-exit state.db integrity check**, which is I/O bound
on the `state.db` file. A fixed constant cannot be right for both a 70 MB
database and a 3 GB one.

The fix replaces the constant with a value **derived from the local
`state.db` size**.

## Architecture

### The derivation

`hermes_cli/gateway.py`:

```
watchdog budget   = 300s base + 3 CPU extensions x 300s   = 1200s
lease windows     = ceil(state.db bytes / 512 MiB)         (min 1)
boot budget       = watchdog budget + lease windows x 900s + 300s margin
```

| Term | Value | Source |
|---|---|---|
| Base startup timeout | 300.0 s | `hermes_startup_watchdog.DEFAULT_STARTUP_WATCHDOG_TIMEOUT_S` |
| CPU extensions | 3 | `hermes_startup_watchdog._MAX_CPU_EXTENSIONS` |
| Phase-lease window | 900.0 s | `hermes_startup_watchdog._MAX_LEASE_S` |
| Bytes per lease window | 512 MiB | `_STATE_DB_LEASE_BYTES` (local constant) |
| Margin | 300 s | `_SYSTEMD_TIMEOUT_START_MARGIN_SEC` |

The three watchdog constants are **copied literally** into
`hermes_cli/gateway.py` rather than imported: `hermes_startup_watchdog` imports
the gateway at module scope, so importing it back would be circular. The
comment at each constant says so, and
`tests/hermes_cli/test_systemd_watchdog_unit.py` pins the arithmetic.

### Worked example — this host

The installed unit runs with `HERMES_HOME=/home/serveradmin/.hermes`, whose
`state.db` is **1.12 GiB**:

```
lease windows = ceil(1201041408 / 536870912) = 3
budget        = 1200 + (3 x 900) + 300        = 4200s
```

The installed unit carries exactly `TimeoutStartSec=4200s`.

### Why the old constant failed

The previous value was a fixed `2100s`, chosen as the startup watchdog's
CPU-extension worst case (1200 s) plus one lease margin (900 s). That
assumption — *one* lease window — only holds for a small database. On
2026-10-24 21:11:46 the gateway was SIGKILLed **mid integrity check** on a
3.1 GB `state.db`, the kill re-dirtied the database, and the next boot hit
the same wall: a restart loop rather than a slow start.

## Operation

### Check that the generator and the installed unit agree

```bash
systemctl --user cat hermes-gateway.service | grep -E '^Type=|^TimeoutStartSec='
```

Expected on this host:

```
Type=notify
TimeoutStartSec=4200s
```

Now ask the generator what it would emit for the same home:

```bash
cd ~/.hermes/hermes-agent
HERMES_HOME=/home/serveradmin/.hermes python3 -c "
import sys; sys.path.insert(0, '.')
from hermes_cli.gateway import generate_systemd_unit
print('\n'.join(l for l in generate_systemd_unit(system=False).splitlines()
                if l.startswith(('Type=', 'TimeoutStartSec=', 'WatchdogSec='))))
"
```

The two `TimeoutStartSec` values must be **equal**. If they are not, the
installed unit is stale — regenerate it.

> **Watch the `HERMES_HOME`.** The generator resolves the home through
> `get_hermes_home()`, which follows the *active profile*. Running it from a
> profile home (`~/.hermes/profiles/friday`) resolves **that profile's**
> `state.db` and emits `Type=simple` (the friday profile has no `gateway:`
> block, so no watchdog is configured). The gateway's own unit pins
> `HERMES_HOME=/home/serveradmin/.hermes` — always generate against *that*
> home when you are checking the gateway's unit.

### Recompute the budget by hand

```bash
cd ~/.hermes/hermes-agent
HERMES_HOME=/home/serveradmin/.hermes python3 -c "
import sys; sys.path.insert(0, '.')
from hermes_cli.gateway import (
    _state_db_size_bytes, _derived_systemd_timeout_start_sec,
    _STATE_DB_LEASE_BYTES, _STARTUP_WATCHDOG_BASE_TIMEOUT_S,
    _STARTUP_WATCHDOG_CPU_EXTENSIONS, _SYSTEMD_TIMEOUT_START_MARGIN_SEC,
)
home = '/home/serveradmin/.hermes'
db = _state_db_size_bytes(home)
leases = max(1, -(-db // _STATE_DB_LEASE_BYTES))
budget = _STARTUP_WATCHDOG_BASE_TIMEOUT_S * (1 + _STARTUP_WATCHDOG_CPU_EXTENSIONS)
print(f'state.db  : {db} bytes ({db/1024**3:.2f} GiB)')
print(f'leases    : {leases}')
print(f'budget    : {int(budget + leases*900 + _SYSTEMD_TIMEOUT_START_MARGIN_SEC)}s')
print(f'derived   : {_derived_systemd_timeout_start_sec(home)}s')
"
```

### Regenerate and install the unit

The unit is regenerated by `hermes gateway install` against the **root** home,
not a profile home. It is a human-gated step: installing restarts the unit and
reclaims its cgroup, killing any in-flight turn.

## Configuration

- `HERMES_SYSTEMD_TIMEOUT_START_SEC` — overrides the derived value outright.
  A non-numeric or non-positive value is **ignored with a warning**, and the
  derived default is used instead, so a typo can never emit a unit systemd
  would reject.
- `gateway.systemd_watchdog_seconds` in `~/.hermes/config.yaml` — the
  `WatchdogSec` value. When it is `0` (or absent) the unit is generated as
  `Type=simple` with no `TimeoutStartSec` at all, and none of this applies.

## Troubleshooting

### The gateway is SIGKILLed shortly after start, and restarts in a loop

The unit is being killed before `READY=1`. Compare the two values:

```bash
systemctl --user cat hermes-gateway.service | grep -E '^Type=|^TimeoutStartSec='
journalctl --user -u hermes-gateway.service --since '30 min ago' | grep -iE 'timeout|start operation|SIGKILL|watchdog'
```

If `TimeoutStartSec` is smaller than the derived value, the installed unit is
stale. If it is already correct and the kill persists, the boot is exceeding
even the derived budget — raise `HERMES_SYSTEMD_TIMEOUT_START_SEC` explicitly
and record why.

### `hermes --version` says "a source update is unfinished"

Unrelated to the boot budget. That message comes from
`hermes_cli/venv_sync.py` and fires only when the **completion-pending
marker** for the install exists:

```bash
ls -la ~/.hermes/installs/*/source-completion-pending
```

If the marker is absent, the warning cannot fire. If it is present, run
`hermes update` from a shell to finish the update.

### The generator emits `Type=simple` but the installed unit says `Type=notify`

Almost always the `HERMES_HOME` trap described in [Operation](#operation):
you generated from a profile home. Check the `HERMES_HOME` the installed
unit pins and generate against that same home.

## Dependencies

- `hermes_cli/gateway.py` — `generate_systemd_unit()`,
  `_derived_systemd_timeout_start_sec()`, `_systemd_timeout_start_sec()`.
- `hermes_startup_watchdog.py` — the constants mirrored here
  (`DEFAULT_STARTUP_WATCHDOG_TIMEOUT_S`, `_MAX_CPU_EXTENSIONS`, `_MAX_LEASE_S`).
- `tests/hermes_cli/test_systemd_watchdog_unit.py` — 3 tests pinning the
  derivation (scales with DB size, exceeds the watchdog budget, sane with no
  DB).
- `cron/scheduler.py` — `HERMES_CRON_MAX_RUNTIME`, the separate wall-clock
  cap on a single cron job.

## See Also

- `docs/wiki/services/gateway-systemd-run-lifecycle-guard.md` — the
  `systemd-run` laundered-restart guard (the other half of this card's C1).
- `docs/wiki/services/gateway-state-db-integrity-bounds-and-turn-lease-reclaim.md`
  — the state.db integrity check whose runtime this budget has to cover.
- `docs/wiki/services/gateway-watchdog-and-turn-reset.md` — the watchdog and
  unclean-exit classification.
- `docs/wiki/services/managed-worker-cgroup-isolation.md` — the `--scope`
  cgroup isolation that the lifecycle guard explicitly does not break.

## Change History

- **2026-11-29** (`t_1915c9a3`) — Replaced the fixed
  `_SYSTEMD_WATCHDOG_TIMEOUT_START_SEC = 2100` with a value **derived** from
  the startup-watchdog budget and the local `state.db` size
  (`_derived_systemd_timeout_start_sec()`), because the fixed constant
  assumed a single 900 s lease window and therefore SIGKILLed the gateway
  mid-integrity-check on a large database (2026-10-24 21:11:46 → restart
  loop). The override `HERMES_SYSTEMD_TIMEOUT_START_SEC` still wins, and a
  garbage override now falls back to the *derived* default rather than the
  old constant. Three tests added in
  `tests/hermes_cli/test_systemd_watchdog_unit.py` pin the derivation.
  Verified against the live host: the derived value for
  `HERMES_HOME=/home/serveradmin/.hermes` (1.12 GiB `state.db`) is
  **4200 s**, which is exactly the value in the **installed** unit — so the
  generator and the installed unit now agree (previously the committed
  generator emitted 2100 s against an installed 4200 s).
