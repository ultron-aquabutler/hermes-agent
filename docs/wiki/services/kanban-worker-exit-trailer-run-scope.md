# Kanban Worker Exit Trailer — Run-Scoped Lookup

A Kanban worker's exit code is read from the exit trailer the worker writes into
its **per-task log**. That log is append-mode and **shared by every run of the
same card**, so "the last trailer in the file" is not necessarily the trailer of
the run being classified.

Before this fix the lookup was unscoped: a run that died silently (killed, OOM,
never reached its exit epilogue) left no trailer of its own, so the sweep read
the **previous run's** trailer and booked it as this run's outcome. A previous
run's `rc=0` became a confident **false-success** — a clean exit recorded for a
run that never produced anything. The dispatcher's `crashed=N` counter is
derived from that exit code, so the counter could be **flattered** by a stale
trailer in the re-run case.

The fix has **two halves**, and both are needed — the second one closes a path
the first one cannot reach:

| Half | Closes | Landed in |
|---|---|---|
| **1 — run-scoped trailer** | the run inherits the **previous run's** trailer | `a09c38a3a65` |
| **2 — pid-scoped reap registry** | the run inherits a **recycled pid's** exit status | `8c4ece907d6` |

Half 1 alone is not sufficient, because the reap registry **outranks** the log:
when the registry has an entry for the pid, the trailer is never consulted.

Written 2026-11-29 by @friday, for kanban `t_e2a2f078`.

## Overview

### The defect

`hermes_cli/kanban_db_dispatch.py` — `_worker_log_exit_code()` read the shared
per-task worker log and took the **last** trailer in it, with no run scoping.
The comment in the old code said so plainly: *"Last trailer wins — the log is
append-mode across re-runs."*

The lookup is reached from `_classify_dead_worker_exit()` when the reap registry
has no result for the pid — which is the normal case for a per-tick dispatcher
process, because `_recent_worker_exits` only knows children of the process
running the sweep.

### What it looked like in production

On the `homelab` board, runs **41322, 41338, 41360** and **43754** were each
booked with an exit code taken from an **earlier** run of the same card. Three
of them recorded `exit_code: 0` together with `protocol_violation: true` — a
clean exit booked for runs that had died.

The same defect was visible in the raw logs: `t_c7b585e8.log` held **259**
exit trailers, `t_1c26d7de.log` held **249**, all in one file per card.

### Why it is worse than a wrong number

Two things compound it:

1. **The booking is a false-success.** A run recorded as a clean `rc=0` protocol
   violation looks like a worker that did its job and skipped the paperwork.
   The board shows `ready`, the failure counter is not incremented, and the
   retry budget never trips.
2. **The `crashed=N` counter is derived from it.** The dispatcher log's
   `crashed=N` is a sum over these exit codes, so in the re-run case it can be
   flattered. A "crashed=0 means healthy" reading is only sound for cards whose
   worker wrote its own trailer.

## Architecture

| Piece | Location | Role |
|---|---|---|
| `KANBAN_WORKER_EXIT_TRAILER` | `hermes_cli/quiet_single_query.py` | `"[kanban-worker-exit] rc="` — the trailer prefix |
| `KANBAN_WORKER_EXIT_TRAILER_RUN` | `hermes_cli/quiet_single_query.py` | `" run="` — the run-id suffix separator |
| `worker_exit_trailer(code, run_id=None)` | `hermes_cli/quiet_single_query.py` | Builds the trailer; stamps the run id when one is known |
| `exit_single_query()` | `hermes_cli/quiet_single_query.py` | The quiet worker's exit epilogue — writes the trailer to stderr |
| `main()` | `hermes_cli/kanban_worker_client.py` | The managed worker client's exit epilogue — writes the trailer |
| `_EXIT_TRAILER_STAMPED_RE` | `hermes_cli/kanban_db_dispatch.py` | Matches `[kanban-worker-exit] rc=<code> run=<id>` and captures both |
| `_worker_log_exit_code()` | `hermes_cli/kanban_db_dispatch.py` | Reads the trailer **for the run being classified** |
| `_slice_log_for_run()` | `hermes_cli/kanban_db_dispatch.py` | Slices the shared log to one run's own segment |
| `_worker_final_output()` | `hermes_cli/kanban_db_dispatch.py` | Reads the worker's last words — now scoped to the run too |
| `_classify_dead_worker()` / `_classify_dead_worker_exit()` | `hermes_cli/kanban_db_dispatch.py` | Book the death; now take `run_id` and `runs_before` |
| `_reclaim_dead_workers()` | `hermes_cli/kanban_db_dispatch.py` | SELECTs `current_run_id` and counts the card's earlier runs |
| `_spawned_worker_runs` | `hermes_cli/kanban_db_dispatch.py` | `pid -> run_id` — binds a spawned worker pid to the run it was spawned for |
| `_remember_spawned_worker_run()` | `hermes_cli/kanban_db_dispatch.py` | Records the pid→run binding at the spawn site |
| `_record_worker_exit()` | `hermes_cli/kanban_db_dispatch.py` | Records a reaped exit status **with** the run that owns the pid |
| `_worker_exit_code_for_run()` | `hermes_cli/kanban_db_dispatch.py` | Uses a reaped status only if the pid is **this run's** worker |
| `HERMES_KANBAN_RUN_ID` | spawn environment | The run id the dispatcher exported for the worker |
| `managed_run_exit_code()` | `hermes_cli/kanban_owner_recovery.py` | A managed run's authority-recorded exit — already exact-run scoped |

