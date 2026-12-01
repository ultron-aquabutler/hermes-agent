# Hermes-Agent Partial-Clone Pack Hygiene (hermes-agent checkout)

> Wiki page for the `hermes-agent` checkout's `blob:none` partial clone: the
> lazy-fetch pack pile, the tool that cleans it, the recurrence mechanism that
> creates it, and the fixes that contain the recurrence.
>
> Status: **THE PILE IS CLEANED AND THE RECURRENCE IS CONTAINED**, both verified
> against the live checkout on 2026-12-01.
>
> - The pack pile was cleaned by `t_6fe21111` using the sanctioned
>   `hermes_cli/git_pack_tidy.py`. Measured after: **14** pack files,
>   **55** pack-dir entries, `size-pack` **1.49 GiB**, `.git` **1.8 GB**,
>   `garbage` **0**.
> - The *recurrence* (why the pile kept growing) was fixed by commit
>   `7e3dbce2bc` from `t_6d2ffed7`: unbounded partial-clone git scans are now
>   refused, and abandoned foreground tool-call trees are reaped.
>
> The checkout under test: `/home/serveradmin/.hermes/hermes-agent`, a
> `blob:none` partial clone of `https://github.com/NousResearch/hermes-agent.git`.
> HEAD `ebb9b39c337` on branch `canonical-deploy-live`, **40** linked worktrees.
>
> Obsidian mirror: `Homelab/10-Services/Services/hermes-agent-partial-clone-pack-hygiene.md`

## Overview

### What this page is about

The `hermes-agent` checkout is a **partial clone** (`--filter=blob:none`) of the
upstream GitHub repo. A partial clone keeps only the blobs of the checked-out
tree locally; every other blob is fetched **on demand** from the promisor
remote when git actually needs it. That keeps the checkout small — and it is
deliberate. Do not "fix" it by converting the repo to a full clone.

The cost of that design is that **each on-demand fetch writes its own small
pack file** into `.git/objects/pack/`. Fetch enough blobs and the pack
directory grows into tens of thousands of entries.

That is exactly what happened. On 2026-11-30 the checkout carried:

| metric | before the cleanup | after the cleanup |
|---|---|---|
| `.git/objects/pack/*.pack` | 20,761 | **14** |
| `.git/objects/pack` dir entries (`ls … \| wc -l`) | 83,046 | **55** |
| `size-pack` | 1.97 GiB | **1.49 GiB** |
| `.git` total | 2.4 GB | **1.8 GB** |
| `garbage` (count-objects) | 3 (`tmp_pack_*` leftovers) | **0** |
| `packs:` (count-objects) | 20,761 | **14** |

### Why a pile of pack files is a memory problem, not a disk problem

This is the part that is genuinely counter-intuitive, and it is the reason
this page exists.

**Every file in a directory is one dentry + one inode.** The kernel caches
those in the slab allocator, and that cache is charged to whichever cgroup
walks the directory. 20,761 pack files therefore meant ~20,761 cached dentries
living in the **gateway cgroup's** `slab_reclaimable`, because the gateway is
the process that runs git against this checkout.

Measured on 2026-11-30 during the soak that surfaced this (`t_f544f38d`,
comments c10030/c10031):

- peak `slab_reclaimable` in `hermes-gateway.service` → **1.01 GB**
- the unit's `memory.high` → **1,887,436,800 B (1800 MiB)**
- `memory.current` pinned against `memory.high`, and `memory.events: high`
  climbing thousands per minute

So the pile was not consuming disk in any way the operator would notice on a
disk-usage chart. It was consuming **the gateway's memory budget as dentry
cache**, and pushing the gateway into reclaim thrash.

After the cleanup the same counter reads **108,739,472 B (103.7 MiB)**
(measured 2026-12-01 00:20Z; this is a live counter and it drifts — sample it,
do not treat any single printed value as a baseline). `memory.current` was
1,886,425,088 B against `memory.high` 1,887,436,800 B.

**The gateway was never restarted** for the cleanup: `NRestarts=0`,
`ExecMainStartTimestamp` still `Mon 2026-11-30 07:12:59 UTC`. The dentry
cache is reclaimable, so removing the files lets the kernel drop it.

### Two separate problems, often confused

Keep these apart — they have different fixes, different owners, and different
symptoms:

