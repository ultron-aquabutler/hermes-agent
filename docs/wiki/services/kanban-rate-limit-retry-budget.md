# Kanban Rate-Limit Retry Budget

The rate-limit retry budget is the bounded backstop on the Kanban dispatcher's
quota-wall requeue path. It answers one question on every sweep: *has this card
already burned through its allowance of rate-limited retries?* — and if so, it
**parks** the card with a bounded, provider-aware cooldown until the quota
resets.

It does NOT give the card up, and it does NOT fire a per-card notification. A
provider quota wall is a provider event, not a card event: it is not the card's
fault, and it is not terminal — the provider resets.

Written 2026-11-16 by @friday, alongside the fix for the unbounded rate-limit
requeue loop (kanban `t_911cf02a`). Rewritten 2026-11-29 by @friday after the
quota-wall give-up storm (kanban `t_aa941a8e`).

## Overview

A worker that hits a provider quota wall exits with a dedicated sentinel exit
code (`KANBAN_RATE_LIMIT_EXIT_CODE`). The dispatcher reclaims that dead run and
releases the card back to `ready` so it can be retried later. That behaviour is
correct in isolation — a quota wall is not the worker's fault, and it is not the
card's fault either.

The defect was that **nothing bounded it**. The rate-limit path deliberately
does *not* charge `consecutive_failures`, so the ordinary circuit breaker never
saw it. The card was released to `ready` on every cooldown expiry and
re-dispatched forever.

Observed on `t_911cf02a` ("Implement isolated EZO carrier PCB layout"):

| Signal | Value |
|---|---|
| Total attempts | 95 |
| `rate_limited` outcomes | 76 |
| `crashed` outcomes | 13 |
| `timed_out` outcomes | 5 |
| `gave_up` | 1 |
| `consecutive_failures` after 95 attempts | **1** |
| Default-profile token burn | ~5.76M input / ~1.12M output tokens over 3 days |

Each attempt re-loaded the full card and repo context into the assignee's
profile. The last run ended with *"Iteration budget exhausted (150/150)"*.

### The bug was fleet-wide, not one card

`t_911cf02a` was simply the longest-running survivor. A board-wide census found
**twelve** cards carrying 831–874 rate-limited retries each, all spanning
**2026-11-12 02:25 → 2026-11-15 23:57** — a sustained fleet-wide quota wall that
hit every worker at once:

| Card | Rate-limited retries | Terminal state |
|---|---|---|
| `t_60858e28` | 874 | done |
| `t_a561fbcf` | 874 | done |
| `t_0b096051` | 873 | done |
| `t_b8440f76` | 873 | done |
| `t_2c268716` | 871 | done |
| `t_4b64e02d` | 870 | done |
| `t_d2cfb690` | 868 | done |
| `t_84af873d` | 865 | done |
| `t_82a6e967` | 861 | blocked |
| `t_b58061dd` | 842 | blocked |
| `t_14b09875` | 837 | done |
| `t_c383afe0` | 831 | done |

Every one of them shows `consecutive_failures` of **0 or 2** — the breaker never
saw the rate limits at all. Those cards reached `done`/`blocked` only because
their *other* outcomes eventually tripped the ordinary breaker, not because the
rate-limit path was bounded.

### The 2026-11-29 give-up storm (`t_aa941a8e`)

The first fix bounded the retry count by **giving the card up**. That was the
wrong terminal state. Measured on the live `homelab` board, 2026-11-29
17:00–20:10Z, during a single MiniMax quota wall (HTTP 429, `Token Plan usage
limit reached (2056)`):

| Hour (UTC) | `gave_up` events | `respawn_guarded` |
|---|---|---|
| 16 | 0 | 7 |
| 17 | 22 | 341 |
| 18 | 151 | 519 |
| 19 | 300 | 6 |
| 20 (partial) | 75 | 0 |

**375 cards gave up in two hours.** Each `gave_up` event on a card carrying a
`kanban_notify_subs` row delivers a per-card notification, and `homelab` alone
carries **264 subscriptions, all pointed at Bryan's DM (8943042074)**. That is
the "bunch of failed card notifications" Bryan received: 264 DMs for one
provider outage.

A representative `gave_up` payload:

```json
{"failures": 17, "effective_limit": 5, "limit_source": "dispatcher",
 "error": "pid 1445264 exited rate-limited (quota wall) — requeued without counting a failure",
 "trigger_outcome": "rate_limited", "retry_status": "ready", "sticky": true,
 "rate_limit_retries": 5, "rate_limit_retry_limit": 5}
```

Two defects, both now fixed:

1. **A quota failure is not a card failure.** The dispatcher treated five
   consecutive rate-limited requeues as terminal give-up, exactly as it would
   treat five worker crashes. A provider quota wall is not the card's fault and
   it is not permanent — it resets. Such a card must be **parked with a bounded
   cooldown**, not given up.