### The trailer format

```
[kanban-worker-exit] rc=0 run=41322
```

The run id was already available to the worker at trailer-write time:
`_default_spawn()` exports `HERMES_KANBAN_RUN_ID` from `task.current_run_id`.
The managed worker client captures it **before** `_submit()` strips the
`HERMES_KANBAN_*` variables from the environment, so it is available in the
`finally:` block that writes the trailer.

### The lookup rules

`_worker_log_exit_code(task_id, board=..., run_id=..., runs_before=...)`:

| Log contents | `run_id` given | Result |
|---|---|---|
| A stamped trailer for **this** run | yes | that run's exit code |
| Stamped trailers, **none** for this run | yes | `None` — this run left no trailer; another run's exit is not reported |
| Stamped trailers only | no | the newest code, but only if every stamped trailer agrees on it |
| Only an **unstamped** trailer | yes | the code, but **only** on the card's first run (`runs_before == 0`) |
| Only unstamped trailers | yes, later run | `None` — an unstamped trailer cannot be attributed to this run |
| No trailer at all | — | `None` |

Once **any** stamped trailer exists, the stamp is authoritative: an unstamped
trailer beside it is stale evidence, not a witness for this run.

### The legacy rule, and why it is shaped that way

A trailer written before the run id was stamped carries **no identity**, so
there is no way to tell which run wrote it. The per-task log is append-mode, so
that trailer may belong to any earlier run of the card.

It is accepted **only on the card's first run**, where the card has had exactly
one run and the trailer is the only plausible witness — refusing it there would
lose a real exit code for no gain. On any later run it is refused, and the run
is booked as a plain crash: the honest answer for a run that left no evidence of
its own.

Legacy logs are the one case this fix cannot fully rescue. For the **output**
slice, unstamped trailers are matched **positionally** (trailer *i* ends run
*i*), which is exact as long as every run reached its exit epilogue. A run that
did not is skipped by the ordinal, and the slice lands on the wrong run rather
than on no run.

### The boundaries that were deliberately preserved

* **Managed runs are untouched.** `managed_run_exit_code()` already joins
  through `tasks.current_run_id` and validates the claim lock and PID, so its
  exit code is exact-run scoped. It remains authoritative and takes precedence.
* **A pid the dispatcher knows nothing about keeps the legacy behaviour.**
  The registry is the only evidence there is for such a pid; refusing it would
  lose a real exit code for no gain.

### The reap registry — the second half

`_recent_worker_exits` is keyed by **bare pid**. The gateway reaps **every**
child it ever had (`waitpid(-1)`), Linux **recycles** pids, and the registry's
"duplicate pids overwrite (latest wins)" rule means a recycled pid inherits
whatever status an earlier, unrelated child left behind.

Booked as this run's verdict, that foreign `rc=0` is the same false-success
half 1 exists to prevent — and it **silences** the run-scoped trailer, because
the registry outranks the log. Half 1 cannot reach it.

