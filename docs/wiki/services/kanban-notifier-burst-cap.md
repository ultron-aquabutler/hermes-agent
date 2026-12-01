# Kanban Notifier Burst Cap — and Why a Committed Fix Is Not a Live Fix

Two behaviours shipped together in commit `a09c38a3a6` on `canonical-deploy-live`
in the `hermes-agent` repo. They are documented here because the second one is
not visible in the board state and has caused a fix to look ineffective while
sitting correctly committed on disk.

1. **A provider quota wall parks a card; it does not give it up.** The card is
   held with a bounded, provider-aware cooldown and the park is silent.
2. **The notifier no longer puts a model call in the failure path, and the
   per-chat burst is capped.** One outage can no longer become hundreds of DMs.

The behavioural half of (1) — the park itself, the streak counter, the
provider-aware cooldown, `kanban.rate_limit_retry_limit` — is already documented
in [[kanban-rate-limit-retry-budget]]. This page covers what that page does not:
the **burst-control subsystem** in detail, and the **operational lesson** that
made the fix look broken for forty minutes after it was committed.

Written 2026-11-30 by @librarian for kanban `t_26b03223`, documenting the fix
owned by `t_aa941a8e`.

## Overview

The MiniMax provider quota wall (HTTP 429, `Token Plan usage limit reached`)
produced a *terminal, user-visible* `gave_up` per card, plus a DM per card
into Bryan's chat.

Measured on the `homelab` board, `gave_up` events by hour (UTC) on 2026-11-29 —
the **complete** hour table, every hour that saw any give-up:

| Hour (UTC) | `gave_up` events | Distinct cards |
|---|---|---|
| 04 | 1 | 1 |
| 05 | 5 | 2 |
| 14 | 90 | 31 |
| 16 | 0 | 0 |
| 17 | 22 | 19 |
| 18 | 151 | 39 |
| 19 | 300 | 25 |
| 20 | 301 | 26 |
| 21 | 140 | 62 |
| 22 | 45 | 9 |
| 23 | 46 | 5 |

The **16:00:00Z–20:10:00Z** window totals **523 `gave_up` events across 57
cards**; the whole of 2026-11-29 UTC totals **1,101 events across 83 cards**.
Note the two distinct windows — the 523/57 figure is bounded at 20:10:00Z, so
it excludes the 140 events of the 21:00Z hour; counting the five *full* hours
16–20 instead gives **774 events across 58 cards**. Quote the bounded window
when the claim says "16:00Z–20:10Z".

The card body's "375 cards gave up in two hours" is the **event** count, not a
card count — quoting it as a card count overstates the blast radius by an order
of magnitude. The notification burst is the multiplier: each `gave_up` on a card
carrying a `kanban_notify_subs` row delivers a notice to that subscription, and
the `homelab` board carried **251 subscription rows when the storm began**
(rows created before 16:00Z on 2026-11-29); the board holds **265 today**, of
which **259 point at Bryan's DM (`8943042074`)** and **6 at the WallaceArizona
Services group (`-1004452024623`)**.

Two defects, one shared cause — the dispatcher treated a *provider* event as a
*card* event:

- A quota wall is neither the card's fault nor terminal. The provider resets.
  Counting five consecutive rate-limited requeues toward give-up ended the card
  for something it could not have caused and could not have avoided.
- Every one of those give-ups fired a notice to every subscription on the
  board, and each notice woke an agent — a model call that failed for exactly
  the reason the card died.

The fix keeps the retry budget but changes its *purpose*. The limit now exists
so the path is not **unbounded** (a card parked behind a wall was otherwise
re-dispatched on every cooldown expiry, reloading the full card plus repo
context into the assignee's profile each time — `t_911cf02a` burned ~5.8M
input tokens over three days that way). It no longer **ends** the card.

## Architecture

```
provider quota wall (HTTP 429)
        │
        ▼
worker exits with KANBAN_RATE_LIMIT_EXIT_CODE
        │
        ▼
kanban_db_dispatch: _rate_limit_streak()  ── streak >= limit?
        │                                          │
        │                              ┌───────────┴───────────┐
        │                              ▼                       ▼
        │                      _park_rate_limited()      _record_task_failure()
        │                              │                  (pre-fix: gave_up)
        │                              ▼
        │                   quota_parked event (SILENT)
        │                   + quota_parked_until stamped on
        │                     the card's latest rate_limited run
        │                              │
        ▼                              ▼
card stays dispatchable (ready)    respawn guard honours the
                                   park deadline ── card cannot
                                   bounce straight back into the wall
```