2. **The give-up fired a per-card user-visible notice.** Hundreds of cards
   dying for one shared reason should produce ONE aggregate notification
   ("provider quota wall — 300 cards parked until 00:00"), not 300 DMs.

### What this is NOT

This budget is **not** the protocol-violation budget. That one
(`_PROTOCOL_VIOLATION_SCAN_LIMIT` / `_protocol_violation_streak`) counts
consecutive worker protocol violations — a worker exiting without calling
`kanban_complete` or `kanban_block` — and is unchanged by this work.

It is also **not** the fix for the August 2026 completed/crashed alternation
seen on `t_1406958d`, `t_d59e3496`, `t_70f71747`, `t_6732317a`, `t_980e4e73`
(958–5,002 attempts each). Those events are all `completion_rejected_fpd`
("claimed files missing on disk") from a **separate, already-fixed** vault-path
verification subsystem. Every one of those events is dated 2026-08-20 through
2026-08-26; none occur in November. Breaking a violation streak on a genuinely
completed run is correct behaviour, not a bug.

### The opposite failure mode: parking forever

Kanban `t_3d00480e` is the mirror image of this defect. The respawn guard used
to park cards **forever** on stale quota text — a card that mentioned a quota
wall in an old run could never be dispatched again. Both defects have the same
root cause: a quota signal was being treated as a terminal card state.

The two together define one behaviour, now implemented: **park with a bounded,
provider-aware cooldown.** A quota failure parks the card, and the park always
expires.

## Architecture

| Piece | Location | Role |
|---|---|---|
| `DEFAULT_RATE_LIMIT_RETRY_LIMIT` | `hermes_cli/kanban_db_dispatch.py` | Default consecutive rate-limit allowance (5) |
| `_resolve_rate_limit_retry_limit()` | `hermes_cli/kanban_db_dispatch.py` | Reads `kanban.rate_limit_retry_limit` / env; falls back to the default |
| `_RATE_LIMIT_SCAN_LIMIT` | `hermes_cli/kanban_db_dispatch.py` | Closed runs walked when counting the streak (50) |
| `_rate_limit_streak()` | `hermes_cli/kanban_db_dispatch.py` | Counts the trailing run of consecutive `rate_limited` closed runs |
| `_account_rate_limits()` | `hermes_cli/kanban_db_dispatch.py` | Charges the budget; **parks** the card when the streak reaches the limit |
| `_park_rate_limited()` | `hermes_cli/kanban_db_dispatch.py` | Writes the `quota_parked` event + the park deadline |
| `_parse_quota_reset_seconds()` | `hermes_cli/kanban_db_dispatch.py` | Extracts the provider's stated reset time from the error text |
| `_park_seconds_for_quota()` | `hermes_cli/kanban_db_dispatch.py` | Provider-aware park duration, or a bounded default |
| `_quota_park_deadline()` / `_clear_quota_park_deadline()` | `hermes_cli/kanban_db_dispatch.py` | Read / consume the park deadline from the run metadata |
| `_batch_failure_deliveries()` | `gateway/kanban_watchers_notifier.py` | Collapses N per-card failure events into ONE message per destination |
| `_fmt_failure_batch()` | `gateway/kanban_watchers_notifier.py` | Renders the aggregate failure message |

The sweep collects rate-limited task IDs into `sweep.rate_limited` inside
`detect_crashed_workers`. After the main transaction closes, `_account_rate_limits`
runs **outside** it — the same shape as `_account_crashes`, which is likewise
outside the transaction because `_park_rate_limited` opens its own
`write_txn`. Calling it inside the transaction raises
`RuntimeError: write_txn: already inside a transaction`.

### The streak is consecutive-only

`_rate_limit_streak()` walks closed runs newest-first. A `rate_limited` run
extends the streak; **any** other closed run breaks it — a success, a crash, a
protocol violation. All three mean the worker got past the quota wall at least
once, so the card's budget resets. This is deliberately the same shape as
`_protocol_violation_streak`.

The consequence worth stating plainly: a card that alternates
`rate_limited → success → rate_limited → success` never reaches the budget.
That is correct — it is making progress.

### The park, not the breaker

When the streak reaches the limit, `_park_rate_limited()`:

- leaves the card in its **current dispatchable status** (`ready`) — it is
  NOT blocked, NOT `done`, and NOT `gave_up`;
- charges **zero** `consecutive_failures` — a quota wall is not a card failure;
- writes a **`quota_parked` event** (not a `gave_up` event) carrying the
  streak, the limit, the park duration and the absolute resume timestamp;
- stamps `quota_parked_until` into the metadata of the card's most recent
  `rate_limited` run.

`quota_parked` is deliberately not a terminal kind, so the notifier never
claims it and never pings on it. It is a provider event — visible on the board,
silent in the chat.

### The park deadline is provider-aware