Measured on the `homelab` board (t_ee502c27, 2026-11-30): run 62994 wrote
`rc=1 run=62994` and was booked `exit_code=0` / `protocol_violation`, while run
62995 one tick later wrote `rc=1 run=62995` and was booked `exit_code=1` /
`crashed`. Both runs carried the same worker output.

The fix binds each spawned worker pid to the run it was spawned for
(`_spawned_worker_runs`) and records that run id alongside the reaped exit
status. A status whose owner run differs from the run being classified is
reported as `unknown`, so the caller falls back to the run-scoped trailer.

| Situation | Result |
|---|---|
| The pid is **this run's** worker | its own exit status is used |
| The pid belongs to a **different** run (recycled) | `unknown` — the trailer is consulted instead |
| The dispatcher knows **nothing** about the pid | legacy behaviour — the registry is the only evidence |

### The output slice

The same shared log was also the source of the worker's last words, so it had
the same defect: a silent run was quoted the **previous** run's explanation as
its own. `_worker_final_output()` now slices the log to the run's own segment
before trimming:

* **Stamped trailers** — the boundary is found by **identity**: the run's own
  trailer closes its slice, the previous run's trailer opens it.
* **A run with no trailer of its own** — its slice runs from the previous run's
  trailer up to the next run's trailer, or to the end of the log.

## Operation

Both behaviours are automatic. No operator action is required.

The dispatcher needs a **gateway restart** to pick up the change — the gateway
executes from the working tree and keeps the old code in memory until it
restarts. **Both halves need it**: half 1 changed the reader and the writer,
half 2 changed the registry and the classifier. A gateway running half 1 only
still books a recycled pid's `rc=0`.

```bash
systemctl --user show hermes-gateway.service -p ActiveState
```

To confirm the running gateway actually loaded the fix:

```bash
cd /home/serveradmin/.hermes/hermes-agent
git log -1 --format='%h %s'
```

To confirm the **running process** is not older than that commit (a merge alone
does not activate code):

```bash
systemctl --user show hermes-gateway.service \
  -p ExecMainStartTimestamp -p MainPID
git log -1 --format=%cI 8c4ece907d6
```

If the service's start timestamp is **earlier** than the commit's, the fix is on
disk but **not live**.

To see whether a card's log holds stamped trailers (post-fix workers) or only
unstamped ones (pre-fix workers):

```bash
grep -c 'kanban-worker-exit.*run=' \
  /home/serveradmin/.hermes/kanban/boards/homelab/logs/<task_id>.log
```

A count of **0** means the log predates the fix, and its unstamped trailers are
matched by position rather than identity.

To compare a card's booked exit code against the trailers in its own log:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT id, outcome, metadata FROM task_runs
     WHERE task_id = '<task_id>' ORDER BY id DESC LIMIT 5;"

grep 'kanban-worker-exit' \
  /home/serveradmin/.hermes/kanban/boards/homelab/logs/<task_id>.log
```

The run's `metadata.exit_code` must match the trailer carrying **that run's**
`run=` id — not the last trailer in the file.

## Configuration

There is no knob. The behaviour is fixed by construction:

| Knob | Value | Where |
|---|---|---|
| `HERMES_KANBAN_RUN_ID` | the run id, exported at spawn | `_default_spawn()` in `hermes_cli/kanban_db_dispatch.py` |

## Troubleshooting

### A card is booked `crashed` with no `exit_code` in its metadata

That is the fix working. The run left **no exit trailer of its own** — it was
killed, OOM'd, or died before its exit epilogue — so there is no exit code to
report. Before this fix it would have inherited another run's trailer and
reported a confident (and wrong) `rc=0`.

Check whether the worker really died:

```bash
grep -c 'kanban-worker-exit' \
  /home/serveradmin/.hermes/kanban/boards/homelab/logs/<task_id>.log
