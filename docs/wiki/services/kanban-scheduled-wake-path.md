# Kanban Scheduled Wake Path (SCHEDULED_UNTIL)

The wake path is how a card parked in `scheduled` comes back on its own. It
answers one question on every dispatcher tick: *is there a card whose
`SCHEDULED_UNTIL` marker has elapsed, and if so, what is the defensible thing
to do with it?*

Written 2026-11-28 by @friday, for kanban card `t_e9e31d10`.

## Overview

`scheduled` is a valid status (`VALID_STATUSES` in `hermes_cli/kanban_db.py`),
but until this wake path landed **nothing in the live dispatcher acted on it**.
`recompute_ready` walks `('todo', 'blocked')` only, so a card parked in
`scheduled` was dispatched by nothing and reclaimed by nothing — the practical
effect was identical to `in_progress`: an orphan nobody owned.

Thirteen cards sat in `scheduled` on the `homelab` board when this was
diagnosed (2026-11-27): the FreeIPA/pihole cutover weekends, a human iMac
console action, a done-work MC migration, a vision triage card, and three
TOKEN BURN containment parks.

### The contract

A card opts into automatic waking by putting a marker in the reason recorded
on its `scheduled` task_event:

```
SCHEDULED_UNTIL=2026-11-30T02:00:00Z
```

The marker must be a **timezone-aware ISO 8601 timestamp** — `Z` or an explicit
`+HH:MM` offset. A naive timestamp (`2026-11-30T02:00:00`) is refused rather
than guessed at, because "UTC or local?" is not a question a machine can
answer from free text.

No marker means the schedule is **strictly manual**: only
`hermes kanban unblock` moves the card. That is the default and it is not a
failure mode.

### The marker says WHEN. The reason may also say WHAT.

A reason that carries both a marker and an explicit resume precondition is
**not** auto-promoted. The live TOKEN BURN containment parks are the worked
example:

```
TOKEN BURN containment: card parked to stop MiniMax spend.
SCHEDULED_UNTIL=2026-11-19T02:00:00Z. Resume only after: (1) sibling PHASE
cards are linked, (2) compaction-loop guard is live, (3) worker has a bounded
iteration budget.
```

The marker says when the timer expired. The clause says what must be true
first. Waking the card on the marker alone would re-run the exact failure the
park was written to stop — and the clause is prose no machine can verify.

So the sweep **defers** these to a human rather than guessing the clause was
satisfied. A deferred card is not an error; it is a card waiting for an
operator who can read the clause.

### The loss, and why this is a restore rather than a new feature