The notifier path is separate and runs only for genuine failures:

```
task_events (gave_up | crashed | timed_out)
        │
        ▼
kanban_watchers_notifier: FAILURE_KINDS
        │
        ├── quota_parked is NOT in FAILURE_KINDS ──▶ no notice at all
        │
        ▼
BurstController.build()   (gateway/kanban_notify_burst_ctrl.py)
        │
        ├── group by provider-incident classification
        ├── one provider-wide incident  ──▶ ONE notice
        ├── otherwise                   ──▶ one aggregate notice per chat
        ▼
apply_cap()  ── max 1 notice per chat per interval
        │
        ├── MAX_LISTED_MEMBERS = 20 card lines; remainder counted as "and N more"
        ▼
dedupe() ── by notice_fingerprint(text)
        │
        ▼
one outbound message per chat per interval
```

`gateway/kanban_notify_burst.py` is a **pure shaping layer** — it performs no
I/O. It classifies, groups and fingerprints; `gateway/kanban_watchers.py` does
the delivery. That separation is what makes the shaping testable without a
transport.

### The two dispatcher generations

The pre-fix and post-fix dispatcher differ in exactly one branch:

```python
# pre-fix (a09c38a3a6^) — trips the circuit breaker, flips the card to blocked
tripped = _record_task_failure(conn, tid, error=error_text, outcome="crashed", ...)

# post-fix (a09c38a3a6) — parks with a bounded, provider-aware cooldown
if _park_rate_limited(conn, tid, error_text, streak=streak, limit=rl_limit):
    parked.append(tid)
```

Both generations can be alive at once on the same board, because one is a
long-lived process's in-memory module and the other is what is on disk. That is
the diagnostic signature described under *Troubleshooting*.

## Operation

### Health-check: is the fix actually live?

The decisive check is not "is the commit on disk" but "when did the running
process start":

```bash
systemctl --user show hermes-gateway.service \
  -p MainPID -p ExecMainStartTimestamp -p NRestarts --no-pager
```

Compare the process start time against the commit time:

```bash
cd /home/serveradmin/.hermes/hermes-agent && \
  git log -1 --format='%H %cI %ct' a09c38a3a6
```

If `ExecMainStartTimestamp` is **before** the commit time, the running gateway
holds the **pre-fix** module and the fix is not live. This is the check that
must be run before concluding a dispatcher or watcher fix "is" or "is not"
live.

### Health-check: is the board parking or giving up?

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT kind, count(*) n, count(DISTINCT task_id) cards,
          max(datetime(created_at,'unixepoch')) last
     FROM task_events
    WHERE kind IN ('gave_up','quota_parked')
      AND created_at > strftime('%s','now') - 3600
    GROUP BY kind;"
