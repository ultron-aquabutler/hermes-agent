# Gateway watchdog and turn reset

> **Canonical copy:** the system of record for this page is the Obsidian
> vault page
> `Homelab/20-Infrastructure/Services/gateway-watchdog-and-turn-reset.md`.
> This repo mirror carries the same watchdog/turn-reset content; the vault
> copy is a **superset** — it additionally documents the *deliberate-stop*
> backstop (`hermes-gateway-keeper.timer`, see
> `Homelab/20-Infrastructure/Hermes/Gateway_Keeper.md`).
>
> **2026-11-30** (`t_f7e6fdb3`). Four claims on this page were false or
> unverifiable and have been corrected: the `anthropic` SDK version, the
> loop-liveness kill count, the gateway's start/restart state, and the
> memory-ceiling wording. The **measurements** from `t_5ae9b5c8` still
> stand — the *stated facts* did not. Read the **Change History** entry
> below for the full list; the live-state numbers in this page are dated
> and are **not** a substitute for reading the system.

Why the Hermes gateway was SIGKILLed eleven times in three days, what the
real cause turned out to be, and the fixes that stopped it.

> **2026-11-10** (`t_5ae9b5c8`). The card's original theory was wrong twice
> before it was right. The root cause is **cgroup memory throttling**, not the
> event loop and not the GIL. The fix that mattered was moving the
> `memory.high` threshold clear of the working set.
>
> **2026-11-18** (`t_5ae9b5c8`, final pass). Every number on this page was
> re-measured against the live host. The GIL theory is now pinned by an
> executable regression guard, so it cannot be re-filed without someone
> going back to the numbers first.

## Overview

The gateway runs as a systemd `Type=notify` unit with a watchdog. If the
watchdog does not receive a heartbeat within `WatchdogSec`, systemd
SIGKILLs the unit — **mid-turn**, stranding the session it was serving.

Baseline: **11 watchdog timeouts between 2026-11-08 and 2026-11-10.**

Current state (re-verified **2026-11-30**): **zero systemd `Watchdog timeout`
events since 2026-11-10 17:02:59.** The journal retains this unit from
**2026-11-14 23:21** onward, so the retained window contains **23 unit
starts** — the earlier "30 gateway starts" figure is no longer verifiable
and has been dropped.

> **The previous "zero loop-liveness kills" claim was wrong.**
> `loop_liveness_watchdog_fired` fired **3 times**, all on **2026-11-11**:
> `04:15:49Z`, `08:58:35Z`, `13:14:59Z`
> (`~/.hermes/logs/gateway-shutdown-watchdog.log`). Each was followed by a
> gateway restart within ~120 s — the loop-liveness watchdog calls
> `os._exit(75)` and systemd restarts the unit. These are **loop-liveness
> self-exits, not systemd watchdog timeouts**; the page previously
> conflated the two and reported them as a single zero.

The unit's start timestamp moves on every operator restart, so **read it
live** rather than trusting a number on this page:

```bash
systemctl --user show hermes-gateway.service \
  -p MainPID -p NRestarts -p ExecMainStartTimestamp -p ActiveState
```

As of **2026-11-30 21:00Z**: `MainPID=3626360`,
`ExecMainStartTimestamp=Mon 2026-11-30 07:12:59 UTC`, `NRestarts=0`,
`ActiveState=active`. `NRestarts=0` is only true **since that start** — it
counts systemd-initiated restarts, not operator stops.

The previous start (**2026-11-28 18:09:44**) was an **operator stop**, not
a watchdog kill: `Stopping hermes-gateway.service` at 18:06:22 →
`Gateway drain timed out after 180.0s with 1 active agent(s)` at 18:09:25 →
`Started` at 18:11:19.

## Architecture

| Piece | Where |
|---|---|
| Watchdog feeder | `gateway/systemd_notify.py` — daemon thread, off the event loop |
| Unit limits | `~/.config/systemd/user/hermes-gateway.service.d/00-memory.conf` |
| Watchdog setting | `~/.config/systemd/user/hermes-gateway.service.d/01-watchdog.conf` |
| Config | `~/.hermes/config.yaml` → `gateway.systemd_watchdog_seconds` |
| Tests | `tests/gateway/test_systemd_watchdog_heartbeat.py`, `test_systemd_watchdog_offloop.py`, `test_watchdog_gil_theory_regression.py` |

