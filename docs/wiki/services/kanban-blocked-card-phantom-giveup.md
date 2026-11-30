# Kanban Breaker: No Phantom Give-Up on an Already-Blocked Card

## Overview

On 2026-11-30, card `t_fea7dcbf` opened with a specific hypothesis about the
cause of the Telegram DM flood that hit the `homelab` board on 2026-11-29:

> The quota-park accounting only considers cards in `ready` / `running`. A card
> that has already tripped to `blocked` falls OUTSIDE the park scope, so it is
> never parked and its stale `consecutive_failures` counter is left in place.
> The breaker then re-trips on that stale counter and emits `gave_up` again.

**The hypothesis was half right and half wrong, and the difference matters.**

### What the hypothesis got wrong

The 375 `gave_up` events from the 2026-11-29 17:00–20:10Z storm did **not**
come from the breaker re-reading a stale counter. They came from a **rate-limit
give-up path that no longer exists in the tree**.

The live `gave_up` payloads carry keys that appear **nowhere** in the current
source:

```json
{
  "failures": 86,
  "effective_limit": 5,
  "limit_source": "dispatcher",
  "trigger_outcome": "rate_limited",
  "sticky": true,
  "rate_limit_retries": 5,
  "rate_limit_retry_limit": 5
}
```

`grep -rn "rate_limit_retries" --include=*.py .` returns **zero** hits in the
current tree. `git show a09c38a3a65^:hermes_cli/kanban_db_dispatch.py` shows the
emitter at old lines 1798–1799, with the `sticky` flags at 1674 / 1690 / 1700 /
1977. That path was **removed by `a09c38a3a65`** ("fix(kanban): park
quota-walled cards instead of giving up, and burst-cap the notifier",
2026-11-30 05:36:34Z).

So the storm was **pre-fix behaviour**, superseded — not a live defect that the
park fix merely failed to cover.

The counter also behaved the way the hypothesis predicted but for a different
reason. The `failures` field in the payloads climbs monotonically (3, 4, 5 …
75) while `rate_limit_retries` stays pinned at 5. That is the *old*
`_record_task_failure(force_trip=True)` path re-entering on every requeue and
incrementing the counter each time — not a single re-read of a stale value.

### What the hypothesis got right

The *mechanism* the hypothesis describes — "a `blocked` card's breaker can
re-trip and emit `gave_up` again with no new run" — **is real, was still live
in the current tree, and was still reachable after both landed fixes.**

`_record_task_failure()` flipped a card to `blocked` with:

```sql
UPDATE tasks SET status='blocked', consecutive_failures=?, last_failure_error=?
 WHERE id = ? AND status IN ('running', 'ready', 'review')
```

and then, **unconditionally**, appended a `gave_up` event and returned `True`.
The UPDATE's `rowcount` was never checked. On a card that was **already**
`blocked`:

- the status guard rejects the transition → `rowcount == 0`,
- the card does not change, the counter does not move, **nothing happens**,
- but the `gave_up` event is written anyway, and the caller is told the breaker
  tripped.

That is a **phantom give-up**: a terminal event for a card that was already
terminal. Each one is a notification. One stuck card, one DM per sweep — the
flood's tail.

### The park scope should NOT be widened

The card asked whether the quota-park scope should include `blocked` cards.
**It should not.** The park deliberately leaves the card dispatchable (`ready`)
and the respawn guard holds it until the deadline:

- A quota wall is **not the card's failure** and it is **not terminal** — the
  provider resets.
- A card that is `blocked` tripped for a *real* reason. Masking it behind a
  quota cooldown would hide a genuine failure behind a provider outage.
- The park never leaves a quota-walled card `blocked` in the first place, so
  widening the scope to `blocked` would only ever catch cards that are
  blocked for *other* reasons.

The invariant that makes this safe is asserted by a regression test: a card
parked behind a quota wall stays `ready` with `consecutive_failures == 0` and
never emits `gave_up`.

## Architecture

### The breaker transition and the phantom event

`hermes_cli/kanban_db_dispatch.py` → `_record_task_failure()`.

The trip branch does, in order:

1. Compute `failures = consecutive_failures + 1` and the effective limit
   (per-task `max_retries` > `failure_limit` > `DEFAULT_FAILURE_LIMIT`).