```

Healthy under a wall: `quota_parked` present, `gave_up` absent.

### The restart that activated it

The gateway was restarted on 2026-11-30 at **06:16:53Z**, replacing pid
**1534648** (started 2026-11-28 18:09:49Z) with pid **3434767**. From the
systemd journal:

```
Nov 30 06:12:50 hermes.loc.wallacearizona.us systemd[1203]: Stopping hermes-gateway.service - Hermes Agent Gateway - Messaging Platform Integration...
Nov 30 06:16:53 hermes.loc.wallacearizona.us systemd[1203]: Stopped hermes-gateway.service - Hermes Agent Gateway - Messaging Platform Integration...
Nov 30 06:16:53 hermes.loc.wallacearizona.us systemd[1203]: Starting hermes-gateway.service - Hermes Agent Gateway - Messaging Platform Integration...
Nov 30 06:16:59 hermes.loc.wallacearizona.us hermes[3434767]:   Command helper: applied 11 secrets
Nov 30 06:18:39 hermes.loc.wallacearizona.us systemd[1203]: Started hermes-gateway.service - Hermes Agent Gateway - Messaging Platform Integration...
```

Note the shape of that restart: **stopping at 06:12:50Z, stopped at 06:16:53Z,
started at 06:16:53Z, fully started 06:18:39Z.** The service spent over three
minutes between "Stopping" and "Stopped" — draining in-flight work. The
`ExecMainStartTimestamp` of the *new* process is the meaningful boundary, not
the moment the operator asked for a restart.

### What the restart changed, measured

The wall came back on the morning of 2026-11-30 and produced a second, smaller
give-up storm in the 05:00Z hour: **159 `gave_up` events across 55 distinct
cards** — verified against the board, matching the card body's figure exactly.
That storm is what the restart ended.

Counting `task_events` on the `homelab` board, before and after the
06:16:53Z boundary:

| Window | `gave_up` | `quota_parked` |
|---|---|---|
| last `gave_up` before the restart | 06:10:43Z (`t_ee502c27`) | — |
| after 06:16:53Z | **0** | 49 distinct cards, 24 parks each at peak |

The last `gave_up` on the whole board is **06:10:43Z** — six minutes *before*
the restart, and **after** the 05:36:34Z commit. That ordering is the whole
story: the code was correct on disk for forty minutes while the old process
kept running the old module.

Between the commit (05:36:34Z) and the restart (06:16:53Z) the board
recorded **119 `gave_up` events across 56 cards** and **56 `quota_parked`
events** — the two behaviours running side by side.

> **Note on the live count.** The `quota_parked` total is a moving number:
> the board is still dispatching and still parking cards, so the cumulative
> figure after the restart grows continuously. The stable, reproducible facts
> are the **boundary** (restart at 06:16:53Z), the **zero** `gave_up` after it,
> and the **49 distinct cards** being parked. Quote the boundary and the zero,
> not a snapshot total.

The `quota_parked` payload carries fields that **do not exist in the pre-fix
code**, which is how a park is confirmed as post-fix rather than pre-fix:

```json
{"streak": 3, "retry_limit": 3, "park_seconds": 3600,
 "parked_until": 1796023452,
 "error": "pid 2936398 exited rate-limited (quota wall) — requeued without counting a failure [owner admission settled failed]",
 "provider_reset": false}
```

`park_seconds` / `parked_until` / `provider_reset` are the post-fix
signature. `park_seconds: 3600` is the bounded default fallback — the error
text named no reset time, so `provider_reset` is `false`.

### Park cadence

Park duration is **provider-aware** when the error text names a reset time, and
otherwise falls back to a bounded default:

```python
_QUOTA_RESET_SLACK_SECONDS = 60      # grace added to the provider's reset
_QUOTA_MIN_PARK_SECONDS  = 60        # never park for less than a minute
_QUOTA_MAX_PARK_SECONDS  = 24 * 3600  # never park for more than a day
DEFAULT_QUOTA_PARK_SECONDS = 3600    # 1 hour fallback
```

The fallback is deliberately generous. The wall is a **provider** event, not a
card event: cards parked an hour behind a wall that lifts in ten minutes cost
nothing (they are parked, not failed), while cards parked for five minutes
against a wall that says "resets at midnight" burn a worker slot and a full
card-context reload every five minutes for hours.

### Burst control

`gateway/kanban_notify_burst_ctrl.py` exposes the tunables:

```python
DEFAULT_MAX_NOTICES_PER_CHAT = 1    # one aggregate notice per chat per interval
DEFAULT_MAX_LISTED_MEMBERS  = 20    # card lines listed before "and N more"
```

The guarantees the controller provides:

- **Per-chat cap.** At most `max_notices_per_chat` notices survive per chat per
  interval. Everything beyond it is folded into a single aggregate notice.
- **Provider-incident collapse.** Events whose error text matches a known
  provider-incident pattern are collapsed into **one** notice for the whole
  provider, not one per card. `PROVIDER_INCIDENT_PATTERNS` in
  `gateway/kanban_notify_burst.py` classifies these; `provider_incident_reason()`
  returns the matched reason.
- **Member truncation.** At most `MAX_LISTED_MEMBERS` cards are named in the
  notice body; the remainder is represented as a count ("and N more"), via
  `Notice.suppressed`.
- **Fingerprint dedupe.** `notice_fingerprint(text)` hashes the rendered
  notice text, so an identical notice already delivered is not delivered
  again. `mark_delivered()` and `trim_fingerprints()` manage the fingerprint
  set.
- **Every claimed event is accounted for.** Each claimed failure event appears
  in exactly one notice — the controller reshapes delivery, it does not drop
  events.

Two subtleties that bite people auditing this subsystem:

- **The cap keys on event *classes*, not event names.** Grepping
  `kanban_watchers_notifier.py` for the literal string `quota_parked` and
  finding zero is a **false negative**: the cap is keyed on
  `FAILURE_KINDS = {gave_up, crashed, timed_out}`. A park never reaches the
  cap because it is not a failure class, not because the cap filters it by
  name.
- **`rebuild()` re-renders a notice when its member set changes, which
  produces a *new* fingerprint — so a rebuilt notice bypasses its own dedup.**
  That is by design (the text genuinely changed), but it is why "I already
  reported this" reasoning does not hold across a rebuild.

### Which events notify at all

`gateway/kanban_watchers_notifier.py` defines:

```python
TERMINAL_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out",
                  "status", "archived", "unblocked", "block_loop_detected",
                  "review_requested", "changes_requested")