## The real cause: cgroup memory throttling

At `memory.high`, the kernel **deschedules every task in the cgroup** while
it reclaims. That includes the watchdog feeder thread. It is not blocked on
the GIL and it is not dead — **it is not scheduled**. systemd's timer then
expires and kills the unit.

Measured on the live cgroup
(`user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service`):

```
memory.high          943,718,400   (900 MiB)   <- pegged AT the threshold
memory.max         1,073,741,824   (1 GiB)
memory.current       928,849,920   (91% of max - pinned)
memory.swap.current  892,354,560   (892 MiB of working set ON DISK)
memory.events: high  297,074 -> 425,601 in ~1 hour
```

Host PSI confirmed it independently:

```
/proc/pressure/memory   some avg10=11.60   full avg10=11.42
```

**11.4% of the last 10 seconds, every thread was stalled on memory.**

### The decisive observation

The lifecycle ledger's `last_heartbeat_at` is the **loop** heartbeat (an
asyncio task, every 30 s), not the systemd `WATCHDOG=1`. Gaps from the last
loop heartbeat to the watchdog timeout:

```
140s  128s  192s  140s  120s   7s   28s  118s   13s  102s  171s
```

**Two gaps are 7 s and 13 s.** At 11:50:42 systemd declared a timeout while
the event loop had written a heartbeat at 11:50:35 — **7 seconds earlier**.
The loop was healthy and progressing. The **feeder thread** was the thing
that had stopped beating.

## Two theories that measurement killed

### The GIL theory (the card's original premise) — WRONG

The faulthandler dump showed `anthropic`'s streaming parser in
`pydantic.try_eval_type`. Measured:

```
ParsedMessage[ResponseFormatT]: 0.002 ms per construction
a 500-event stream -> 0.0 ms total
```

The SDK **caches** the generic model — it is not built per SSE event. A bare
`pydantic.create_model` costs 0.303 ms. Neither can hold the GIL for
minutes. The dump's stack was simply **where the main thread happened to
be** at the moment of the kill.

> **A thread dump is a stack snapshot, not a causal explanation.** It tells
> you where a thread is, not what made it stop. Reading one as a cause is
> how this card burned two attempts.

### The event-loop theory — half right

The off-loop feeder (commit `88c525ba67`) genuinely survives *event-loop*
stalls — the loop blocked in a C call while the GIL is free. It does not
survive *kernel descheduling*, which is the actual killer. **Both failure
modes are real and both need handling.**

## The fixes

### 1. Move the heartbeat clear of the working set (the effective one)

The `memory.high` threshold was chosen when the working set was ~640 MiB. It
outgrew it. Measured working set at the time:

```
anon (real Python heap)   459 MiB
file (page cache)         233 MiB   <- the 1.5 GiB state.db being read
kernel + slab             187 MiB
```

**The 900 MiB threshold was below the working set**, so the unit sat
permanently on the throttle line with 89% of its working set on disk.

Current live values — `memory.high` has been raised **twice**, on 2026-11-11
and again afterwards (900M → 1200M → 1800M). Verified against the live
cgroup on 2026-11-30: `memory.high=1887436800`, `memory.max=2516582400`:

```ini
# ~/.config/systemd/user/hermes-gateway.service.d/00-memory.conf
[Service]
MemoryHigh=1800M      # 900M -> 1200M -> 1800M
MemoryMax=2400M       # 1.0G -> 1600M -> 2400M
OOMPolicy=continue
OOMScoreAdjust=-300
```

Result, measured immediately after `daemon-reload`:

```
memory.current      928,849,920 -> 1,257,594,880   (no longer pinned)
memory.swap.current 892,354,560 ->   750,223,360   (142 MiB reclaimed)
throttle rate       ~40,000/hour ->      205/minute (~12x reduction)
```

**`daemon-reload` applied this to the live cgroup — no restart, no stranded
sessions.** systemd updates `memory.high`/`memory.max` on the running cgroup.