2. `UPDATE tasks SET status='blocked', … WHERE id=? AND status IN
   ('running','ready','review')`.
3. Append a `gave_up` event.
4. Return `True` ("the breaker tripped").

Steps 3 and 4 used to run regardless of whether step 2 changed anything.

### The fix

Step 2's cursor `rowcount` is now checked. `rowcount == 0` means the status
guard rejected the transition — the card was already `blocked`, or in some
other non-dispatchable state. The honest report is then **"nothing to trip"**:
no event, and `False`.

```python
cur = conn.execute(
    "UPDATE tasks SET status = 'blocked', "
    + ("claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
       "worker_started_at = NULL, " if release_claim else "")
    + "consecutive_failures = ?, last_failure_error = ? "
    "WHERE id = ? AND status IN ('running', 'ready', 'review')",
    (failures, error, task_id),
)
if cur.rowcount == 0:
    return False
```

### Why the return value matters

Six call sites consume `_record_task_failure`'s return value:

| Site | Consumer | Effect of the fix |
|---|---|---|
| `kanban_db_dispatch.py:2064` | `_account_crashes` → `auto_blocked` | A card that was not transitioned is no longer reported as auto-blocked. |
| `kanban_db_dispatch.py:2084` | same | same |
| `kanban_db_dispatch.py:2110` | same | same |
| `kanban_db_dispatch.py:3389` | spawn workspace failure → `result.auto_blocked` | same |
| `kanban_db_dispatch.py:3423` | spawn failure → `result.auto_blocked` | same |
| `kanban_db_dispatch.py:921` | return value ignored | no change |

Every site that *can* observe `False` is a path where the card was dispatchable
moments earlier (`running` at reclaim time, `running` at claim time), so the
UPDATE still succeeds and the behaviour is unchanged. The `False` branch only
fires for a card that is **already terminal**, which is exactly the case that
previously produced the phantom event.

### What is deliberately NOT changed

- **The counter is still preserved** on a blocked card. `recompute_ready()`
  refuses to auto-promote a card whose `consecutive_failures` has reached the
  limit, so the counter accumulates across cycles and the breaker cannot be
  defeated by an auto-recovery loop. A phantom trip must not advance it
  either — the regression test asserts the counter is untouched.
- **The park scope stays `ready` / `running`.** See above.
- **The park does not clear `consecutive_failures`.** It never charged it in
  the first place: a rate-limited requeue is explicitly *not* charged
  (`infrastructure=True` on the rate-limit path, and the rate-limit requeue
  path bypasses the breaker entirely). Live parked cards sit at
  `consecutive_failures == 0`.

## Operation

### Verifying the fix is live

The fix lives in `hermes_cli/kanban_db_dispatch.py`, which the **long-lived
gateway process** imports once at startup. A committed fix is not a live fix
until the gateway process is replaced.

```bash
# 1. Is the guard present in the committed tree?
git show HEAD:hermes_cli/kanban_db_dispatch.py | grep -c "if cur.rowcount == 0:"
# 0 = the booted commit does NOT have the guard; a reload is required.

# 2. Is the running gateway newer than the commit?
git log -1 --format=%ci
ps -o lstart= -p "$(pgrep -f 'hermes.*gateway' | head -1)"
# The process start time must be AFTER the commit time.
```

If the guard is missing from the booted commit, reload the gateway via a
transient unit (see `docs/wiki/services/kanban-notifier-burst-cap.md` for the
`systemd-run --user --unit=hermes-gw-restart-<epoch> --collect` pattern).

### Confirming no phantom give-ups remain

Read-only against the live board DB:

```bash
python3 - <<'PY'
import json, sqlite3
conn = sqlite3.connect("file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro", uri=True)
rows = conn.execute(
    "SELECT created_at, task_id, payload FROM task_events "
    "WHERE kind='gave_up' ORDER BY created_at DESC LIMIT 200"
).fetchall()
for r in rows[:20]:
    p = json.loads(r["payload"] or "{}")
    print(r["created_at"], r["task_id"], p.get("trigger_outcome"), p.get("failures"))
PY
```

A phantom give-up looks like a `gave_up` whose `failures` exceeds its
`effective_limit` by a wide margin and whose card was already `blocked` at the
time — e.g. `failures: 87` against `effective_limit: 2`.