FAILURE_KINDS = frozenset({"gave_up", "crashed", "timed_out"})

_WAKE_KINDS = ("completed", "blocked", "review_requested",
               "changes_requested", "block_loop_detected")
```

Three things follow, and all three are load-bearing:

1. **`quota_parked` is in neither tuple.** A park is silent. It fires no
   notice, and it is not a user-visible terminal event.
2. **`gave_up`, `crashed` and `timed_out` were removed from `_WAKE_KINDS`.**
   A failure notice is a **push message formatted locally** — it no longer
   wakes an agent. Previously a worker death woke a model turn, and that turn
   failed for exactly the reason the card died, turning one provider outage
   into a second provider outage.
3. **Live failures are the single exception.** A failure on a card that is
   *still live* (the dispatcher re-queued it, so the assignee has work to pick
   back up) is handled by a dedicated wake path — `live_failure_ids` in
   `build_wake_text()` — rather than by widening `_WAKE_KINDS`. Widening the
   tuple would put every failure back on the model-call path.

### The worker exit trailer (the sibling fix in the same commit)

`hermes_cli/quiet_single_query.py` and `hermes_cli/kanban_worker_client.py`
changed so the worker exit trailer carries **the run id it belongs to**. The
trailer lives in the card's per-task log, which is append-mode and shared by
every run of that card. Unscoped, a run that died silently left no trailer of
its own, so the sweep read the *previous* run's trailer and booked it as this
run's outcome — a previous run's `rc=0` became a confident **false success**.
Run-scoping is documented separately in [[kanban-worker-exit-trailer-run-scope]].

## Configuration

| Setting | Where | Default | Effect |
|---|---|---|---|
| `kanban.rate_limit_retry_limit` | `~/.hermes/config.yaml` under `kanban:` | `5` | Consecutive rate-limited requeues tolerated before the card is **parked** (not given up). Config wins over env. |
| `HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT` | environment | `5` | Used when the config key is absent. Env wins over the default. |
| `HERMES_KANBAN_QUOTA_PARK_SECONDS` | environment | `3600` | Fallback park duration when the provider names no reset time. |

Resolution order, from `_resolve_rate_limit_retry_limit()`:

1. `kanban.rate_limit_retry_limit` in the effective user config.
2. `HERMES_KANBAN_RATE_LIMIT_RETRY_LIMIT`.
3. `DEFAULT_RATE_LIMIT_RETRY_LIMIT = 5`.

A config read failure **falls back to the default** rather than parking or
un-parking on a guess.

Two important edges:

- A per-task `max_retries` **overrides** the default. This is why observed
  parks carry `retry_limit` values of 1–5 even though the fleet default is 5.
- A retry limit of **0 disables parking** and restores the historical
  unbounded retry behaviour. Use it only deliberately.

The retry limit is **not** a give-up limit any more. The card is never ended by
a quota wall; the limit only decides how long the card waits and how fast the
streak grows.

## Troubleshooting

### Both `quota_parked` AND `gave_up` fire on the same card within seconds

**This is the diagnostic signature of a stale gateway.** Two dispatcher
generations are alive at once — the long-lived process running the pre-fix
module, and the new code on disk.

Observed on 2026-11-30, and reproducible by set comparison:

| Wave | Time (UTC) | Cards |
|---|---|---|
| `quota_parked` (new code) | 05:42:42Z (37 cards) + 05:42:43Z (13 cards) | **50** |
| `gave_up` (old code) | 05:43:39Z | **50** |

The two waves are **the same 50 cards** — the card sets are *identical*, with
an empty difference in both directions. Gap: **57 seconds**. Vision named four
of them on `t_aa941a8e`: `t_924147f9`, `t_6ac88b35`, `t_68a029b4`,
`t_b8611fcf`; all four are in both waves, and each of their event sequences
reads `quota_parked@05:40:55Z, gave_up@05:41:37Z, quota_parked@05:42:42Z,
gave_up@05:43:39Z, gave_up@05:45:59Z, gave_up@06:07:36Z`.

One card being parked by the new code and given up by the old code **within
the same minute** is the tell. Reproduce it by comparing the two waves as
sets:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT a.task_id,
          datetime(a.created_at,'unixepoch') AS parked,
          datetime(b.created_at,'unixepoch') AS gave_up,
          b.created_at - a.created_at AS gap_seconds
     FROM task_events a
     JOIN task_events b ON a.task_id = b.task_id
    WHERE a.kind = 'quota_parked' AND b.kind = 'gave_up'
      AND b.created_at > a.created_at AND (b.created_at - a.created_at) <= 120
    ORDER BY a.created_at DESC;"
```