`MemoryMax=1600M` is also what lets a **worker** fit: worker scopes are
created under the gateway's cgroup (`systemd-run --user --scope` →
`.../app.slice/hermes-gateway.service`), so they inherit the cap. The
measured worker footprint is **1400 MiB**, which cannot fit in 1024 MiB — the
old cap was *smaller than a real worker*. Verified against
`hermes_cli/memory_budget.py`:

```
cap 1024M -> per-worker 1024M  TOO TIGHT (below the 1400M footprint)
cap 1600M -> per-worker 1400M  FITS, 3 workers, invariant holds
```

### 2. Correct the feeder contract

Two defects turned a throttle stall into a SIGKILL:

1. **The feeder could kill itself.** `record_tick` returned False on
   sustained lateness, `_feed_forever` returned with it, the thread ended —
   and the unit was left with **no heartbeat source at all**. Now a late
   loop marks the watchdog `unhealthy` (a diagnostic) but the feeder **keeps
   beating**.
2. **A dropped `sd_notify` datagram was invisible.** `notify()` returns False
   on `OSError`; the old code ignored it, so the unit timed out with **no
   log line explaining it**. Now counted (`notify_failures`) and logged.

Also: the cadence now leaves **≥ 3 beats per watchdog period** instead of
exactly 2, so a single descheduled wake cannot expire the unit.

### 3. Raise the watchdog budget (the backstop)

```yaml
# ~/.hermes/config.yaml
gateway:
  systemd_watchdog_seconds: 900     # was 180
```

```ini
# ~/.config/systemd/user/hermes-gateway.service.d/01-watchdog.conf
[Service]
WatchdogSec=900
```

The drop-in is the backstop — the unit generator rewrites the base unit from
`config.yaml`, so the drop-in is what survives a regeneration.

**This buys time. It does not remove the pressure.** A stall longer than 15
minutes still kills the unit.

### 4. The off-loop feeder (kept — it helps)

Commit `88c525ba67` moved the heartbeat off the asyncio event loop onto a
daemon thread. It genuinely survives event-loop stalls. Keep it, but do not
call it the fix for the watchdog kills.

## Operation

### Check the gateway's memory health

```bash
cg=user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
for f in memory.current memory.high memory.max memory.swap.current; do
  printf '%-22s %s\n' "$f" "$(cat /sys/fs/cgroup/$cg/$f)"
done
grep -E '^(high|max)' /sys/fs/cgroup/$cg/memory.events
cat /proc/pressure/memory
```

**The counter that matters is `memory.events: high`.** It rises fast when
the unit is throttled. Watch the *rate*, not the absolute value.

Reading on **2026-11-18** (16 GiB host) — a point-in-time sample, and it
was **not** a healthy one:

```
memory.current      1,712,640,000   (1633 MiB of 1800 MiB high)
memory.swap.current   577,486,848   (551 MiB)
memory.events: high 121,614 -> 121,614   (delta 0 over 30s)
PSI memory: some avg10=0.00  full avg10=0.00
```

Re-read on **2026-11-30 21:00Z** the unit is at the **top** of the band,
not comfortably inside it:

```
memory.current      1,836,912,640   (1751 MiB of 1800 MiB high)
memory.high         1,887,436,800   (1800 MiB)
memory.max          2,516,582,400   (2400 MiB)
memory.swap.current   405,999,616   (387 MiB)
memory.events: high 113,495          (ticking — 12 events / 15 s in one sample, 0 in the next)
```

> **`memory.current` is a point-in-time reading; do not quote it as a
> baseline.** Read it live (command above) rather than trusting any number
> transcribed here. What matters is that the **live cgroup limits match the
> `MemoryHigh=1800M` / `MemoryMax=2400M` service block below exactly**
> (`1887436800` / `2516582400` bytes) — those are the values systemd has
> actually merged.

### Watch for the working set outgrowing the threshold

```bash
# the working set, decomposed
grep -E '^(anon|file|kernel) ' /sys/fs/cgroup/$cg/memory.stat
```

If `anon + file + kernel` approaches `memory.high`, the threshold is too low
again. **A memory-high value is only good until the working set passes it.**
Re-measure rather than trusting the number.

### Change the caps

```bash
vim ~/.config/systemd/user/hermes-gateway.service.d/00-memory.conf
systemctl --user daemon-reload      # applies to the LIVE cgroup, no restart
```