The wake path was not greenfield. It was written and merged on 2026-10-09
(commit `e4a66227a2`, "auto-promote scheduled tasks whose SCHEDULED_UNTIL
marker elapsed"), then **silently lost in a merge** on 2026-11-11
(`9751b155f6`).

That merge recorded the side branch as an ancestor while keeping the *first*
parent's version of `kanban_db.py` — the version without the wake path. So:

```
git merge-base --is-ancestor e4a66227a2 HEAD   # YES — reachable
git show HEAD:hermes_cli/kanban_db.py | grep promote_expired_scheduled  # 0 hits
```

The commit was in history; the behaviour was not in the tree. This is the
same failure class as the sibling `in_progress` defect — a merge that
satisfies `--is-ancestor` while dropping behaviour.

## Architecture

| Piece | Location | Role |
|---|---|---|
| `promote_expired_scheduled()` | `hermes_cli/kanban_db.py` | Finds and promotes cards whose marker elapsed |
| `_parse_scheduled_until()` | `hermes_cli/kanban_db.py` | Extracts + parses the marker from the schedule reason |
| `_scheduled_has_precondition()` | `hermes_cli/kanban_db.py` | Detects a resume-precondition clause |
| `unblock_task(..., allow_nested=True)` | `hermes_cli/kanban_db.py` | The canonical `scheduled`-exit path; now nestable |
| Caller | `hermes_cli/kanban_db_dispatch.py` | `dispatch_once` reclaim phase — **the function is not orphaned** |
| `scheduled_promoted` / `scheduled_promotion_deferred` | `DispatchResult` | Reports promotions and deferrals per tick |

The sweep runs in the **reclaim phase** of `dispatch_once`, immediately after
`recompute_ready`, so a promotion lands before the dispatch lane considers
ready work in the same tick.

### Disposition rules

| Condition | Target | Why |
|---|---|---|
| Marker elapsed, **no** precondition clause | `ready` (or `todo`) | the timer was the only condition |
| ...and a **parent is unfinished** | `todo` | `ready` would spawn a child whose upstream has not completed |
| Marker elapsed, **precondition clause present** | *(deferred)* | the clause is prose the sweep cannot verify — a human decides |
| Marker in the **future** | *(parked)* | the timer has not expired |
| Marker **absent** or unparseable | *(parked)* | the schedule was deliberate; the operator decides |
| Card **archived** | *(never touched)* | `archived` is a distinct status; the scan cannot reach it |

The parent re-gate is not reimplemented: `promote_expired_scheduled` calls the
existing `unblock_task`, which already re-derives the landing status from the
parent graph. One code path, one set of rules.

### Safety guards

- **Compare-and-set via `unblock_task`** — the status flip happens inside a
  write transaction with the source status read inside it, so an operator's
  concurrent fix is not clobbered.
- **No archived cards** — the scan is `status = 'scheduled'`; `archived` is a
  distinct status and cannot match.
- **No parent promotion while open** — inherited from `unblock_task`.
- **Idempotent** — a second sweep over the same card promotes nothing more,
  and the deferral event is written **once per park**, not once per tick.

## Operation

The sweep is automatic. No operator action is required.

To see which cards are parked in `scheduled` and what the sweep would do with
each:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/<board>/kanban.db?mode=ro" \
  "SELECT id, status, assignee FROM tasks WHERE status = 'scheduled' ORDER BY id;"
```

To inspect a card's schedule marker (the reason on the newest `scheduled`
event):

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/<board>/kanban.db?mode=ro" \
  "SELECT task_id, payload FROM task_events
    WHERE task_id = '<task_id>' AND kind = 'scheduled' ORDER BY id DESC LIMIT 1;"
```

To inspect the wake path's own audit trail:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/<board>/kanban.db?mode=ro" \
  "SELECT task_id, kind, datetime(created_at,'unixepoch') AS at, payload
    FROM task_events
    WHERE kind IN ('scheduled_promoted','scheduled_promotion_deferred')
    ORDER BY created_at;"
```

### Verified behaviour

Observed on the live `homelab` board, 2026-11-28 — the first tick after the
caller was wired promoted three cards with no human intervention:

```
t_aaa1a181  scheduled -> ready   scheduled_promoted  {"scheduled_until": 1794675600, "expired_by": 1150230}
t_ef832929  scheduled -> ready   scheduled_promoted  {"scheduled_until": 1794675600, "expired_by": 1150230}
t_f702fddb  scheduled -> ready   scheduled_promoted  {"scheduled_until": 1795280400, "expired_by": 545430}
```

and deferred the three TOKEN BURN parks, whose reasons carry a resume
precondition:

```
t_045c7cee  scheduled (deferred)  scheduled_promotion_deferred  {"scheduled_until": 1795053600, ...}
t_380891bd  scheduled (deferred)  scheduled_promotion_deferred  {"scheduled_until": 1795053600, ...}
t_8910ef7b  scheduled (deferred)  scheduled_promotion_deferred  {"scheduled_until": 1795053600, ...}
```

## Configuration

There is **no separate switch** for the wake path. It runs unconditionally in
the dispatcher's reclaim phase.

This is deliberate and differs from the invalid-status sweep, which shares the
`kanban.reconcile_orphans` gate. The reasoning: a `SCHEDULED_UNTIL` marker is
an **explicit request by the operator** to be woken at a stated time. It is a
timer, not a heuristic backstop over an unparseable status. An operator who
writes the marker has already asked for the behaviour; there is nothing for a
gate to protect against.

| Knob | Default | Where |
|---|---|---|
| Marker opt-in | per card | `SCHEDULED_UNTIL=<ISO8601>` in the schedule reason |
| Tick cadence | dispatcher tick | `hermes_cli/kanban_db_dispatch.py` |

## Troubleshooting

### A card with an elapsed marker is still parked

1. Confirm the marker is on the **newest** `scheduled` event — the sweep reads
   only the most recent one:
   ```bash
   sqlite3 "file:/home/serveradmin/.hermes/kanban/boards/<board>/kanban.db?mode=ro" \
     "SELECT payload FROM task_events
       WHERE task_id = '<task_id>' AND kind = 'scheduled' ORDER BY id DESC LIMIT 1;"
   ```
2. Confirm the reason names a **precondition clause** — that is a deferral,
   not a failure. Look for `scheduled_promotion_deferred` in the event log.
3. Confirm the timestamp is **timezone-aware**. `2026-11-30T02:00:00` is
   refused; `2026-11-30T02:00:00Z` is accepted.
4. Confirm the running gateway loaded the code. The dispatcher is
   **in-process**, so a code change needs a gateway restart to take effect:
   ```bash
   cd /home/serveradmin/.hermes/hermes-agent
   git log -1 --format='%h %s'
   systemctl --user show hermes-gateway.service -p ActiveState
   ```
5. Check the dispatcher log:
   ```
   kanban dispatch: N scheduled card(s) promoted on elapsed SCHEDULED_UNTIL, M deferred
   ```

### A card was deferred and you think it should have woken

Read the schedule reason. If it contains a resume precondition, the deferral
is correct — the clause is what the park was for. To wake it deliberately,
move it with the normal workflow rather than editing the database:

```bash
cd /home/serveradmin/.hermes/hermes-agent
./.venv/bin/python -m hermes_cli.main kanban unblock <task_id> "<reason>"
```

### A parked card has no marker and should never have woken

Correct behaviour. A `scheduled` card without a marker is a manual schedule
and only `hermes kanban unblock` moves it.

### The deferral event is being written every tick

That was a defect, fixed 2026-11-28: the deferral event is now written once
per park. If you see repeated `scheduled_promotion_deferred` rows with
identical payloads on the same card, the running gateway is executing an older
build — restart it.

## Dependencies

- `hermes_cli/kanban_db.py` — `promote_expired_scheduled`,
  `_parse_scheduled_until`, `_scheduled_has_precondition`, `unblock_task`,
  `write_txn`, `_append_event`.
- `hermes_cli/kanban_db_dispatch.py` — the `dispatch_once` reclaim-phase
  caller and the `DispatchResult` counters.
- `tools/kanban_tools_schemas.py` — `KANBAN_SCHEDULE_SCHEMA`, which documents
  the marker contract to the model that parks the card.
- `hermes_cli/kanban_db_connect.py` — `write_txn` (IMMEDIATE transactions) and
  the delegated-child write guard.
- `tests/hermes_cli/test_kanban_db.py` — the wake path's behaviour-contract
  tests.
- `~/mission-control/db/migrations/018_expand_status_check_scheduled.sql` —
  already applied to production; adds `scheduled` to the MC snapshot CHECK
  constraint so parked cards are visible rather than hidden.

## See Also

- `docs/wiki/services/kanban-invalid-status-reconciliation.md` — the sibling
  backstop for cards parked on a status the dispatcher does not understand.
  That sweep is gated by `kanban.reconcile_orphans`; this one is not.
- `docs/wiki/services/kanban-rate-limit-retry-budget.md` — the other
  dispatcher-side backstop that parks cards for operator triage.
- `docs/wiki/services/deploy-branch-guard.md` — the guard that can stop a
  board from dispatching at all.
- `Homelab/10-Services/Kanban/` — vault copy of the Kanban service notes.

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-11-28 | Wake path restored: `promote_expired_scheduled()` parses `SCHEDULED_UNTIL` from the schedule reason, promotes on elapsed markers, re-gates on the parent graph via `unblock_task`, and defers cards whose reason carries a resume precondition. Wired into the `dispatch_once` reclaim phase so the function is no longer orphaned. Behaviour lost from `e4a66227a2` in merge `9751b155f6` on 2026-11-11. | (this commit) |