Fix: restart the gateway. There is no other fix — the running process will
never pick up the new module on its own.

### The fix is committed but the board still gives cards up

Check the process start time against the commit time (see *Operation*). If the
gateway started before the commit, the fix is on disk and **not live**. A
fresh worker process picks up new code immediately; the long-lived gateway
does not. This is the same failure shape as the LSP-cgroup and
Telegram-bot-identity fixes — a shared root cause that has now recurred three
times.

### A card is parked and never resumes

Check the park deadline on the card's most recent `rate_limited` run:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, id AS run_id,
          json_extract(metadata,'\$.quota_parked_until') AS parked_until
     FROM task_runs WHERE task_id = '<task_id>' ORDER BY id DESC LIMIT 3;"
```

If `parked_until` is in the past and the card is still not dispatched, the
gateway is running stale code. If `parked_until` keeps moving forward, the
provider is extending its reset time — that is the provider-aware behaviour
working as designed, bounded at 24 hours per park.

**A deadline that is in the past and keeps being replaced by a future one is
the freeze** (the elapsed re-park loop, described under *Cards spin on the
quota-park path* below). The signature: `parked_until` is always exactly
`now + 3600`, it advances by exactly one park interval on every event, and
the card's rate-limit **streak stays frozen** at the same value for hours —
because the card never gets an attempt, so the streak never breaks and the
next reclaim re-parks it. Check the streak and the attempt count together:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT t.id,
          (SELECT COUNT(*) FROM task_runs r
            WHERE r.task_id = t.id AND r.outcome = 'rate_limited') AS rl_runs,
          (SELECT MAX(started_at) FROM task_runs r WHERE r.task_id = t.id) AS last_attempt
     FROM tasks t WHERE t.id = '<task_id>';"
```

If `rl_runs` climbs while `last_attempt` does not move, the card is being
re-parked and never re-dispatched — the freeze. Fix: restart the gateway so
the post-fix guards load (the stale-import trap), and clear the stale stamp
with `_clear_quota_park_deadline()` so the card gets one honest attempt.

### Cards spin on the quota-park path and never reach the provider

**Symptom (2026-11-30, `t_3d00480e`):** 49 cards spun on the quota-park path,
each re-parked **every tick** against the *same* stale `rate_limited` run —
**109 `quota_parked` events per card** at the time of the report (peak **110**
observed on the board on 2026-11-30), and no worker attempt since the original
wall. The wall had lifted hours earlier, yet the cards still could not
dispatch. The count is a symptom of the loop, not a stable figure — once the
guards are live the per-card park count stops climbing (it was falling, 110 →
66, by 07:58Z on the same day).

The cause was a re-park loop: `_park_rate_limited()` stamped a **fresh**
deadline on every tick, so the deadline always sat in the future and the card
never got a chance to try the provider again. Two guards now prevent it, and
both are load-bearing:

- In the park loop, a card that **still carries a park stamp** is skipped —
  it is neither re-parked nor allowed to push the deadline forward. The stamp
  is the guard's to consume, so the reclaim phase must not extend the hold
  whether the deadline is still live **or has already elapsed**:

  ```python
  if _quota_park_deadline(conn, tid) is not None:
      continue
  ```

- In `check_respawn_guard()`, the park deadline is **consumed** when it
  elapses, so the card resumes on its own and — if the wall is still up — is
  parked again with a **fresh** deadline computed from the *new* error text:

  ```python
  park_until = _quota_park_deadline(conn, task_id)
  if park_until is not None:
      if now < park_until:
          return "quota_parked"
      _clear_quota_park_deadline(conn, task_id)
  ```