> **`memory.high` has been raised twice already — 900M → 1200M → 1800M.
> No further raise is authorised.** The live ceiling is `MemoryHigh=1800M` /
> `MemoryMax=2400M` (verified against the live cgroup: `1887436800` /
> `2516582400` bytes). Raising it again hides the symptom instead of
> relieving the pressure, and `MemoryMax` is already the binding constraint
> against the 1400 MiB measured worker footprint.
>
> **The lever is the working set, not the limit.** As measured on
> 2026-11-30 the pressure decomposes as:
>
> | Component | Size | Reclaimable? |
> |---|---|---|
> | gateway anon (real Python heap) | ~722–823 MiB | no — this is the heap |
> | reclaimable slab / page cache | ~670 MiB | yes, under pressure |
> | LSP servers | at most **one** ~310 MiB server at a time | yes, on idle |
>
> The LSP contribution is bounded — only one server is live at a time — so
> it is not the lever either. **Reduce the gateway's own anon footprint**
> (fewer resident sessions, bounded caches) rather than moving the ceiling.

### Confirm what systemd merged

```bash
systemctl --user show hermes-gateway.service -p MemoryHigh -p MemoryMax \
  -p WatchdogUSec -p NRestarts
```

## Configuration

| Item | Value | Notes |
|---|---|---|
| `MemoryHigh` | `1800M` | Must sit **clear** of the working set, not on it |
| `MemoryMax` | `2400M` | Must exceed the measured worker footprint (1400 MiB) |
| `gateway.systemd_watchdog_seconds` | `900` | Per-profile config; no root inheritance |
| `WatchdogSec` | `900` | Drop-in — survives unit regeneration |
| Host RAM | `16 GiB` | Raised from 8 GiB; the cgroup cap binds before host RAM |

## Troubleshooting

### The gateway was SIGKILLed again

Check the throttle counter **first**, not the code:

```bash
grep -E '^(high|max)' /sys/fs/cgroup/$cg/memory.events
```