## Configuration

No new configuration. The fix changes no knob, no limit, and no default.

## Troubleshooting

### A card is `blocked` and keeps re-emitting `gave_up`

**Pre-fix behaviour.** Check whether the booted gateway has the guard:

```bash
git show HEAD:hermes_cli/kanban_db_dispatch.py | grep -c "if cur.rowcount == 0:"
```

`0` means the running gateway is on a commit without the fix — reload it.

### A card is `blocked` and will not resume

Expected. `recompute_ready()` refuses to auto-promote a card at or over its
failure limit, and the counter is preserved deliberately. An operator action
(`kanban_unblock` / `reclaim_task`) resets it — see
`hermes_cli/kanban_db.py` around `recompute_ready` and `unblock_task`.

### The park does not cover a `blocked` card

By design. A quota-walled card is parked while `ready`, and the respawn guard
holds it. A card that is `blocked` tripped for a real reason and is not the
park's business. See `docs/wiki/services/kanban-rate-limit-retry-budget.md`.

### Checking whether a card is parked

```bash
# quota_parked events and their deadlines
python3 - <<'PY'
import json, sqlite3
conn = sqlite3.connect("file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro", uri=True)
for r in conn.execute(
    "SELECT created_at, task_id, payload FROM task_events "
    "WHERE kind='quota_parked' ORDER BY created_at DESC LIMIT 20"
):
    p = json.loads(r["payload"] or "{}")
    print(r["created_at"], r["task_id"], "until=", p.get("parked_until"),
          "streak=", p.get("streak"), "/", p.get("retry_limit"))
PY
```

## Dependencies

- `hermes_cli/kanban_db_dispatch.py` — `_record_task_failure()` (the breaker),
  `_account_crashes()` (its crash-path caller), `_rate_limit_candidates()` and
  `_account_rate_limits()` (the park).
- `hermes_cli/kanban_db.py` — `recompute_ready()`, `unblock_task()`,
  `reclaim_task()`; the counter-preservation rules.
- `hermes_cli/kanban_db_connect.py` — `write_txn` (IMMEDIATE transactions).
- `tests/hermes_cli/test_kanban_blocked_breaker_retrip.py` — the regression
  tests for this fix.
- `tests/hermes_cli/test_kanban_quota_park.py` and
  `tests/hermes_cli/test_kanban_quota_park_repark.py` — the park invariants.

## See Also

- `docs/wiki/services/kanban-rate-limit-retry-budget.md` — the quota park
  itself: why a quota wall parks instead of giving up, the board-wide budget,
  and the re-park loop.
- `docs/wiki/services/kanban-notifier-burst-cap.md` — the notifier burst cap
  and the stale-import lesson (a committed fix is not a live fix until the
  gateway process is replaced).
- `docs/wiki/services/kanban-block-loop-quarantine.md` — the block-loop
  detector, the other consumer of breaker state.
- `Homelab/10-Services/Kanban/` — vault copies of the Kanban service notes.

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-11-30 | **Page created.** `_record_task_failure()` no longer emits a phantom `gave_up` event on a card that was already `blocked`: the `UPDATE`'s `rowcount` is checked and the function returns `False` ("nothing to trip") when the status guard rejected the transition. The card's premise was **corrected**: the 2026-11-29 storm's 375 `gave_up` events came from the rate-limit give-up path removed by `a09c38a3a65` (the payload keys `rate_limit_retries` / `rate_limit_retry_limit` exist in no current source file), **not** from a stale-counter re-trip. The breaker mechanism the card described *was* real and was fixed. The quota-park scope was **deliberately not widened** to `blocked` — the park keeps the card `ready` and the respawn guard holds it; a `blocked` card tripped for a real reason. 7 new regression tests in `tests/hermes_cli/test_kanban_blocked_breaker_retrip.py`: 2 fail without the fix, all 7 pass with it; 28 pass across the three quota-park suites. The 82 remaining `tests/hermes_cli/` kanban failures are **pre-existing and unrelated** — reverting this fix produces *more* failures in the same files (10 vs 8), and the set difference against a clean-HEAD worktree contains only gateway-restart / spawn-toolset / terminal-cwd tests that reference neither the breaker nor the park. | `d881b72c631` |