**The elapsed case is a separate freeze, and it is load-bearing too.**
`_dispatch_once_locked` runs the reclaim phase (`_run_reclaim_phase` →
`_account_rate_limits`) **before** the spawn phase (where
`check_respawn_guard` runs). When the reclaim phase skipped only a *live*
deadline, the tick at which the deadline **elapsed** re-parked the card with
a fresh `now + park_seconds` deadline. The spawn phase then saw that
brand-new live deadline and returned `"quota_parked"` — so the card never got
an attempt, the streak never broke, and the next tick re-parked it again.
Frozen forever, against a provider wall that had in fact lifted hours
earlier (2026-11-30 13:04Z / 2026-12-01 01:49Z):

```
t_b6e92eb7  streak=5  park 17:25:32 -> 18:25:32
            streak=5  park 18:25:50 -> 19:25:50
            streak=5  park 19:25:51 -> 20:25:51   ... unchanged, no attempt
```

The card is released only when the **guard** consumes the elapsed stamp — the
reclaim phase must leave that stamp alone. A **new** rate-limited run (one
that carries no stamp) is what parks the card again, which is what keeps the
park bounded: the card comes back, tries, and is re-parked only if the wall
is genuinely still up.

**Detect it** by counting park events per card over a window — a healthy card
parks a handful of times, not a hundred:

```bash
sqlite3 -header -column \
  "file:/home/serveradmin/.hermes/kanban/boards/homelab/kanban.db?mode=ro" \
  "SELECT task_id, count(*) AS parks
     FROM task_events
    WHERE kind = 'quota_parked'
      AND created_at > strftime('%s','now') - 21600
    GROUP BY task_id HAVING parks > 10 ORDER BY parks DESC;"
```

A high count with **no** intervening `rate_limited` run on the card is the
signature: the card is being re-parked, never re-dispatched. Fix: restart the
gateway so the post-fix guards load — the same stale-import trap described
above.

### Hundreds of cards failed and you got one DM instead of hundreds

That is the burst cap working as designed. The message lists the affected
cards up to `MAX_LISTED_MEMBERS` and reports the remainder as a count. Check
per-card detail on the board itself, or in `task_events`.

### No notice at all for a failure

Check whether the failing card is still **live**. Live failures are the one
case that wakes an agent; a failure on an already-terminal card is a push
message only. Check `live_failure_ids` handling in `build_wake_text()`.

### A card is giving up repeatedly and the streak never clears

`_rate_limit_streak()` reads **closed run history** (`task_runs.outcome`), not
`tasks.consecutive_failures`. Unblocking a card resets `consecutive_failures`
but does **not** touch the streak. Only a new run that closes with a
non-`rate_limited` outcome breaks the streak — which requires the provider to
actually serve the request. No amount of unblocking clears a card on its own.

## Dependencies

- `hermes_cli/kanban_db_dispatch.py` — `_rate_limit_streak()`,
  `_park_rate_limited()`, `_park_seconds_for_quota()`,
  `_parse_quota_reset_seconds()`, `_quota_park_deadline()`,
  `_resolve_rate_limit_retry_limit()`, the respawn-guard check.
- `hermes_cli/kanban_db.py` — `_record_task_failure()`, `consecutive_failures`
  accounting, the respawn cooldown, `KANBAN_RATE_LIMIT_EXIT_CODE`.
- `hermes_cli/config_effective.py` — `load_user_config_effective()`, used to
  read `kanban.rate_limit_retry_limit`.
- `gateway/kanban_notify_burst.py` — `Notice`, `provider_incident_reason()`,
  `is_provider_incident()`, `destination_key()`, `chat_key()`,
  `notice_fingerprint()`, `PROVIDER_INCIDENT_PATTERNS`. Pure shaping, no I/O.
- `gateway/kanban_notify_burst_ctrl.py` — `BurstController`: `build()`,
  `apply_cap()`, `dedupe()`, `mark_delivered()`, `trim_fingerprints()`,
  `DEFAULT_MAX_NOTICES_PER_CHAT`, `DEFAULT_MAX_LISTED_MEMBERS`.
- `gateway/kanban_watchers_notifier.py` — `TERMINAL_KINDS`, `FAILURE_KINDS`,
  `_WAKE_KINDS`, `live_failure_ids`, `build_wake_text()`.
- `gateway/kanban_watchers.py` — wires `BurstController` into the delivery
  path.
- `hermes_cli/quiet_single_query.py` — the run-scoped worker exit trailer.
- `hermes_cli/kanban_worker_client.py` — the managed-worker trailer writer.
- `tests/hermes_cli/test_kanban_quota_park.py` — park, cooldown and
  burst-shaping tests (new in `a09c38a3a6`).