A quota wall names its own recovery time. MiniMax answers a 429 with
*"Token Plan usage limit reached (2056) ... Limit resets at 00:00"*; other
providers say the same in their own words. `_parse_quota_reset_seconds()`
understands the two shapes providers actually use:

- a **clock time** — "Limit resets at 00:00", "resets at 3:30 PM" — resolved
  against the current day, rolling to **tomorrow** when the clock time has
  already passed today (the provider names the boundary the quota lifts at, and
  it has not lifted yet);
- a **relative time** — "resets in 42 minutes", "try again in 2 hours" — used
  directly.

When the text carries no usable reset time, the park falls back to a bounded
default (`HERMES_KANBAN_QUOTA_PARK_SECONDS`, default 3600s / 1 hour). The
default is deliberately generous: cards parked for an hour behind a wall that
lifts in ten minutes cost nothing (they are parked, not failed), while cards
parked for five minutes against a wall that says "resets at midnight" burn a
worker slot and a full card-context reload every five minutes for hours.

The park is bounded on both ends: at least 60 seconds, at most 24 hours.

### The park holds and then releases

`check_respawn_guard()` consults the park deadline **before** the generic
rate-limit cooldown — the park deadline is the more specific statement about
the card (it was computed from the provider's own reset time). While the park
is live the guard returns `"quota_parked"` and the card is not dispatched.

Once the deadline passes, the guard **consumes** the stamp and releases the
card. If the wall is still up, the next rate-limited requeue grows the streak
and parks the card again with a **fresh** deadline computed from the new error
text — so a provider that keeps extending its reset time keeps the card parked
longer, and a provider that recovers lets it through.

Without this ordering the park was decorative: the card sat in `ready` and the
generic 5-minute rate-limit cooldown let it straight back into the wall that
had just parked it.

### A parked card is never re-parked (the re-park loop)

A park must be **idempotent**. `_account_rate_limits()` skips any card that
still carries a park stamp — **expired or not**:

```python
if _quota_park_deadline(conn, tid) is not None:
    continue
```

The stamp is the **guard's** to consume. `check_respawn_guard()` clears it when
the deadline elapses and lets the card resume on its own; only a NEW
`rate_limited` run (which carries no stamp) may park the card again. That is
what keeps the park **bounded**: the card comes back, tries, and if the wall
is still up it is parked again with a fresh deadline.

Two distinct bugs lived here, and the difference matters:

**The LIVE case** (fixed by `74ee2c8f6c`) — the deadline was still in the
future and the reclaim phase pushed it forward anyway. The guard skipped only
a *live* deadline:

```python
park_until = _quota_park_deadline(conn, tid)
if park_until is not None and park_until > int(time.time()):
    continue
```

**The EXPIRED case** (fixed by the commit in this page's Change History) — the
deadline had *just* elapsed. `_dispatch_once_locked()` runs the **reclaim**
phase (`_run_reclaim_phase()` → `_account_rate_limits()`) **before** the
**spawn** phase (where `check_respawn_guard()` runs). So at the tick where the
deadline elapsed, the reclaim phase re-parked the card with a FRESH
`now + park_seconds` deadline. The spawn phase then saw that brand-new live
deadline and returned `"quota_parked"` — the card never got an attempt, the
streak never broke, and the next tick re-parked it again. Frozen forever, with
a provider wall that had in fact lifted hours earlier:

```
t_b6e92eb7  streak=5  park 17:25:32 -> 18:25:32
            streak=5  park 18:25:50 -> 19:25:50   ... no attempt
```

**Symptom (2026-11-30 13:04Z / 2026-12-01 01:49Z):** 35 cards on `homelab`
sat in `ready` with a live `quota_parked` guard and **zero run attempts**,
some since 03:26Z the previous day. Every park event advanced the deadline by
exactly +3600 s while the rate-limit **streak stayed frozen** at the same
value for hours. The provider was healthy throughout — zero new `rate_limited`
runs. The cards could never reach the provider to find that out.

**Symptom in one line:** a `quota_parked` deadline that advances by a whole
fresh park on every tick, with **no worker attempt in between** and an
unchanged streak.

Note the trap this exposed: a `parked_until` that keeps moving forward looks
identical to a provider that keeps extending its reset time. It is not. A
provider-driven extension changes the park **seconds**, and it is bounded at
24 hours per park. A re-park loop advances the deadline by a whole fresh park
on **every tick** and is unbounded — see
[Troubleshooting](#a-card-is-stuck-parked-and-never-resumes).

Without the guard entirely the park was self-extending, and the card could
never reach the provider to discover the wall had lifted:

1. `_rate_limit_candidates()` selects every `ready`/`running` card with **any**
   `rate_limited` run — it does not exclude a card that is already parked.
2. `_park_rate_limited()` then stamped `until = now + park_seconds`
   unconditionally.
3. The deadline slid forward one full park **every dispatcher tick**, and the
   guard held the card the whole time, so no worker ever ran.
4. The deadline could therefore never elapse. The card was pinned forever.

**Symptom (2026-11-30, `t_96965e67` and 48 other homelab cards):** 44
`quota_parked` events on one card in ~17 minutes — one per tick — all
referencing the **same stale** `rate_limited` run, with `parked_until` always
~3600 s in the future. Four cards reached 110 events each; 2417 events
fleet-wide. The provider wall had already lifted (zero HTTP 429s in the gateway
log) yet the cards could not dispatch. The block-loop detector finally routed
them to `triage`.

**Symptom in one line:** a card that has many `quota_parked` events and has
never produced a worker attempt since its last real run.

### The guard event is written ONCE per (reason, bound), not once per tick

Every guarded card used to get a `respawn_guarded` row on **every dispatcher
tick**, unconditionally. A card that is legitimately parked behind a provider
quota wall therefore accumulated one row per tick for the whole park — a state
that never changed, recorded thousands of times:

```
aquabutler t_1b97110e   1,045 rows   (park deadline 1h out)
aquabutler t_2993e72b   1,045 rows
aquabutler t_b1fe795a   1,045 rows
```

That is the event storm: it grew the `homelab` board DB to 131MB with 223k
guard events, and it made the *useful* events hard to find — a card that
genuinely changed state looked the same as one that had been parked for days.

The row is now written **once per (reason, bound)**:

- **reason** — `quota_parked`, `quota_cooldown`, `blocker_auth`,
  `rate_limit_cooldown`, `recent_success`, `active_pr`.
- **bound** — the deadline that limits the current reason, when the reason has
  one. `quota_parked` is bounded by the provider's stated reset time;
  `quota_cooldown` is bounded by the latest ended run plus the quota-block
  window. Every other reason is bounded by a policy constant and carries no
  per-card deadline.

The row is re-emitted when the reason changes, when the bound changes (the
provider pushed its reset time out — new information), or when something else
happened on the card since (so `hermes kanban tail` stays current). When
nothing has changed, the tick writes nothing.

`hermes kanban tail` still shows WHY a card looks stuck: the row is there, it
names the reason, and it carries the deadline it is waiting for:

```json
{"reason": "quota_parked", "until": 1796097337}
```

**Symptom this fixes:** a card with hundreds of identical `respawn_guarded`
rows and no attempt in between — the state never changed, only the row count.

### Per-task override

A task's `max_retries` overrides the default allowance, matching the
protocol-violation budget's behaviour. A card that legitimately needs more
quota-wall retries can ask for them.

### Failure notifications are batched

The notifier claims each subscription's events independently, so 264 cards with
`gave_up` events meant 264 independent pings. `_batch_failure_deliveries()`
runs after the per-card claim and groups the **failure** events
(`gave_up`, `crashed`, `timed_out`) by destination — `(board, platform, chat_id,
thread_id)` — so each destination gets ONE message listing the affected cards.

The per-card bookkeeping is unchanged: every card's events are still claimed,
still advanced, and still rewound on a send failure. Batching affects only how
many MESSAGES go out, never whether an event is lost. Each batch member
records its ping against **its own** subscription, so `last_ping_event_id`
stays accurate per card.

A group of ONE is left exactly as it was — one card failing produces the same
message it always did. Non-failure events (`completed`, `review_requested`,
`blocked`, …) are never batched: they carry per-card content, and collapsing
them would lose the handoff detail the recipient needs.

## Operation

The budget and the park are automatic. No operator action is required.

To observe a card's current rate-limit streak against the live board:

```bash
cd /home/serveradmin/.hermes/hermes-agent
./venv/bin/python3 -c "
import sqlite3, sys
sys.path.insert(0, '.')
from hermes_cli import kanban_db_dispatch as kd
c = sqlite3.connect(
    'file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro',
    uri=True,
)
c.row_factory = sqlite3.Row
for t in ('t_911cf02a',):
    print(t, 'streak =', kd._rate_limit_streak(c, t))
"
```

To see which cards carry a rate-limit history:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, count(*) AS rate_limited
     FROM task_runs WHERE outcome = 'rate_limited'
    GROUP BY task_id ORDER BY rate_limited DESC LIMIT 10;"
```

To see which cards are currently parked behind a quota wall:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT id, status, consecutive_failures, max_retries
     FROM tasks WHERE status IN ('ready','running')
    ORDER BY id LIMIT 20;"
```

A parked card is `ready` — it looks like ordinary queued work. The park
deadline lives in the run metadata:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, id AS run_id, json_extract(metadata,'\$.quota_parked_until') AS parked_until
     FROM task_runs
    WHERE json_extract(metadata,'\$.quota_parked_until') IS NOT NULL
    ORDER BY parked_until DESC LIMIT 20;"
```

To see the park events themselves:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, payload FROM task_events
    WHERE kind = 'quota_parked' ORDER BY id DESC LIMIT 10;"
```

### Scope: the budget is evaluated BOARD-WIDE

The budget is **not** charged only when a worker dies in the current sweep.
On every reclaim phase the dispatcher evaluates it across every card that is
actually **dispatchable** — `ready` and `running`. Cards that are already
`blocked`, `done`, `scheduled`, `archived` or `cancelled` are skipped: they
are not going to be re-dispatched, so charging them would only churn the
board.

This matters. The narrow version — charging only inside
`detect_crashed_workers`, i.e. only for workers that died in the current
sweep — bounded only the **next** loop. A card whose rate-limited runs were
recorded *earlier* but which was still sitting in `ready` (waiting out its
cooldown, or never re-dispatched because the quota is still exhausted) was
never re-evaluated, so an already-over-budget card stayed dispatchable
forever.

Live proof of that gap: `t_778ba4e0` (ready, streak 5) and `t_0fefaf72`
(running, streak 5) sat unparked across repeated dispatcher ticks under the
narrow version.

### Verified behaviour

After the 2026-11-29 change, an end-to-end run against an isolated board,
driving the production `detect_crashed_workers()` sweep path, produces:

```
budget limit = 5
hit 1: status='ready'   consecutive_failures=0  streak=1  parked=False
hit 2: status='ready'   consecutive_failures=0  streak=2  parked=False
hit 3: status='ready'   consecutive_failures=0  streak=3  parked=False
hit 4: status='ready'   consecutive_failures=0  streak=4  parked=False
hit 5: status='ready'   consecutive_failures=0  streak=5  parked=True
E2E PASS: card parked (not given up) at the budget, resumable, no open runs
```

Three properties are worth reading off that trace:

1. Under the budget the card requeues `ready` with **zero** failures charged.
2. At the budget the card is **parked, not blocked** — it stays `ready`, stays
   at zero failures, and gets a `quota_parked` event.
3. No `gave_up` event is ever written for a quota wall.

The unit test group covering this is
`tests/hermes_cli/test_kanban_quota_park.py` (13 tests), plus
`tests/hermes_cli/test_kanban_quota_park_release.py` and
`tests/hermes_cli/test_kanban_quota_park_repark.py` for the release and
re-park invariants.

### Verified live (2026-12-01, `homelab` board)

Measured on the live board DB, counting `task_events` from the moment the fix
went live (2026-11-30 06:16:52Z, gateway restart):

| Signal | Value |
|---|---|
| Quota-driven `gave_up` events | **0** |
| Total `gave_up` events | 6 (all `crashed`=4 / `timed_out`=2 — genuine card failures) |
| `quota_parked` events | 2417 across 70 distinct cards |
| `rate_limited` runs | 415 |
| `completed` runs (work resumed) | 100 |

The `gave_up` volume is the number that moved: the 2026-11-29 storm peaked at
**301 give-ups in a single hour**; the current rate is single digits per hour,
and **zero** of them are quota-driven. The 6 that remain are exactly the
card-level failures that *should* notify.

The freeze is also gone. `t_5c5fd8c5` — one of the 35 cards Vision reported
frozen on 2026-12-01 01:49Z — now reads `status=ready`,
`consecutive_failures=0`, and its stale park stamp has been cleared: it is
dispatchable, not pinned.

### Parking a hot card manually

For an immediate stop while the code fix is pending, park the card with the
normal workflow — do not hand-edit the kanban database:

```bash
cd /home/serveradmin/.hermes/hermes-agent
./venv/bin/python3 -m hermes_cli.main kanban schedule <task_id> \
  "Parked: unbounded rate-limit requeue loop. Awaiting retry-budget fix."
```

`kanban schedule` moves the card to `scheduled`, which the dispatcher will not
pick up. It remains visible and can be resumed by an operator.

If the card is already `scheduled`, the command prints
`cannot schedule <task_id>` and changes nothing — that is the idempotent
outcome, not an error to chase. Check the card's status first with the
troubleshooting queries below.

## Configuration

| Knob | Default | Where |
|---|---|---|
| `kanban.rate_limit_retry_limit` | 5 consecutive rate-limited requeues | user config (`config.yaml`), read via `load_user_config_effective(fail_closed=True)` |
| `HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT` | 5 | env override; the config value wins over it |
| `kanban.rate_limit_retry_limit: 0` | — | **disables the park** — cards retry on every cooldown expiry (the historical unbounded behaviour, restored deliberately) |
| Per-card override | card's `max_retries` | `tasks.max_retries` column |
| `HERMES_KANBAN_QUOTA_PARK_SECONDS` | 3600 (1 hour) | Fallback park duration when the provider states no reset time |
| `HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS` | unchanged | Generic rate-limit respawn cooldown in `hermes_cli/kanban_db.py` |

The budget is an **attempt-count** bound on the retry storm; the park is the
**time** bound that follows it. A card may legitimately wait hours between
retries, but it cannot retry forever, and it cannot be parked forever.

## Troubleshooting

### A card is `blocked` with a rate-limit error and you did not expect it

Under the current code a quota wall never blocks a card. If you see a card
`blocked` with a rate-limit error, it was blocked by an **older build** of the
gateway (before the 2026-11-29 fix) or by an operator action. Check the streak
and the card's `max_retries`:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT id, status, consecutive_failures, max_retries, last_failure_error
     FROM tasks WHERE id = '<task_id>';"
```

`consecutive_failures` will be **0** for a quota-parked card — that is the
whole point of the separate budget, and it is the signal that distinguishes a
rate-limit park from a crash loop. If you see `consecutive_failures` climbing
in lockstep with the number of rate-limited runs, the ordinary breaker handled
that card, not this path.

### A card is re-dispatching far more often than expected

Confirm the outcome mix. `rate_limited` means the budget should eventually
park it; `crashed` means you are looking at a different failure mode (worker
crash or protocol violation), which has its own breaker.

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT outcome, count(*) FROM task_runs
    WHERE task_id = '<task_id>' GROUP BY outcome ORDER BY 2 DESC;"
```

### A card with many rate-limits never reaches the budget

Check whether non-rate-limited runs are interleaved. The streak is
consecutive-only by design:

```bash
sqlite3 "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT id, outcome FROM task_runs WHERE task_id = '<task_id>'
    ORDER BY id DESC LIMIT 20;"
```

If a `completed` or `crashed` run sits between the `rate_limited` runs, the
streak resets at that point. A card that genuinely recovers should not carry an
old quota-wall budget forever.

### A card is over budget but still being dispatched

The budget is evaluated board-wide over dispatchable cards on every reclaim
phase, so this should not happen. Check that the running gateway actually
loaded the fix — the dispatcher lives in the gateway process, so a code change
needs a gateway restart to take effect:

```bash
cd /home/serveradmin/.hermes/hermes-agent
git log -1 --format='%h %s'
systemctl --user show hermes-gateway.service -p ActiveState
```

Then confirm the card is actually a candidate and what its streak is:

```bash
cd /home/serveradmin/.hermes/hermes-agent && ./venv/bin/python3 -c "
import sqlite3, sys
sys.path.insert(0, '.')
from hermes_cli import kanban_db_dispatch as kd
c = sqlite3.connect('file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro', uri=True)
c.row_factory = sqlite3.Row
tid = '<task_id>'
print('streak   :', kd._rate_limit_streak(c, tid), '/', kd._resolve_rate_limit_retry_limit())
print('candidate:', tid in kd._rate_limit_candidates(c))
"
```

Note the `c.row_factory = sqlite3.Row` line — the streak helper reads
`row["outcome"]`, so a plain tuple row raises `TypeError`.

If the card is `ready`, has a streak at or over the limit, and is a candidate,
but is still being dispatched — the running gateway is running stale code.
Restart it (the dispatcher is in-process, so a restart is required).

### A card is stuck parked and never resumes

The park deadline should have expired. Check it:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, id AS run_id,
          json_extract(metadata,'\$.quota_parked_until') AS parked_until
     FROM task_runs WHERE task_id = '<task_id>' ORDER BY id DESC LIMIT 3;"
```

If `parked_until` is in the past and the card is still not dispatched, the
gateway is running stale code. If `parked_until` keeps moving forward, check
WHICH it is before assuming the provider is extending its reset time:

```bash
# How many quota_parked events, and are they all against the same run?
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, COUNT(*) AS parks,
          COUNT(DISTINCT run_id) AS distinct_runs,
          MAX(created_at) AS last_park
     FROM task_events WHERE task_id = '<task_id>' AND kind = 'quota_parked'
    GROUP BY task_id;"
```

- **`parks` high, `distinct_runs` = 1** → the **re-park loop**: every tick
  re-parked the same stale run and pushed the deadline forward a whole park.
  The card can never dispatch. The fix is the "a parked card is never
  re-parked" guard in `_account_rate_limits()` — it must skip a card that
  still carries a park stamp, **expired or not**. Until it is loaded, the card
  must be moved out of `ready` (e.g. to `triage`) to stop the re-park.
- **`distinct_runs` > 1** → the provider really is extending its reset time.
  That is the provider-aware behaviour working as designed, and it is bounded
  at 24 hours per park.

A third check separates a re-park loop from a genuine provider wall: a re-park
loop runs with **no worker attempt in between** and the rate-limit **streak
frozen** at the same value. A provider wall that keeps extending its reset
time produces a *new* `rate_limited` run each time.

```bash
# Is the streak changing, and is anything actually dispatching?
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, COUNT(*) AS attempts
     FROM task_runs WHERE task_id = '<task_id>' AND started_at >= strftime('%s','now') - 86400
    GROUP BY task_id;"
```

Also confirm the running gateway actually has the fix loaded — a park guard
that exists in the working tree but not in the booted commit will reproduce
this exactly:

```bash
cd /home/serveradmin/.hermes/hermes-agent
git show HEAD:hermes_cli/kanban_db_dispatch.py \
  | grep -c "park_until is not None and park_until > int"
# 0 = the booted commit does NOT have the LIVE guard; reload required.

git show HEAD:hermes_cli/kanban_db_dispatch.py \
  | grep -c "if _quota_park_deadline(conn, tid) is not None:"
# 0 = the booted commit does NOT have the EXPIRED guard either; reload required.
```

Note that the **working tree** and the **booted commit** are different things,
and so is the **running process**: the dispatcher lives in the long-lived
gateway process, which keeps the module it imported at startup. A fix that is
committed but not yet loaded by a restarted gateway reproduces this symptom
exactly. Verify the *running* module, not the file:

```bash
# Run the guard from the DEPLOYED module against the LIVE board:
#   check_respawn_guard(conn, '<task_id>') must not be "quota_parked".
```

**Do not clear `last_failure_error` by hand** to release a card. That hides
the defect and the next quota wall re-creates it. Fix the code, then release
the card with a one-off unblock.

### Hundreds of cards failed and you got one DM instead of hundreds

That is the batched failure notification working as designed. The message
lists every affected card. Check the per-card detail on the board itself, or
via the `task_events` table.

### `RuntimeError: write_txn: already inside a transaction`

A regression that means `_account_rate_limits` was called from inside the
sweep's transaction. It must run outside — see *Architecture* above.

## Dependencies

- `hermes_cli/kanban_db_dispatch.py` — the sweep, the streak counter, the park,
  the provider-aware cooldown, and the respawn-guard check.
- `hermes_cli/kanban_db.py` — `_record_task_failure`, `consecutive_failures`
  accounting, the respawn cooldown, and `KANBAN_RATE_LIMIT_EXIT_CODE`.
- `hermes_cli/kanban_db_connect.py` — `write_txn` (IMMEDIATE transactions).
- `hermes_cli/config_defaults.py` — the `kanban.*` config block.
- `gateway/kanban_watchers_notifier.py` — the batched failure notification.
- `locales/*.yaml` — the `gateway.kanban.ping.failure_batch_header` message.
- `tests/hermes_cli/test_kanban_quota_park.py` — the park and batching tests.
- `tests/hermes_cli/test_kanban_quota_park_release.py` — the regression tests
  for the expired-park release (the reclaim phase must not re-park an expired
  card; the guard releases it; a NEW rate-limited run parks it again; the
  park never escalates to a `give_up`).

## See Also

- `docs/wiki/services/deploy-branch-guard.md` — the other dispatcher guard that
  can stop a board from dispatching.
- `docs/wiki/services/managed-worker-cgroup-isolation.md` — keeps dispatcher
  workers out of the gateway's memory cgroup.
- `docs/wiki/services/kanban-notifier-burst-cap.md` — the notifier burst cap,
  the removal of failure kinds from the agent wake path, and the stale-import
  lesson: a committed fix is not a live fix until the long-lived gateway
  process is replaced.
- `docs/wiki/services/kanban-blocked-card-phantom-giveup.md` — the breaker's
  phantom give-up on an already-`blocked` card, and why the quota-park scope
  is deliberately NOT widened to `blocked`.
- `Homelab/10-Services/Kanban/kanban-rate-limit-retry-budget.md` — vault copy.
- `Homelab/10-Services/Kanban/kanban-notifier-burst-cap.md` — vault copy of
  the burst-cap page.

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-12-01 | **Stale tests updated to the park contract** (`t_aa941a8e` follow-up). `a09c38a3a6` replaced the module constant `_RATE_LIMIT_RETRY_LIMIT` with the configurable `DEFAULT_RATE_LIMIT_RETRY_LIMIT` / `_resolve_rate_limit_retry_limit()`, and changed the budget's terminal outcome from "flip the card to `blocked` + `gave_up`" to "park the card with a bounded cooldown". Four tests in `tests/hermes_cli/test_kanban_db.py` were left behind by that refactor — they referenced the deleted constant and asserted the old give-up semantics (`status == "blocked"`, the card in `_last_auto_blocked`, and `last_failure_error` naming the quota wall). They failed with `AttributeError: module 'hermes_cli.kanban_db_dispatch' has no attribute '_RATE_LIMIT_RETRY_LIMIT'` on every run since 2026-11-30. They now assert the park contract: the card stays `ready`, `consecutive_failures` stays 0, a `quota_parked` event is written, **no** `gave_up` and **no** `blocked` event is written, and the park payload carries a bounded future deadline. The board-wide test additionally checks the payload's `error`/`parked_until`/`park_seconds` rather than `tasks.last_failure_error` — the park deliberately does not touch `last_failure_error`, because the card did not fail. Baseline comparison against a clean `git archive HEAD` checkout: the baseline fails **11** tests in that pair of files, the updated tree fails **3** — the 3 that remain fail identically on the baseline (pre-existing, unrelated to the quota path). | `t_aa941a8e` |
| 2026-12-01 | **The guard EVENT is written once per (reason, bound), not once per tick** (`t_3d00480e`). `_dispatch_lane_task()` wrote a `respawn_guarded` row for every guarded card on every dispatcher tick, unconditionally. A legitimately parked card — one behind a provider quota wall, where the provider's stated reset time can be an hour out — therefore accumulated one row per tick for the whole park: 1,045 rows on each of three `aquabutler` cards, with the underlying state never changing. That is the residual event storm (it grew the `homelab` board DB to 131MB with 223k guard events, and it buried the rows that actually mattered). The row is now written once per **(reason, bound)**: the reason (`quota_parked`, `quota_cooldown`, `blocker_auth`, `rate_limit_cooldown`, `recent_success`, `active_pr`) plus the deadline that limits it — the provider's stated reset time for `quota_parked`, the latest ended run plus the quota-block window for `quota_cooldown`. It is re-emitted when the reason changes, when the bound changes (the provider pushed its reset time out), or when something else happened on the card since, so `hermes kanban tail` stays current and still shows WHY the card looks stuck. Mirrors the pattern already used for `skipped_nonspawnable` in the same function. New helper `_guard_bound_deadline()`; regression test `tests/hermes_cli/test_kanban_respawn_guard_event_dedupe.py` (5 cases: ten ticks write one row; a changed deadline re-emits; an intervening event re-emits; the row still names the reason; unbounded reasons carry no deadline) — verified RED on the pre-fix commit (5 failed) and GREEN after (5 passed). | `t_3d00480e` |
| 2026-12-01 | **An ELAPSED quota park is RELEASED, not re-parked** (`t_3d00480e`). `_account_rate_limits()` now skips a card that still carries a park stamp — **expired or not** — instead of skipping only a *live* deadline. The stamp is the guard's to consume: `check_respawn_guard()` clears it when the deadline elapses and the card resumes on its own; only a NEW `rate_limited` run (which carries no stamp) may park it again, which is what keeps the park bounded. This closes the **EXPIRED** half of the re-park loop (the LIVE half was `74ee2c8f6c`). Root cause was a phase-ordering defect: `_dispatch_once_locked()` runs the reclaim phase (`_run_reclaim_phase()` → `_account_rate_limits()`) **before** the spawn phase (where `check_respawn_guard()` runs), so at the tick where the deadline elapsed the reclaim phase re-parked the card with a fresh `now + park_seconds` deadline and the spawn phase saw that brand-new live deadline and returned `"quota_parked"` — no attempt, streak frozen, re-parked again next tick. **Symptom:** 35 `homelab` cards in `ready` with a live `quota_parked` guard and zero run attempts, while the provider was healthy (zero new `rate_limited` runs). Regression test `tests/hermes_cli/test_kanban_quota_park_release.py` (4 cases: the reclaim phase must not re-park an expired card; the guard releases the expired card and clears the stamp; a NEW rate-limited run parks it again; the park never escalates to a `give_up`) — verified RED on the pre-fix commit and GREEN after. | `t_3d00480e` |
| 2026-11-30 | **Page published** to the Obsidian vault at `Homelab/10-Services/Kanban/kanban-rate-limit-retry-budget.md` and verified byte-for-byte against the repo source, on both the vault API and the canonical NFS mount. The vault copy had been stale — it predated the re-park-loop section added by `74ee2c8f6c` — and was re-published from this file. The live-park guard confirmed present at HEAD (`git show HEAD:hermes_cli/kanban_db_dispatch.py \| grep -c "park_until is not None and park_until > int"` → 1) and confirmed **absent** in `a09c38a3a6` (→ 0), i.e. it was added by `74ee2c8f6c`. | `74ee2c8f6c` |
| 2026-11-29 | **Quota walls PARK instead of giving up** (`t_aa941a8e`). The retry budget no longer trips the circuit breaker; it writes a `quota_parked` event and holds the card with a bounded, provider-aware cooldown derived from the provider's stated reset time ("Limit resets at 00:00"). `_RATE_LIMIT_RETRY_LIMIT` became configurable (`kanban.rate_limit_retry_limit`). Failure notifications are batched per destination — one message per board per interval, not one per card. | `t_aa941a8e` |
| 2026-11-17 | Budget is now evaluated **board-wide** over dispatchable cards (`ready`, `running`) on every reclaim phase, via `_rate_limit_candidates()`. The first version charged only inside `detect_crashed_workers`, so an already-over-budget card sitting in `ready` was never re-evaluated — the budget bounded only the *next* loop. | `e1f6421ca8` |
| 2026-11-16 | Bounded rate-limit retry budget added: `_rate_limit_streak()`, `_account_rate_limits()`, `_RATE_LIMIT_RETRY_LIMIT=5`. Fixes the unbounded quota-wall requeue loop on `t_911cf02a` (95 attempts, breaker never tripped). | `ba9fd7de95` |