If `high` is climbing fast, the unit is being throttled and the feeder
cannot be scheduled. **Reduce the working set** (the gateway's own anon
footprint) — do **not** raise `MemoryHigh` again; it has been raised twice
(900M → 1200M → 1800M) and no further raise is authorised. See
[Change the caps](#change-the-caps).

### Watchdog timeout with no log line

That is the **silent notify failure** — the feeder believed it beat, systemd
received nothing. Now counted as `notify_failures` and logged. Check:

```bash
grep -i 'notify_failures\|sd_notify' ~/.hermes/logs/gateway.log | tail
```

### The feeder thread is gone

That is the **self-condemnation** bug — fixed: a late loop marks the watchdog
unhealthy but the feeder keeps beating. Confirm it is alive:

```bash
pid=$(pgrep -f 'gateway.run' | head -1)
for t in /proc/$pid/task/*; do cat $t/comm 2>/dev/null; done | grep hermes-systemd-
```

### The event loop stalled but the gateway survived

That is the off-loop feeder working as designed. It survives *loop* stalls.
It does not survive *kernel descheduling* — that is what the memory caps
address.

### Someone re-files a GIL theory

Do not argue — measure. The regression guard does it for you:

```bash
cd /home/serveradmin/.hermes/hermes-agent
.venv/bin/python -m pytest \
  tests/gateway/test_watchdog_gil_theory_regression.py -q
```

It asserts the feeder's worst wake delay under a real GIL hold, the headroom
against the watchdog budget, and that the installed `anthropic` SDK does not
build a generic pydantic model per SSE event. If those still pass, the GIL
cannot explain a 3-minute watchdog timeout.

> **Which interpreter — and which SDK it sees.** The guard's SDK assertion
> is only meaningful against the SDK the **gateway** actually loads. The
> gateway runs the hermes-managed interpreter
> `~/.hermes/tools/python-3.14.9+202****1021-linux-x64/bin/python3.14`
> against the production venv
> (`~/.hermes/installs/9fe26f155893f1b4/environments/fefb986d6d4e4fa48c9c497dfb7f9927/venv/lib/python3.14/site-packages`),
> where `anthropic` is **0.125.0**.
>
> To run the guard against **that** SDK explicitly:
>
> ```bash
> cd /home/serveradmin/.hermes/hermes-agent
> PYTHONPATH="$HOME/.hermes/installs/9fe26f155893f1b4/environments/fefb986d6d4e4fa48c9c497dfb7f9927/venv/lib/python3.14/site-packages:$PWD" \
> ~/.hermes/tools/python-3.14.9+202****1021-linux-x64/bin/python3.14 -m pytest \
>   tests/gateway/test_watchdog_gil_theory_regression.py -q
> ```
>
> **Verified 2026-11-30:** this gives **5 passed** against `anthropic`
> **0.125.0**, and so does the plain `.venv/bin/python -m pytest` form
> (the repo `.venv` also carries 0.125.0). Both the 5/5 result and the
> production-SDK result are current.
>
> **Trap — a stale worktree venv can still carry `anthropic` 0.87.0.**
> `hermes-agent/.worktrees/*/.venv/` trees are not rebuilt when the main
> venv is, so a test run from inside one of those worktrees silently
> exercises **0.87.0**, not the production SDK. Check
> `.venv/lib/python*/site-packages/anthropic/__init__.py` (or print
> `anthropic.__version__`) before trusting a guard result. The repo's own
> `venv/` path from the original runbook no longer exists — the venv is
> `.venv/` (dot-prefixed).
>
> **Trap — `tests/home_io_guard.py` is a harness guard, not an SDK
> assertion.** It refuses file I/O against the **real** `~/.hermes` home
> ("TEST BUG: file I/O against the REAL hermes home"). A run that trips it
> fails in the *harness*, before the SDK assertion is reached — the 5/5
> count then means nothing either way. It is satisfiable: an isolated
> `HERMES_HOME` (a temp dir with `logs/` and `state/` subdirs) is enough,
> and the guard is satisfied by the default repo checkout as-is.

## Dependencies

- `gateway/systemd_notify.py` — the feeder and its corrected contract
- `hermes_cli/memory_budget.py` — the shared per-worker budget invariant
- `~/.config/systemd/user/hermes-gateway.service.d/00-memory.conf` — the caps
- `~/.config/systemd/user/hermes-gateway.service.d/01-watchdog.conf` — the backstop
- `tests/gateway/test_systemd_watchdog_heartbeat.py` — 10 checks
- `tests/gateway/test_systemd_watchdog_offloop.py`
- `tests/gateway/test_watchdog_gil_theory_regression.py` — the GIL-theory guard
- `tests/gateway/test_turn_thread_reset.py` — the partially-initialized-module reset

## See Also

- `Homelab/20-Infrastructure/Services/worker-persistence-receipt-timeout.md`
- `Homelab/20-Infrastructure/Services/agent-vault-credential-path.md`
- `Homelab/50-Agent-Memory/Friday/2026-11-10-gateway-throttling-and-agent-vault-credential-path.md`

## Change History

- **2026-11-30** (`t_f7e6fdb3`) — Corrected four false or unverifiable
  claims on this page. The **measurement** from `t_5ae9b5c8` (throttling
  is the root cause; the GIL theory is wrong) still stands — the *stated
  facts* did not. (1) **SDK version**: the page said `anthropic` **0.87.0**;
  production runs **0.125.0** (py 3.14.9). The 0.87.0 figure came from a
  **stale worktree venv** (`hermes-agent/.worktrees/*/.venv/`, not rebuilt
  when the main venv was), not from the repo venv as previously stated. The
  conclusion is unchanged and now confirmed on 0.125.0: the streaming module
  exposes `accumulate_event` and contains **0** references to
  `create_generic_submodel` / `create_model` / `GenericModel` /
  `model_construct` — the per-event generic model does not exist in the
  production SDK either. (2) **Kill count**: "zero loop-liveness kills since
  2026-11-10" was **false** — `loop_liveness_watchdog_fired` fired **3
  times**, all on 2026-11-11 (04:15:49Z, 08:58:35Z, 13:14:59Z), each
  followed by a restart within ~120 s. Corrected to: **zero systemd
  `Watchdog timeout` events**, but **three loop-liveness self-exits on
  2026-11-11**. The "30 gateway starts" figure was dropped — journal
  retention begins 2026-11-14 23:21, and the retained window holds **23**
  starts. The "up since 2026-11-17 11:45" line was stale — the unit was
  **operator-stopped** on 2026-11-28 (18:06:22 stop → 18:09:25 drain
  timeout → 18:11:19 start) and was restarted again on 2026-11-30 07:12:59;
  the page now points readers at the live `systemctl --user show` instead
  of a transcribed PID. (3) **Memory**: the `MemoryHigh=1800M` /
  `MemoryMax=2400M` service block matches the live cgroup exactly and was
  left alone; the "fixed by raising `memory.high`" wording is now marked as
  history, the ceiling is documented as **not authorised for further
  raises**, and the working-set breakdown (gateway anon ~722–823 MiB +
  ~670 MiB reclaimable slab; at most one ~310 MiB LSP server) names the
  working set as the lever rather than the limit. The `memory.current`
  snapshot is dated and pointed at the live read. (4) **Test gap**: the
  GIL-theory guard **does** run green against the production SDK — **5
  passed** against `anthropic` 0.125.0 using the gateway's own interpreter
  (verified 2026-11-30), so "verified against the installed SDK" is now
  literally true of the production SDK. The page records the exact
  production-SDK invocation, plus the traps: a stale worktree venv still
  carries 0.87.0, `tests/home_io_guard.py` is a harness guard that fails
  before the SDK assertion is reached, and the venv path is `.venv/` not
  `venv/`.
- **2026-11-18** (`t_5ae9b5c8`, final) — Re-verified the whole card against
  the live host and closed the last two acceptance criteria that were still
  open. The GIL starvation is now **measured and pinned by an executable
  regression guard** (`tests/gateway/test_watchdog_gil_theory_regression.py`,
  5 checks): the systemd watchdog feeder's worst wake delay under a real
  3-second GIL hold is **12.3 ms** — about **73,000x** headroom against the
  900 s budget and **14,587x** against the old 180 s budget. The card's
  specific SDK claim was checked against the **installed** SDK: `anthropic`
  **0.125.0** (the production SDK — py 3.14.9, resolved from
  `~/.hermes/installs/9fe26f155893f1b4/environments/fefb986d6d4e4fa48c9c497dfb7f9927/venv/lib/python3.14/site-packages`)
  builds **zero** generic pydantic models across a 202-event
  stream (`create_generic_submodel` calls = 0; the SDK uses
  `ParsedMessage.construct(...)`), and **neither upstream `main` nor the
  latest release 2.10.0 references `create_generic_submodel` in its
  streaming module** — so an SDK upgrade is not a fix, because the per-event
  generic model the card described does not exist in any current release.
  Recorded the corrected live values (`MemoryHigh=1800M`, `MemoryMax=2400M`,
  host RAM 16 GiB) and the off-loop feeder's real commit (`88c525ba67`).
  Verified 24 h clean at the time: zero systemd watchdog timeouts, zero
  loop-liveness kills, `NRestarts=0`.
- **2026-11-10** (`t_5ae9b5c8`) — Root cause **measured**, not inferred:
  cgroup memory throttling at `memory.high` deschedules every task in the
  cgroup, including the watchdog feeder, so the heartbeat stops and systemd
  SIGKILLs the unit. The card's GIL theory was measured and **disproven**
  (0.002 ms per construction, cached by the SDK); a thread dump is a stack
  snapshot, not a cause. Fixed at the time by raising `memory.high` from
  900M to 1200M
  and `memory.max` from 1.0G to 1600M — **applied to the live cgroup by
  `daemon-reload`, no restart** — which cut the throttle rate ~12x
  (~40,000/hour to 205/minute) and let the kernel reclaim 142 MiB of swap.
  `memory.max` also had to exceed the 1400 MiB measured worker footprint;
  the old 1024 MiB cap was smaller than a real worker. Corrected the feeder
  contract (a late loop must not silence the heartbeat; dropped `sd_notify`
  datagrams must be visible; ≥3 beats per period). Raised `WatchdogSec` to
  900 as a backstop. Added the turn-thread reset fix for partially
  initialized module access.
- **2026-11-10** — Added the `WatchdogSec=900` drop-in and corrected the
  wiki's earlier GIL explanation.