- `tests/hermes_cli/test_kanban_quota_park_release.py` — the elapsed-park
  release contract: the reclaim phase must not re-park a card whose stamp has
  expired, the guard releases it, and a **new** rate-limited run parks it
  again (new in the elapsed-re-park fix).
- `tests/hermes_cli/test_kanban_worker_exit_trailer_run_scope.py` — run-scope
  tests (new in `a09c38a3a6`).
- `tests/hermes_cli/test_kanban_worker_exit_trailer.py` — updated for the
  run-scoped trailer.
- `hermes-gateway.service` (systemd, user unit) — the long-lived process that
  holds the imports.

### Test status at the commit

Vision verified the commit in a clean detached worktree:

```
test_kanban_quota_park.py
+ test_kanban_worker_exit_trailer_run_scope.py
+ test_kanban_worker_exit_trailer.py  ──▶ 37 passed
```

**22 tests fail at HEAD and they are not from this commit** —
`tests/gateway/test_cron_echo_suppression.py`, `test_busy_burst_merge_shared.py`
and `test_idle_reset_drops_held_burst.py` were reproduced identically in a
detached HEAD worktree, so they are pre-existing. They remain unremediated and
deserve their own card; they are **not** evidence against the quota-park fix.
Ultron's independent baseline comparison on the wider tree: working tree with
the fix `81 failed, 692 passed, 5 skipped`; committed HEAD without it
`131 failed, 640 passed, 5 skipped` — the committed tree fails **more**.

## See Also

- [[kanban-rate-limit-retry-budget]] — the retry budget, the streak counter,
  the provider-aware cooldown and the respawn guard. The park behaviour itself
  is documented there; this page covers the burst cap and the deployment
  lesson.
- [[kanban-worker-exit-trailer-run-scope]] — the run-scoped exit trailer
  shipped in the same commit.
- `docs/wiki/services/deploy-branch-guard.md` — the other dispatcher guard
  that can stop a board from dispatching.
- `docs/wiki/services/managed-worker-cgroup-isolation.md` — keeps dispatcher
  workers out of the gateway's memory cgroup.
- `docs/wiki/services/gateway-systemd-run-lifecycle-guard.md` — the gateway
  restart procedure.