```

### A card's `worker_output` is empty but the log has text

The output is now sliced to the run's own segment. If the run left no trailer,
its slice runs from the **previous** run's trailer onward, so text written
before the previous run's trailer is correctly excluded.

### A run's exit code looks like it came from the wrong run

Check the log's trailers and the run's metadata side by side (commands above).
If the log holds only unstamped trailers, the run ids are not in the log and
the match is positional.

### The protocol-violation streak stopped building

The violation budget counts consecutive clean exits. On the fixed code each
worker writes a **stamped** trailer, so the streak still builds across re-runs.
A card whose workers are on the **pre-fix** code writes unstamped trailers, and
those are refused on a re-run — so the streak stops there. Restart the gateway
so the workers run the fixed code.

### The dispatcher counter and the per-task log disagree

`crashed=N` is a sum over the booked exit codes. Before this fix it could be
flattered by a stale trailer in the re-run case. After it, the counter reflects
each run's own trailer — but only for cards whose worker wrote one.

### A run is booked `protocol_violation` but its own trailer says `rc=1`

That was the **second half** of the defect: the run's own trailer was correct,
but the reap registry held a **recycled pid's** exit status — a clean `rc=0`
from an earlier, unrelated child — and the registry outranks the log. Half 1
(run-scoped trailer) could not reach this path; half 2 binds the pid to the run
that owns it, so a foreign status is reported as `unknown` and the trailer is
consulted instead.

Check whether the pid was recycled:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT id, outcome, metadata FROM task_runs
     WHERE task_id = '<task_id>' ORDER BY id DESC LIMIT 5;"
```

Each run's `metadata.exit_code` must now match the trailer carrying **that
run's** `run=` id — never a status inherited from a recycled pid.

### A run that genuinely died is now booked `crashed` instead of `clean`

That is both halves working. A run with no trailer of its own and no exit
status of its own has **no** evidence — and the honest booking for it is a
crash, not a clean exit inherited from a neighbour.

## Dependencies

- `hermes_cli/quiet_single_query.py` — the trailer format and the quiet
  worker's exit epilogue.
- `hermes_cli/kanban_worker_client.py` — the managed worker client's exit
  epilogue; captures `HERMES_KANBAN_RUN_ID` before the environment is stripped.
- `hermes_cli/kanban_db_dispatch.py` — the lookup, the slice, the classification
  and the reclaim sweep.
- `hermes_cli/kanban_db.py` — `worker_log_path()` (one append-mode log per
  card) and `read_worker_log()`.
- `hermes_cli/kanban_owner_recovery.py` — `managed_run_exit_code()`, the
  already-scoped authority path.
- `tests/hermes_cli/test_kanban_worker_exit_trailer_run_scope.py` — the
  run-scoping behaviour.
- `tests/hermes_cli/test_kanban_worker_exit_trailer.py` — the classification
  and the legacy-compat boundary.

## See Also

- `docs/wiki/services/kanban-rate-limit-retry-budget.md` — the sibling bound on
  the same dispatcher: an attempt-count budget for the quota-wall path.
- `docs/wiki/services/kanban-aux-fallback-and-auth-block-cooldown.md` — the
  other dispatcher guard that can hold a card back.
- `docs/wiki/services/deploy-branch-guard.md` — the guard that stops a board
  from dispatching at all.

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-11-30 | **Second half of the fix landed.** The reap registry is now run-scoped: `_spawned_worker_runs` binds each spawned worker pid to the run it was spawned for, `_record_worker_exit()` stores that run id alongside the reaped exit status, and `_worker_exit_code_for_run()` uses a status only when the pid is the run being classified. A recycled pid's foreign `rc=0` is reported as `unknown`, so the run-scoped trailer is consulted instead. This closes the false-success path the run-scoped trailer could **not** reach, because the registry outranks the log. Page extended to document it. | `8c4ece907d6` |
| 2026-11-30 | **Page committed** to `docs/wiki/services/kanban-worker-exit-trailer-run-scope.md` in the `hermes-agent` repo — the page had been written and published to the vault but never committed, so the repo copy was missing while the vault copy existed. Content unchanged from the vault copy at `Homelab/10-Services/Kanban/kanban-worker-exit-trailer-run-scope.md`. Adds no code. | `53cee826f9` |
| 2026-11-29 | Worker exit trailers are stamped with their run id (`[kanban-worker-exit] rc=<code> run=<id>`) and `_worker_log_exit_code()` matches only the trailer belonging to the run being classified. A run that left no trailer of its own is booked as a plain crash instead of inheriting an earlier run's `rc=0`; the worker's output slice is scoped the same way. Unstamped (legacy) trailers are still honoured on a card's first run, and refused on a re-run where they cannot be attributed. Fixes the false-success path behind the 2026-11-29 crash-loop investigation (runs 41322/41338/41360/43754). | `t_e2a2f078` |