| | the **pile** | the **recurrence** |
|---|---|---|
| what | the accumulated pack files on disk | the process that keeps creating them |
| why | lazy promisor fetches, one pack each | unbounded git walks over a partial clone |
| fixed by | `hermes_cli/git_pack_tidy.py` (`t_6fe21111`) | `7e3dbce2bc` (`t_6d2ffed7`) |
| symptom | pack-dir entry count climbs | gateway cgroup pinned at `memory.high` |
| page | [Operation](#operation) | [The recurrence mechanism](#the-recurrence-mechanism-and-its-fix) |

Cleaning the pile without fixing the recurrence just resets the clock.
Fixing the recurrence without cleaning the pile leaves the dentry charge
already banked.

## Architecture

```
    agent / gateway process
         │
         │  git log --all --find-object=<sha>      (an unbounded history walk)
         │  git log --all -S'text'                 (needs blob CONTENT)
         ▼
    ┌──────────────────────────────┐
    │  git: needs a blob it does   │──►  blob NOT in the local pack
    │  not have (blob:none clone)   │
    └──────────────────────────────┘
         │
         │  ONE network fetch per missing blob, from the promisor remote
         ▼
    ┌──────────────────────────────┐
    │  .git/objects/pack/pack-*.pack│──► one NEW file per fetch
    └──────────────────────────────┘
         │
         │  every file = one dentry + one inode, cached in the slab
         ▼
    ┌──────────────────────────────┐
    │  gateway cgroup               │
    │  memory.stat: slab_reclaimable│──► 1.01 GB at the peak
    │  memory.high  = 1800 MiB      │
    └──────────────────────────────┘

    ── the two containment layers (both live, from 7e3dbce2bc) ──

    Layer 1: tools/git_history_scan_guard.py  ─► REFUSES the scan outright
             ("blocked: unbounded git history scan in a partial clone")
    Layer 2: GIT_NO_LAZY_FETCH=1             ─► makes any surviving lazy
             fetch a hard local error instead of a network fetch
```

### Where each piece lives

| Piece | Path | Role |
|---|---|---|
| the pack tidy | `hermes_cli/git_pack_tidy.py` | the sanctioned cleanup tool |
| the stale-garbage sweep | `hermes_cli/gitlock.py` → `clear_stale_tmp_packs()` | removes aborted-transfer leftovers |
| the pre-fetch hook | `hermes_cli/update_cmd_check.py` → `report_pack_tidy()` | runs the tidy on every `hermes update` |
| the mutator guard | `hermes_cli/update_custody.py` → `run_git()` / `CustodyRefused` | refuses mutating git while custody is held |
| the scan refusal | `tools/git_history_scan_guard.py` | refuses unbounded partial-clone history scans |
| the foreground reaper | `tools/foreground_reaper.py` | reaps abandoned foreground tool-call trees |
| the wait-loop heartbeat | `tools/environments/base.py::_wait_for_process` | heartbeats the reaper from the existing activity tick |
| the offline env | `tools/environments/local.py::_make_run_env` | injects `GIT_NO_LAZY_FETCH=1` into every local spawn |

### The measurement rules for this checkout

Two counting rules differ here, and mixing them produces a fake "count drift":

- **Dir entries:** `ls .git/objects/pack | wc -l` → **55**.
  `find .git/objects/pack -maxdepth 1 -printf '.'` → **56**, because `find`
  emits the directory itself. The historical `83,046` baseline used the `ls`
  rule, so **55 is the correct like-for-like figure**.
- **The pack-directory inode stays large.** `stat -c %s .git/objects/pack`
  → **7,344,128 B** and it does **not** shrink after the cleanup. ext4 does
  not shrink a directory file once it has grown. The per-entry dentry charge —
  the thing that actually hit the gateway cgroup — is what is gone. **Do not
  present the inode size as a remaining problem.**

## Operation

### The sanctioned tool — do not hand-roll this

`hermes_cli/git_pack_tidy.py` → `tidy_partial_clone_packs(repo_root, budget_seconds=…)`.

It was written for exactly this class of partial-clone pack explosion
(hermes-agent issue **#129712**), and `hermes update` already runs it on every
pre-fetch via `hermes_cli/update_cmd_check.py::report_pack_tidy` (line 56). It
is the supported path — a hand-rolled `git gc` variant is not.

What it does, in order:

1. **`_sweep_remnants(pack_dir)`** — removes `pack-*.*` metadata whose `.pack`
   payload is gone. (It handles `pack-*` only — see
   [the `tmp_pack_*` garbage files](#the-tmp_pack_garbage-files) for the other
   prefix.)
2. **`_erase_redundant_packs(...)`** — erases a promisor pack **only if every
   object in it is verifiably duplicated in another local pack**
   (`_is_redundant` checks against the other packs' indexes). It never deletes
   a non-duplicated object. A pack whose objects are unique among **all** packs
   is added to `state["kept"]` and is never a candidate again.
3. **`_merge_smallest_packs(...)`** — merges the smallest promisor packs with
   `git pack-objects --stdin-packs` down to
   **`PACK_COUNT_TARGET = 50`**, batched under a `merge_bytes` budget
   (128 MB default, halved on timeout).

#### Why it is safe beside a live checkout

| property | detail |
|---|---|
| **no network** | runs under `GIT_NO_LAZY_FETCH=1` — it never fetches from the promisor remote |
| **mutual exclusion** | takes a **kernel `flock`** on `.git/hermes-pack-tidy.lock`; the OS drops it when the holder exits, so there is no stale lock to judge |
| **crash-safe publish** | the merged `.pack` is `os.replace`d into place only **after** its `.idx`/`.rev`/`.promisor` siblings; git ignores an index whose `.pack` is absent, so a kill mid-write leaves only metadata, which `_sweep_remnants` collects on a later run |
| **never raises** | a failure is logged and the update continues |
| **state** | writes `.git/hermes-pack-tidy.json` (`v: 2`, with `seen` / `kept` / `merge_bytes`) |

### Run the tidy

```python
import sys; sys.path.insert(0, "/home/serveradmin/.hermes/hermes-agent")
from hermes_cli.git_pack_tidy import tidy_partial_clone_packs
from pathlib import Path
print(tidy_partial_clone_packs(Path("/home/serveradmin/.hermes/hermes-agent"), budget_seconds=600.0))
```

Measured on this checkout during `t_6fe21111`: 97 packs / 387 entries →
**14 packs / 55 entries** (`erased=2 merged=82 freed_bytes=5226391`).

`TidyResult` carries `erased`, `freed_bytes`, `merged`, `packs_left`,
`out_of_time`.

### Check the current state

```bash
cd /home/serveradmin/.hermes/hermes-agent
ls .git/objects/pack/*.pack | wc -l          # -> 14   (pack files)
ls .git/objects/pack | wc -l                 # -> 55   (dir entries, ls rule)
git count-objects -v                         # -> packs: 14, garbage: 0
du -sh .git/objects/pack                     # -> 1.6G
du -sh .git                                  # -> 1.8G
```

### The `tmp_pack_*` garbage files

The 3 aborted-transfer leftovers (`tmp_pack_GgHXyZ`, `tmp_pack_dQ3oqw`,
`tmp_pack_z4L7hZ`) that were sitting in the pack dir are **not** the tidy's
job — `_sweep_remnants` only handles `pack-*.*`.

They belong to `hermes_cli/gitlock.py` → `clear_stale_tmp_packs(repo_root)`
(line 425), which handles the prefixes `tmp_pack_`, `tmp_idx_`, `tmp_rev_`,
`tmp_mtimes_`, `.tmp-`, and also clears killed `tmp_graph_*` commit-graph
writes. It applies a **10-minute age gate**
(`STALE_TMP_PACK_MIN_AGE_SECONDS`) and **skips the sweep while any git
process is running**, so it is safe to call directly on the live checkout.

### The `tmp_pack_*` sweep, in code

```python
from hermes_cli.gitlock import clear_stale_tmp_packs
from pathlib import Path
print(clear_stale_tmp_packs(Path("/home/serveradmin/.hermes/hermes-agent")))
```

## The recurrence mechanism and its fix

### Why the pile kept coming back

**Every wide git walk over this checkout triggers lazy promisor fetches, and
each one writes a separate small pack file.** That is the whole mechanism.

Observed live during `t_6fe21111`: `git fsck --connectivity-only` and
`git rev-list --objects --all` together wrote **61 new packs in ~20 seconds**
(97 → 36 → re-tidied back to 14).

So the pile was not a one-off event — it was a steady state, and anything that
walked the whole tree produced more of it.

### The two containment layers (both live, from `7e3dbce2bc`)

**Layer 1 — refusal.** `tools/git_history_scan_guard.py` refuses a scan that
satisfies **all** of:

1. reads history — `git log`, `git rev-list`, `git whatchanged`
2. spans **every** ref — `--all`, `--branches`, `--tags`, `--remotes`, `--glob`,
   `--exclude`
3. needs blob **content** — `--find-object`, `-S`, `-G`
4. has **no scope bound** — the guard's `_BOUNDING_FLAGS` are `--since`,
   `--until`, `--after`, `--before`, `--max-count`, `-n`, `--author`,
   `--committer`, `--grep`, `--no-pickaxe`, or an explicit `<sha>..<sha>` range
   (`_RANGE_RE`)
5. is in a repo that is **actually** a partial clone

**Note the two bounding flags that do NOT actually bound a blob walk:**
`--author`, `--committer` and `--grep` filter the *commit list*, not the blobs
git fetches while walking it. They satisfy the guard's flag check, so use them
together with a real bound (`--max-count`, `--since`, or a range), not instead
of one.

**A pathspec alone is explicitly NOT treated as bounding.** `git log -- <path>`
narrows which commits are visited, but it does not stop git fetching blobs for
the commits it *does* visit when a pickaxe flag is present. The guard says so
in its own source comment, and the blocked message's suggested
`git log --since='2 weeks ago' -- <path>` pairs a pathspec with a date bound
for exactly this reason.

The refusal is hooked into `tools/terminal_tool.py::_pre_exec_block` (line 1417,
called at line 1558) and is raised as `_Rejected(_blocked_json(blocked,
"blocked"))` (line 1449) — the terminal-tool guard family's standard envelope
from `tools/terminal_tool_guards.py:62`. The message names the bounded
alternative:

> Blocked: unbounded git history scan in a partial clone. `git log --all
> --find-object=<sha>` in `<repo>` would make git lazily fetch every missing
> blob from the promisor remote, one network fetch per blob — unbounded work
> that can outlive the tool call and charge the gateway's memory budget. Use a
> bounded query instead: scope the scan to a ref range or a date window (for
> example `git log --since='2 weeks ago' -- <path>`), cap it with
> `--max-count`, drop `--all` in favour of an explicit ref, or use
> `--no-pickaxe` when the commit list alone is enough.

**Layer 2 — offline enforcement.** `GIT_NO_LAZY_FETCH=1` is set in
`tools/environments/local.py::_make_run_env` (line 823) for every local
spawn. Git ≥ 2.36 (live git here is **2.43.0**) treats a missing promisor
object as a **hard local error** instead of a network fetch. A caller that
deliberately wants to fetch sets `GIT_NO_LAZY_FETCH=0` explicitly, which wins.

The same posture is applied fleet-wide on the update path:
`hermes_cli/gitlock.py:920` and `hermes_cli/_subprocess_compat.py:283`
(`NO_LAZY_FETCH_ENV`).

### The foreground reaper (the other half of `7e3dbce2bc`)

A foreground `terminal` call running an unbounded `git log --all` scan left its
subprocess tree alive in the `hermes-gateway.service` cgroup for **11 h 40 m**,
charged against the unit's `memory.high`/`memory.max`, with
`memory.pressure` reporting `full avg10=0.83`.

The deadlocked shape observed on 2026-11-30 (abandoned Telegram DM turn
`HERMES_SESSION_ID=20261127_202808_498f94a0`):

```
pid 171104  ppid 1534648 (THE GATEWAY)  state S  wchan pipe_read
pid 171107  ppid 171104  wchan do_wait
pid 171108  ppid 171107  wchan do_wait   cmd: git log --all --format=%h --find-object=...
pid 171109  ppid 171108  wchan pipe_read  cmd: head -1
```

The abandoned turn's drain thread died with it, so the pipe's read end was
never drained and never closed: the writer blocked in `pipe_write`, its parent
blocked in `do_wait` waiting for it. Writer waits for reader, reader waits for
writer.

The mechanism that was already there — and why it was not enough —
`tools/environments/base.py` had a foreground registry, `_live_foreground`,
populated in `_leave_foreground_spawn()` and popped after the wait returned. But
it was only ever a **funnel**: consumed by
`tools/terminal_tool_lifecycle.py::cleanup_all_environments` (process exit),
`gateway/shutdown_watchdog.py` (hard-exit path) and `gateway/run_shutdown.py`
(gateway shutdown). **Nothing reaped a foreground tree whose tool call was
abandoned while the gateway kept running.** The registry's `finally` block —
the thing that would have let the exit funnel kill the tree — never ran,
because the thread running it was gone.

The fix, new `tools/foreground_reaper.py`:

- `register_foreground_spawn()` / `heartbeat_foreground_spawn()` /
  `forget_foreground_spawn()` — a process-wide `REAPER` singleton
  (`REAPER = ForegroundReaper()`).
- Each foreground spawn is registered with its **process group id** and the
  **leader's start-time fingerprint** (captured while the leader is certainly
  alive), so a later reap can prove the group is still the one it created.
- The wait loop in `tools/environments/base.py::_wait_for_process` heartbeats
  the spawn on every `touch_activity_if_due` tick (**~10 s**) — piggybacking
  the existing activity callback, so no new wakeups are introduced.
- A daemon thread sweeps every **15 s** and reaps any spawn whose heartbeat
  has gone stale (**>180 s**).
- The kill path is children-first **SIGTERM → wait → SIGKILL → escapee sweep**,
  using the same `start_time_fingerprints_match` PID-reuse guard the
  environment's own kill path uses. It **never signals the reaper's own
  process group**.

| constant | value | file |
|---|---|---|
| `DEFAULT_STALE_SECONDS` | 180.0 | `tools/foreground_reaper.py:59` |
| `SWEEP_INTERVAL_SECONDS` | 15.0 | `tools/foreground_reaper.py:62` |
| `HEARTBEAT_INTERVAL_SECONDS` | 10.0 | `tools/foreground_reaper.py:66` |

**The staleness window must exceed the heartbeat interval.** A window shorter
than the heartbeat interval makes healthy commands look abandoned between
heartbeats.

**The sweep's staleness decision uses the REAL clock only.** `sweep(now=…)`
accepts an argument for signature compatibility but deliberately ignores it for
staleness — an injected clock must never be able to reap a live spawn.

### Manual reclamation

```python
from tools.foreground_reaper import reap_abandoned_foreground_spawns
reaped = reap_abandoned_foreground_spawns(stale_seconds=180.0)
```

`stale_seconds` overrides the reaper's staleness window **for this sweep
only** — the previous value is restored afterwards.

## Configuration

### `GIT_NO_LAZY_FETCH=1` — the fleet's no-network posture for git

`GIT_NO_LAZY_FETCH=1` is set **globally in this environment**. It is a
deliberate fleet posture for git operations, not a broken clone.

**Do not read "lazy fetching disabled" as a fault.** Git prints:

```
warning: lazy fetching disabled; some objects may not be available
```

That is the intended behaviour: the scan is refused the network rather than
silently downloading a storm of blobs.

To exercise the promisor path deliberately, clear it for one command:

```bash
env -u GIT_NO_LAZY_FETCH git cat-file -p <sha>
```

Where the posture is set:

| location | line | what it covers |
|---|---|---|
| `tools/environments/local.py::_make_run_env` | 823 | every local terminal spawn |
| `hermes_cli/gitlock.py` | 920 | git operations under the update lock |
| `hermes_cli/_subprocess_compat.py` | 283 | `NO_LAZY_FETCH_ENV` |

A caller that wants to fetch deliberately sets `GIT_NO_LAZY_FETCH=0`
explicitly, which wins over the default.

### The partial-clone config spelling

**The live repo records the filter as `remote.origin.partialclonefilter =
blob:none`, not `extensions.partialclone`.** The guard therefore reads it with
`git config --get-all` rather than a regex over `.git/config` — a hand-rolled
regex gets the key name wrong and silently fails to detect the partial clone.

```bash
git -C /home/serveradmin/.hermes/hermes-agent config --get-all remote.origin.promisor
# -> true
git -C /home/serveradmin/.hermes/hermes-agent config --get-all remote.origin.partialclonefilter
# -> blob:none
git -C /home/serveradmin/.hermes/hermes-agent config --get-all extensions.partialclone
# -> (empty)
```

A partial clone requires **both** a promisor remote **and** a filter. The
guard accepts either spelling of the filter (`extensions.partialclone` for
git ≥ 2.26, `remote.<name>.partialclonefilter` for git ≥ 2.27) and checks the
remotes `origin`, `upstream`, `fork`.

### Tidy configuration

| setting | value | source |
|---|---|---|
| `PACK_COUNT_TARGET` | 50 | `git_pack_tidy.py:43` |
| `TIDY_BUDGET_SECONDS` | 60 | `git_pack_tidy.py:42` |
| `_MIN_PACK_AGE_SECONDS` | 3600 | `git_pack_tidy.py:46` |
| `_MERGE_BATCH_BYTES` | 256 MiB | `git_pack_tidy.py:47` |
| `_STATE_VERSION` | 2 | `git_pack_tidy.py:52` |
| `_LOCK_FILE` | `hermes-pack-tidy.lock` | `git_pack_tidy.py:54` |
| state file | `.git/hermes-pack-tidy.json` | `git_pack_tidy.py:51` |

`PACK_COUNT_TARGET = 50` is the tool's own stopping point. The surviving packs
are genuinely distinct object sets, not the small leftovers that caused the
problem.

### Gateway cgroup budget (context, not this page's subject)

| setting | value |
|---|---|
| `MemoryHigh` | 1,887,436,800 B (1800 MiB, HOLD) |
| `MemoryMax` | 2,516,582,400 B (2400 MiB) |
| cgroup path | `/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service` |

`hermes-gateway.service` is a **user** unit — inspect it with
`systemctl --user show hermes-gateway.service`.

## Troubleshooting

### Symptom: the pack count is climbing again

**That is the recurrence, not a new bug.** Any wide git walk over this
checkout triggers lazy promisor fetches, and each one writes a separate small
pack.

**Check first:**

```bash
cd /home/serveradmin/.hermes/hermes-agent
ls .git/objects/pack/*.pack | wc -l
```

If the count is climbing, look for what walked the tree — a `git log --all`,
a `git log -S`, a `--find-object` scan, or a `git grep` across all refs.

**Mitigations, in order of preference:**

1. **Prefer bounded reads** — `git log -n`, `git show <sha>`, `git cat-file` —
   over whole-tree walks.
2. **Use `GIT_NO_LAZY_FETCH=1` for read-only inspection.** It is the fleet
   default. With it set, git refuses to fetch and fails fast with
   *"lazy fetching disabled"* instead of silently downloading.
3. **Use a bounded query** when you do need history: `--since=`,
   `--max-count`, `<sha>..<sha>`, `--no-pickaxe`, or an explicit ref instead
   of `--all`.
4. **Re-tidy after any wide walk** (below).

### Symptom: pack count climbing again — re-tidy after a wide walk

```python
import sys; sys.path.insert(0, "/home/serveradmin/.hermes/hermes-agent")
from hermes_cli.git_pack_tidy import tidy_partial_clone_packs
from pathlib import Path
print(tidy_partial_clone_packs(Path("/home/serveradmin/.hermes/hermes-agent"), budget_seconds=600.0))
```

Measured on this checkout: 97 packs / 387 entries → **14 packs / 55 entries**
(`erased=2 merged=82 freed_bytes=5226391`).

### Symptom: "Blocked: unbounded git history scan in a partial clone"

That is the **guard working**. The command was refused on purpose.

**Decision tree:**

1. **Do you need blob content?** (`--find-object`, `-S`, `-G`)
   - Yes → you need a **bounded** query. Pick one:
     - `git log --since='2 weeks ago' -- <path>`
     - `git log --max-count=100 <explicit-ref>`
     - `git log <sha>..<sha> -- <path>`
     - `git log --no-pickaxe <explicit-ref>` (commit list alone is enough)
   - No → drop `--all` for an explicit ref, or add `--no-pickaxe`.
2. **Do you genuinely need the whole history's blob content?**
   Then you are asking for a full clone's worth of data from a partial clone.
   Read the history from a full clone, or run the query in a
   `--filter=blob:none` **full** clone elsewhere — not here.
3. **Is the repo actually a partial clone?** If not, the guard will not fire
   and the scan is allowed to run. Check
   `git config --get-all remote.origin.promisor` and
   `git config --get-all remote.origin.partialclonefilter`.

**Note:** with `GIT_NO_LAZY_FETCH=1` the backstop makes the *network fetch*
impossible, which is the part that leaked — but it does **not** make the scan
fast. The local pack walk is still expensive (a `--find-object` scan did not
finish in 30 s). **The refusal layer is what makes the query bounded; the
backstop only removes the network.**

### Symptom: "warning: lazy fetching disabled; some objects may not be available"

Not a fault. This is `GIT_NO_LAZY_FETCH=1` doing its job. See
[Configuration](#gits_no_lazy_fetch1--the-fleets-no-network-posture-for-git).

To exercise the promisor path deliberately:
`env -u GIT_NO_LAZY_FETCH git cat-file -p <sha>`.

### Symptom: the gateway is pinned at `memory.high`

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
cat "$C/memory.current" "$C/memory.high"; grep '^high' "$C/memory.events"
grep '^slab_reclaimable' "$C/memory.stat"
```

**Decision tree:**

1. **Is `slab_reclaimable` climbing back toward 1 GB?** Then a partial-clone
   scan ran. `ls .git/objects/pack | wc -l` and compare against **55**. Find
   the culprit in the gateway's child process tree and check the command line
   for `git log --all`, `git log -S`, `--find-object`, or `git grep`.
2. **Is there a `git`/`head` tree in the gateway cgroup** that has been alive
   for hours? That is the abandoned-foreground-tree shape. The reaper should
   take it within ~180 s of the heartbeat going stale; if it does not, call
   `reap_abandoned_foreground_spawns(stale_seconds=…)` manually.
3. **Is `memory.events: high` climbing thousands per minute** with
   `memory.pressure` reporting `full avg10` high? That is reclaim thrash —
   the cgroup wants memory it cannot get back. The dentry pile is the classic
   cause on this host.
4. **Is the memory NOT in `slab_reclaimable`?** Then this is a different
   defect. See
   [Telling this apart from other gateway memory defects](#telling-this-apart-from-other-gateway-memory-defects).

### Symptom: `git fsck` seems to hang

**`git fsck --connectivity-only` takes ~14 minutes on this clone.** Budget for
it. A 540 s timeout is **not** evidence of a problem. Run it in the background.

Also note: `git fsck` and `git rev-list --objects --all` are exactly the walks
that trigger lazy promisor fetches, so each one writes a pack. **Run the tidy
after any such walk.** The count is stable at 14 packs / 55 entries even after
fsck + rev-list + three batch-check sweeps over 4,583 objects.

### Symptom: an abandoned foreground tree is still there

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
cat "$C/cgroup.procs"
# then for each pid:
ps -o pid,ppid,stat,wchan:20,cmd -p <pid>
```

A tree whose leader's parent is the gateway, sitting in `wchan pipe_read`
with a `git`/`head` descendant, and whose age is hours, is the abandoned shape.

Manual reclamation:

```python
from tools.foreground_reaper import reap_abandoned_foreground_spawns
print(reap_abandoned_foreground_spawns(stale_seconds=180.0))
```

**Do not signal the reaper's own process group** — the kill path deliberately
avoids that, and a manual `kill -- -<pgid>` aimed at the wrong group takes
out the gateway.

### Symptom: the pack directory is still 7 MB of inode

**Expected.** `stat -c %s .git/objects/pack` → 7,344,128 B and it will not
shrink. ext4 does not shrink a directory file once it has grown. The
per-entry dentry charge — the thing that hit the gateway cgroup — is what was
removed. The directory-inode size is **not** a remaining problem.

### Telling this apart from other gateway memory defects

Do not conflate these:

| defect | signature | card |
|---|---|---|
| **this one** (pack pile / lazy fetch) | `slab_reclaimable` high, pack dir entry count climbing, a `git`/`head` tree in the gateway cgroup | `t_6fe21111`, `t_6d2ffed7`, `t_f544f38d` |
| LSP cgroup-scope exclusion | a language server listed in the gateway's `cgroup.procs` | `8d8d106e06` / `c73ac90dfb` |
| worker-persistence latch | a worker process that will not exit | `t_fbfadef3` |
| gateway self-restart guard | the gateway exiting and being restarted | `t_1915c9a3` |
| watchdog kill mechanism | a kill recorded by the watchdog | `t_5ae9b5c8` |

### Do NOT use these on this clone

- **`git gc --prune=now`** — all-or-nothing and slow on a checkout this size,
  and it can re-fetch from the promisor remote.
- **`git repack -a -d`** — drops unreachable objects and **does not honour
  reflogs**. **37 commits here are reachable only via reflog**
  (cherry-picks/rebases/amends that were later rewritten).
  `repack -a -d` would silently destroy them. The three the prior run flagged
  as at-risk — `248e89e8ec`, `6c84b284eb`, `da81807604` — are all still
  present.
- **`git gc`** — technically reflog-honouring, but all-or-nothing, and on a
  `blob:none` clone it can interact badly with the promisor remote.

Use `hermes_cli/git_pack_tidy.py`. It is the tool written for this.

### Why 14 packs remain, and that is fine

The surviving packs are genuinely distinct object sets (890 MiB, 102 MiB,
95 MiB, 88 MiB, 62 MiB, 59 MiB, 45 MiB, 34 MiB, 31 MiB, 31 MiB, 29 MiB,
26 MiB, 1.6 MiB, 1.3 MiB), not the small leftovers that caused the problem.
`PACK_COUNT_TARGET = 50` is the tool's own stopping point.

## Verification

Every number on this page was measured against the live checkout on
**2026-12-01 00:20Z**, not copied forward from a card body.

### The cleanup was verified, not asserted (`t_6fe21111`)

| check | result |
|---|---|
| `git fsck --connectivity-only` | **exit 0**, zero error lines (only informational `dangling` lines — retained-by-design unreachable objects) |
| all refs resolve | **2,267** refs, `cat-file -e` on every objectname → no failures |
| worktrees intact | **40** linked worktrees; HEAD unchanged (`ebb9b39c337`, branch `canonical-deploy-live`) |
| working tree | **41 dirty paths**, matching the pre-change baseline exactly |
| index intact | `git write-tree` → `d4925165c0…` |
| history reads | `git log` / `git show` / `git blame` all work; `git blame` resolves author+date through the consolidated packs |
| reflog-only commits preserved | **37** — including the three at-risk `248e89e8ec`, `6c84b284eb`, `da81807604` |
| partial clone still functions | proven with a valid negative control in a disposable `--filter=blob:none` clone |

**The partial-clone negative control** (the important one, because "it still
works" is otherwise an unverified claim):

- negative control (`GIT_NO_LAZY_FETCH=1`): `rc=128`, *"could not fetch … from
  promisor remote"* → the blob was genuinely absent locally
- test (lazy fetch allowed): `rc=0`, content returned, pack count 2 → 3
- a blob that is NOT in the local pack still fetches from the promisor remote
  on demand

### Re-derived independently (2026-12-01 00:20Z)

| metric | card body said | measured |
|---|---|---|
| `.git/objects/pack/*.pack` | 14 | **14** |
| pack dir entries (`ls … \| wc -l`) | 55 | **55** |
| pack dir entries (`find -printf '.'`) | 56 | **56** |
| `size-pack` | 1.49 GiB | **1,566,336 KiB = 1.49 GiB** |
| `.git` total | 1.8 GB | **1.8 G** |
| `garbage` | 0 | **0** |
| `packs:` (count-objects) | 14 | **14** |
| pack dir inode | 7,344,128 B | **7,344,128 B** |
| HEAD / branch | `ebb9b39c337` / `canonical-deploy-live` | **matches** |
| linked worktrees | 40 | **40** |
| gateway `slab_reclaimable` | 134 MB (card) / ~116 MB (hub) | **108,739,472 B (103.7 MiB)** — a live counter, it drifts |
| gateway `memory.current` / `memory.high` | 1.87 GB / 1.89 GB | **1,886,425,088 / 1,887,436,800 B** |
| gateway `NRestarts` | 0 | **0** |
| gateway `ExecMainStartTimestamp` | 2026-11-30 07:12:59Z | **Mon 2026-11-30 07:12:59 UTC** |

**`slab_reclaimable` is quoted with its timestamp because it drifts.** Do not
treat any single printed value as a baseline.

### Source claims checked against the code, not the card prose

| claim | where it lives |
|---|---|
| `PACK_COUNT_TARGET = 50`, `_STATE_VERSION = 2`, `_LOCK_FILE`, `_sweep_remnants` / `_erase_redundant_packs` / `_merge_smallest_packs` / `_is_redundant` | `hermes_cli/git_pack_tidy.py` (lines 43, 52, 54, 168, 223, 289, 206) |
| `NO_LAZY_FETCH_ENV` at line 920, `STALE_TMP_PACK_MIN_AGE_SECONDS`, `_TMP_PACK_PREFIXES`, `clear_stale_tmp_packs` at line 425 | `hermes_cli/gitlock.py` |
| `report_pack_tidy` at line 56 | `hermes_cli/update_cmd_check.py` |
| `run_git` at line 325, `CustodyRefused` at line 85 | `hermes_cli/update_custody.py` |
| `GIT_NO_LAZY_FETCH` injected at line 823 | `tools/environments/local.py::_make_run_env` |
| `REAPER` singleton, `DEFAULT_STALE_SECONDS=180.0`, `SWEEP_INTERVAL_SECONDS=15.0`, `HEARTBEAT_INTERVAL_SECONDS=10.0` | `tools/foreground_reaper.py` (lines 318, 59, 62, 66) |
| guard flags, `_is_partial_clone`, `git_history_scan_block`, `lazy_fetch_env_guard` | `tools/git_history_scan_guard.py` (lines 41, 47, 52, 56, 126, 259, 287) |
| `_live_foreground` registry, `touch_activity_if_due` | `tools/environments/base.py` (lines 59, 172) |

Also confirmed live: `7e3dbce2bc` is present in the checkout and **is on
`canonical-deploy-live`** (`git branch --contains 7e3dbce2bc` → `* canonical-deploy-live`).
`tools/foreground_reaper.py` and `tools/git_history_scan_guard.py` both exist
in the working tree. `git version` → **2.43.0**.

### The regression suites, honestly

`tests/tools/test_git_history_scan_guard.py` and
`tests/tools/test_foreground_reaper.py` were added by `7e3dbce2bc`.

**Measured on this host: `3 failed, 23 passed` in 38.5 s.** The three failures
are:

- `test_lazily_fetching_is_disabled_for_local_spawns`
- `test_caller_can_opt_back_in_to_fetching`
- `test_end_to_end_through_the_real_environment`

**These failures are NOT caused by `7e3dbce2bc`.** They are a **pre-existing
environment artifact** on this host, and the proof is that a **pre-existing**
test file that `7e3dbce2bc` never touched fails the same way with the
identical assertion:

```
$ .venv/bin/python -m pytest tests/tools/test_local_env_bot_desktop.py -q
FAILED tests/tools/test_local_env_bot_desktop.py::test_running_bot_desktop_display_rides_along
FAILED tests/tools/test_local_env_bot_desktop.py::test_running_bot_desktop_beats_the_session_snapshot
FAILED tests/tools/test_local_env_bot_desktop.py::test_stopped_bot_desktop_leaves_the_seat_env_alone
FAILED tests/tools/test_local_env_bot_desktop.py::test_routing_does_not_stamp_bot_desktop_activity
4 failed in 10.23s
   ... tests/home_io_guard.py:160: AssertionError
```

The mechanism: `tests/home_io_guard.py` refuses **any** file I/O under the
real `/home/serveradmin/.hermes`. The failing path is
`_make_run_env` → `_scrubbed_env` → `_user_tools_first` → `user_facing_path` →
the npm store root resolution → `<real home>/manifest.json`. The npm store root
resolves into the **real** Hermes home regardless of the `HERMES_HOME`
sandbox, so the guard trips. Isolating `HERMES_HOME` does not change it
(verified by re-running with `HERMES_HOME` unset and with a temp `HERMES_HOME`
— same 3 failures both times).

**The mechanism under test is nevertheless correct**, verified directly:

```
_make_run_env({})                  -> GIT_NO_LAZY_FETCH = '1'
_make_run_env({"GIT_NO_LAZY_FETCH": "0"}) -> GIT_NO_LAZY_FETCH = '0'
```

and the two pre-existing frames (`_append_missing_sane_path_entries`,
`_user_tools_first`) both succeed when called outside pytest.

**So: the fix works; the test harness on this host cannot run that code path
because of the real-home guard.** Do not read the 3 failures as a regression,
and do not "fix" it by weakening the guard.

> Note: the count is **23 passed + 3 failed = 26 collected**, matching the
> card's "26 new tests" claim (11 in the guard file, 6 in the reaper file as
> `def test` functions, plus parametrised cases expanding to 26 collected).

## Dependencies

| dependency | why |
|---|---|
| `hermes_cli/git_pack_tidy.py` | the pack tidy (`tidy_partial_clone_packs`) |
| `hermes_cli/gitlock.py` | `clear_stale_tmp_packs`, the flock, and the `GIT_NO_LAZY_FETCH` posture |
| `hermes_cli/update_cmd_check.py` | `report_pack_tidy`, the pre-fetch hook that calls the tidy |
| `hermes_cli/update_custody.py` | `run_git` / `CustodyRefused`, the mutator guard used by the merge step |
| `tools/git_history_scan_guard.py` | refuses unbounded partial-clone history scans |
| `tools/foreground_reaper.py` | reaps abandoned foreground tool-call trees |
| `tools/environments/base.py` | `_live_foreground` registry, `_wait_for_process` heartbeat |
| `tools/environments/local.py` | `_make_run_env` injects `GIT_NO_LAZY_FETCH=1` |
| `tools/terminal_tool.py` | `_pre_exec_block` hook for the scan guard |
| `hermes-gateway.service` (a **user** unit) | the cgroup the dentry charge lands in |
| git ≥ 2.36 | `GIT_NO_LAZY_FETCH` support (live git here: **2.43.0**) |
| the upstream promisor remote | `https://github.com/NousResearch/hermes-agent.git` |

## See Also

- `t_6fe21111` — the pack-pile cleanup that produced the current 14-pack /
  55-entry state. **Closed and independently verified.**
- `t_6d2ffed7` — fixed the *recurrence* (unbounded partial-clone scans,
  abandoned foreground tool-call trees); commit `7e3dbce2bc`.
- `t_f544f38d` — the gateway-memory soak that surfaced the pile; report at
  `workspaces/t_f544f38d/gateway-memory-soak-report.md`, section 11.
- `t_afca7c3e` — the librarian card covering the `7e3dbce2bc` reaper/guard
  narrative; folded into this page rather than duplicated.
- `hermes-agent` issue **#129712** — the original partial-clone pack-explosion
  issue `git_pack_tidy.py` was written for.
- [[lsp-gateway-cgroup-footprint]] — the gateway cgroup page; this page is
  the pack-dentangle detail behind its partial-clone root-cause section.
- [[Homelab/10-Services/Gateway/managed-worker-cgroup-isolation|Managed Worker
  Cgroup Isolation]] — the sibling cgroup-isolation page (it lives under
  `Gateway/`, not under `Services/`; the full path is required for the vault
  link to resolve).
- **Not** the LSP cgroup-scope defect (`8d8d106e06` / `c73ac90dfb`) and **not**
  the worker-persistence latch (`t_fbfadef3`). Do not conflate.

### Reporting status to Telegram

Operational status for the Hermes fleet is posted to the **WA Services**
supergroup (`-1004452024623`), on the topic that matches the card's subject.
Per `~/.hermes/AGENTS.md` and the `telegram-topic-routing` skill, a card
comment may carry an explicit `Telegram routing: post to topic NNN` line, which
wins over title-keyword matching. The `homelab` board's keyword routing maps
`docker`/`swarm` → 3214 and `obsidian` → 3215; the gateway/cgroup topics are
selected by explicit routing on the card. **The Librarian profile is silent on
Telegram** — status for a librarian card goes in the kanban card comment, not
to a Telegram topic.