- `t_aa941a8e` — the behaviour-owning card (park instead of give up).
- `t_ba05fd45` — the notifier burst-control card.
- `t_8cc7b68a` — gateway reload to activate the fix.
- `t_f544f38d` — the authorized restart that activated it.
- `t_3d00480e` — the respawn guard parking cards forever on stale quota text.
- `t_911cf02a` — the unbounded requeue loop that motivated the retry budget.
- `t_afca7c3e` — the sibling page for `7e3dbce2bc` (foreground reaper and
  partial-clone scan guard).

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-12-01 | **Notifier behaviour verified end-to-end against the live modules** (`t_aa941a8e` follow-up). The burst-control layer had no dedicated test file, and a broad `tests/gateway/ -k "burst or notify"` run could not collect because three unrelated Feishu test modules fail at import with `ValueError: lark_oapi.__spec__ is not set` (the optional `lark_oapi` dependency is absent; the failure is in Feishu test collection, not in the burst path). The four behaviours this card requires were therefore exercised directly against `gateway/kanban_notify_burst_ctrl.py` and `gateway/kanban_notify_burst.py`, driving the real `BurstController.build()` / `apply_cap()` / `dedupe()` with 300 synthetic per-card deliveries: **(a)** 300 genuine `gave_up` failures collapse to **1** notice of kind `aggregate` naming the count ("⚠️ 300 Kanban cards failed at once (batched)") and listing 20 members with the rest truncated; **(b)** 300 quota-walled failures collapse to **1** notice of kind `incident` ("🚨 Provider incident (rate-limited) — 300 Kanban cards affected") — `provider_incident_reason()` classifies the quota text as `rate-limited` and the genuine crash text as `""` (not an incident); **(c)** 300 `quota_parked` events produce **0** notices — `quota_parked` is not in `FAILURE_KINDS` (`gave_up`, `crashed`, `timed_out`), so a park is silent per card by construction; **(d)** a **single** genuine failure still gets its detailed per-card message (kind `single`), and the same notice re-built on the next tick is suppressed by the fingerprint dedupe. The per-chat cap (`DEFAULT_MAX_NOTICES_PER_CHAT = 1`) holds independently of the aggregation. This closes the "the burst layer is unverified" gap left by the Feishu collection failure. | (this commit) |
| 2026-12-01 | **The elapsed-park freeze fixed** — `_account_rate_limits()` now skips any card that still carries a park stamp, whether the deadline is live **or** already elapsed. Previously only a *live* deadline was skipped, so at the tick where the deadline elapsed the reclaim phase (which runs **before** the spawn phase) re-parked the card with a fresh `now + 3600` deadline; the spawn phase's `check_respawn_guard` then held it again, the card never got an attempt, the streak never broke, and the next tick re-parked it. Measured on the live board: 35 cards frozen with **zero** attempts (`t_205bb43b`, `t_5faeee7f`, `t_003f7bca`, `t_b6e92eb7`, …), the park deadline advancing by exactly +3600 s per event and the streak frozen for hours — against a provider wall that had in fact lifted hours earlier (last real HTTP 429 at 2026-11-30 18:14:04Z, last `rate_limited` run at 19:53:53Z). The stamp is now the **guard's** to consume: the card resumes on its own when the deadline elapses, and only a **new** rate-limited run parks it again — which is what keeps the park bounded. 4 new regression tests in `tests/hermes_cli/test_kanban_quota_park_release.py` (1 fails without the fix, all 4 pass with it); 25 pass across the three quota-park suites, 49 across the quota-park + exit-trailer suites. This page's code snippet and the *A card is parked and never resumes* troubleshooting entry were updated to match the new behaviour, and the freeze's detection query was added. | (this commit) |
| 2026-11-30 | **Page published** to the Obsidian vault at `Homelab/10-Services/Kanban/kanban-notifier-burst-cap.md` and verified byte-for-byte against the repo source, on both the vault API and the canonical NFS mount (the vault copy had been stale — it predated the two burst-control auditing subtleties — and was re-published from this file). Every figure on this page was re-verified against the live `homelab` board on 2026-11-30: 159 `gave_up` across 55 cards in the 05:00Z hour; 119 `gave_up` across 56 cards and 56 `quota_parked` between the commit and the restart; last `gave_up` 06:10:43Z; zero `gave_up` after the 06:16:53Z restart; 49 distinct cards parked after it; the 05:42:42Z/05:42:43Z `quota_parked` wave and the 05:43:39Z `gave_up` wave are the **same 50 cards** (identical sets, gap 57 s). Test suites re-run at HEAD: 37 passed. | `ef1c0a928b` |
| 2026-11-30 | **Figures re-verified against the live `homelab` board** and three claims corrected: (a) the 2026-11-29 `gave_up` hour table is now the **complete** table — the 14:00Z hour (90 events / 31 cards) and the 21, 22 and 23:00Z hours were missing; (b) the subscription count was wrong — the board carried **251** subscription rows when the storm began, not 264, and the rows are **not** all Bryan's DM (**259** of today's **265** point at the DM `8943042074`, **6** at the WA Services group `-1004452024623`); (c) the **16:00Z–20:10Z** window figure was kept but disambiguated — 523 events / 57 cards is the **bounded** window, while the five *full* hours 16–20 give 774 / 58. Added the `t_3d00480e` re-park-loop failure mode (49 cards, ~109 parks each) as a named troubleshooting entry with a detection query, since the code comments it but the page previously only cross-referenced the card. | `0292c13ac5` |
| 2026-11-30 | **Page created** by @librarian for `t_26b03223`, documenting the doc-in-commit half of `a09c38a3a6`: the notifier burst cap (per-chat cap, provider-incident collapse, member truncation, fingerprint dedupe), the removal of failure kinds from the agent wake path, the run-scoped exit trailer, and the stale-import operational lesson with its measured 2026-11-30 timeline. | `a09c38a3a6` |
| 2026-11-29 | Quota walls **park** instead of giving up (`t_aa941a8e`). Failure notifications batched per destination. Retry budget made configurable via `kanban.rate_limit_retry_limit`. | `a09c38a3a6` |
| 2026-11-17 | Budget evaluated **board-wide** over dispatchable cards (`ready`, `running`) on every reclaim phase, via `_rate_limit_candidates()`. | `e1f6421ca8` |
| 2026-11-16 | Bounded rate-limit retry budget added: `_rate_limit_streak()`, `_account_rate_limits()`, `_RATE_LIMIT_RETRY_LIMIT=5`. Fixes the unbounded quota-wall requeue loop on `t_911cf02a`. | `ba9fd7de95` |
