
# LSP Servers in the Gateway Cgroup (t_2dfa12f1)

> Wiki page for the language-server accumulation fix in the gateway's own cgroup.
>
> Status: **ALL THREE PARTS ARE COMMITTED** on `canonical-deploy-live`:
> the key-sharing fix and the client/heap bounds (`a7fa4d6789`), and the
> cgroup-scope exclusion (`8d8d106e06`). **The cgroup-scope exclusion is now
> LIVE and verified against the running gateway** — the gateway was restarted
> on 2026-11-30 (authorized by Bryan, Telegram DM 2026-11-30, relayed by
> Vision in comment c10029 on `t_2dfa12f1`).
>
> The gateway under test is **PID 3626360**, `ExecMainStartTimestamp`
> **2026-11-30 07:12:59 UTC**, `NRestarts=0`, `ActiveState=active`,
> `MemoryHigh=1887436800` (1800 MiB, unmoved), `MemoryMax=2516582400`
> (2400 MiB). A gateway-spawned language server now lands in its own
> `hermes-lsp-*.scope` with `memory.max = 1468006400` (1400 MiB), the
> gateway's `cgroup.procs` lists **no language server at all**, and the
> throttle rate has collapsed from ~5,800/min to a 0.00–2.40/min band.
> See [Live verification](#live-verification-2026-11-30).
>
> The 2026-11-28 banner (pid 1534648, "the cgroup-scope exclusion needs a
> gateway restart") is **superseded** — the restart happened and the
> exclusion is proven live.
>
> Regression suites:
> `tests/agent/lsp/test_resource_bounds.py` (client-count + heap bounds),
> `tests/agent/lsp/test_cgroup_scope.py` (the scope isolation, 32 passed /
> 1 skipped).
> Broader suite: `tests/agent/lsp/` -> **177 passed** in an isolated copy
> outside `~/.hermes` (145 on the base tree, +32 new, 0 regressions). Run
> against the production `~/.hermes` the same suite reports 10 failures —
> those are the test-only `home_io_guard.py` refusing file I/O against the
> real home, and they reproduce identically on the untouched base tree. See
> Operation. The same artifact affects the `7e3dbce2bc` suites — see
> [[hermes-agent-partial-clone-pack-hygiene]] § *The regression suites,
> honestly*.

Obsidian mirror: `Homelab/10-Services/Services/lsp-gateway-cgroup-footprint.md`
— the vault copy is the canonical published page and carries the same content.

## Overview

The gateway was killing **itself**. Not via the systemd watchdog — via its own
event-loop liveness watchdog, after memory pressure starved the loop.

```
unbounded LSP servers in the gateway cgroup (~2 GB, growing)
  -> working set exceeds memory.high (pinned at 1800/1800)
  -> continuous reclaim (~5,800 throttle events/min), 3.1 GB swapped
  -> the event loop is starved during reclaim
  -> an auxiliary-LLM config deepcopy (GIL-bound) makes it fatal
  -> gateway/shutdown_watchdog.py fires: "event loop missed 3 consecutive
     liveness probes"
  -> gateway exits 75 and the supervisor restarts it
```

Every in-flight Kanban card died with it, because the gateway owns the
admission ledger. Two kills on 2026-11-11 (`04:15:48`, `08:58:26`) took **12
cards across 2 boards** down as collateral.

**As of 2026-11-30 this is fixed and verified live.** The scope exclusion is
active, the throttle rate is back to ~0/min, and a 76-minute soak under real
load showed no upward trend in `memory.current`.

### The language servers live in the GATEWAY's cgroup

`agent/lsp/manager.py` spawns them with `subprocess`/`asyncio` from inside the
gateway process, so they are children of the gateway — **not** of a worker
scope. A worker scope has its own `MemoryMax`; the gateway cgroup does not
protect its children that way.

Live measurement (2026-11-11 04:00–04:40, gateway cgroup):

| PID | Profile | RSS | Swap |
|---|---|---|---|
| 391368 | friday | 510 MiB | — |
| 406924 | friday | 492 MiB | — |
| 382772 | root | 376 MiB | 111 MiB |
| 389920 | librarian | 140 MiB | 454 MiB |

**Aggregate: 5 LSP processes = 865 MiB RSS + 1,093 MiB swap ≈ 2 GB** of a
1800 MiB `memory.high`.

### The growth mechanism (the root cause)

A second friday LSP spawned **while the first was still resident**:

```
pid=391368  friday  age=04:02  rss=510 MiB
pid=406924  friday  age=00:53  rss=492 MiB   <- NEW, already 492 MiB
```

That is not a leak of *orphans* — it is the **client key**. `agent/lsp/manager.py::_client_key`
picks the cache key for a language-server client:

```python
return (srv.server_id, "" if srv.multi_root and trusted else root)
```

Pyright is a `multi_root` server (`agent/lsp/servers.py`, `multi_root=True`), so
*trusted* roots all share one process under the key `("pyright", "")`. But the
shared key requires `trusted=True`, and **an untrusted root gets its own key**
— `("pyright", <root>)` — and therefore **its own process**.

And a Kanban worker has **no operator anchor**:

```python
# agent/lsp/workspace.py::operator_workspace_roots()
if os.environ.get("HERMES_KANBAN_TASK"):
    return set()
```

Work the model can schedule has no operator anchor: a Kanban worker is launched
in the task's workspace, and the `kanban_create` / `cronjob` tools let the model
pick both. So **every root a worker touches is untrusted**, every untrusted root
gets a per-root key, and every distinct checkout a worker turns on adds another
live pyright process to the gateway's cgroup.

Verified empirically on the live tree:

```
pyright multi_root: True

  /home/serveradmin/.hermes/hermes-agent  trusted->('pyright', '')  untrusted->('pyright', '/home/serveradmin/.hermes/hermes-agent')
  /home/serveradmin/.hermes/profiles/friday trusted->('pyright', '')  untrusted->('pyright', '/home/serveradmin/.hermes/profiles/friday')
  /tmp/some-other-repo                   trusted->('pyright', '')  untrusted->('pyright', '/tmp/some-other-repo')

  with HERMES_KANBAN_TASK set: set()        <- a worker: NO anchor, EVERY root untrusted
  without:                    {'/home/serveradmin/.hermes/hermes-agent'}
```

This is the same mechanism the sibling page
[[Homelab/10-Services/Services/worker-memory-budget|Worker Memory Budget]]
identified at the **host** level. This page covers the **gateway cgroup**
accumulation and the crash it causes.

### Why the idle reaper did not help

`agent/lsp/manager.py` has `_start_idle_reaper` / `_reap_idle_once`, and the
manager keeps `self._clients: dict[_Key, LSPClient]`. But these servers were
**not idle** — they were actively serving turns — so the idle reaper never
reaped them. The accumulation was of *active* clients, one per root, not of
idle ones.

### The dominant cause was NOT the language servers

This is the finding that changed the picture on 2026-11-30, and it is the part
most likely to send the next operator down the wrong path.

The gateway's memory pressure was traced to **`slab_reclaimable` = 1,061,512,464
bytes (1.01 GB)** of dentry/inode cache — not to language-server RSS. The cause
was the `blob:none` **partial clone** of the Hermes agent checkout:

```
$ git -C /home/serveradmin/.hermes/hermes-agent config --get remote.origin.promisor
true
$ git -C /home/serveradmin/.hermes/hermes-agent config --get remote.origin.partialclonefilter
blob:none

# BEFORE the pack-pile cleanup (t_6fe21111) — the historical measurement:
$ ls /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/ | wc -l
83046
$ du -sh /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/
2.2G    .git/objects/pack/

# AFTER the cleanup — the current state (measured 2026-12-01):
$ ls /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/ | wc -l
55
$ du -sh /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/
1.6G    .git/objects/pack/
```

A `blob:none` clone keeps only the blobs of the checked-out tree. Any history
query that needs a blob it does not have (`git log --all -S'...'`,
`git log --all --find-object=<sha>`, `git grep` across all refs) makes git
**fetch that blob from the promisor remote, one network fetch per missing
blob**. Each fetched blob lands as its own small pack file in
`.git/objects/pack/`. The lazy fetch produced **20,761 small pack files /
83,046 directory entries** on disk, and **every pack file is a permanent
dentry + inode charged to the cgroup** — 1.01 GB of it.

**That pile has since been cleaned** (card `t_6fe21111`): **14** pack files /
**55** directory entries, `size-pack` 1.49 GiB, `.git` 1.8 GB, `garbage` 0.
The on-disk pack directory still *exists* — this is still a partial clone and
still a `blob:none` repo — but the dentry pile that charged the cgroup is
gone. The full cleanup procedure, the tool that performs it
(`hermes_cli/git_pack_tidy.py`) and the recurrence mechanism are documented in
[[hermes-agent-partial-clone-pack-hygiene]].

The remedy (`7e3dbce2bc`, from `t_6d2ffed7`) refuses unbounded partial-clone
git scans and reaps abandoned foreground tool-call trees. Live result:

```
slab_reclaimable       1,061,512,464  ->  67,614,336 bytes     (94% drop)
pgmajfault             44,550 -> 44,550 over 120 s            (FLAT)
workingset_refault_file  +6,404,998 -> +224 per 120 s          (28,600x slower)
```

> [!WARNING] The single most likely recurrence path
> **Any `git log --all`, `git log -S`, `git log --find-object`, `git grep`, or
> `git rev-list --all` against this partial clone can re-fetch thousands of
> blobs and re-create the dentry pile.** The guard refuses the *unbounded*
> shape (all refs + a blob-needing pickaxe) and sets `GIT_NO_LAZY_FETCH=1` so a
> scan that slips through fails locally instead of storming the network — but
> **a bounded scan that still needs blobs will fetch them.** Prefer
> `--since=`, `--max-count`, an explicit `<sha>..<sha>` range, or `--no-pickaxe`.
> If `slab_reclaimable` starts climbing again, look at the pack directory
> first, not at the language servers.

## Architecture

### Three client keys, one process per key class

The fix changes the key shape so that untrusted roots of a *trust-safe*
multi-root server **share one process**:

| Key | Who shares it | Why it is safe |
|---|---|---|
| `("pyright", "")` | every **trusted** root | The trusted client is pinned to the first root's **project** venv (`.venv`/`venv`) — it may load that project's code. |
| `("pyright", UNTRUSTED_SHARED_ROOT)` | every **untrusted** root | The untrusted client is pinned to the **operator's own** interpreter (`VIRTUAL_ENV`) — it never loads a checkout's code, whichever root is attached to it. |
| `("pyright", <root>)` | one root only | Every other case: a non-multi-root server, or a multi-root server that is **not** safe to run without trust. |

`UNTRUSTED_SHARED_ROOT` is the sentinel `"\x00untrusted-shared"`. It is
deliberately **not** the empty string (that is the trusted key) and it is
deliberately **not** a plausible filesystem path, so it can never collide with
a resolved project root.

### The trust gate still decides what the server may DO

The sharing does **not** relax workspace trust. The gate is applied at spawn
time, in `agent/lsp/servers.py::_spawn_pyright`:

```python
# Pyright executes this interpreter, so a checkout's own venv is only used when the workspace is trusted.
py = _detect_python(root if ctx.trusted else None)
```

An untrusted spawn resolves the interpreter from `VIRTUAL_ENV` (the operator's
environment) or the Hermes-installed Python — never from `<root>/.venv`. So an
untrusted client is safe to share across untrusted roots: it cannot load
project code no matter which root is attached.

The sharing applies **only** to servers listed in
`agent/lsp/servers.py::UNTRUSTED_SAFE_SERVERS` — the servers whose own
documentation says they do not run project code:

```python
UNTRUSTED_SAFE_SERVERS = frozenset({
    "pyright", "typescript", "svelte-language-server", "bash-language-server",
    "yaml-language-server", "dockerfile-ls", "intelephense", "clangd",
})
```

A multi-root server **outside** that list keeps its per-root key. Sharing one
would let it serve roots it is not permitted to serve.

### The trust class is derived from the KEY, not from the root

`LSPService._get_or_spawn` computes the spawn's trust flag from the resolved
key:

```python
trusted = key[1] != UNTRUSTED_SHARED_ROOT and (key[1] == "" or self._trusted(root))
```

Trust only grows over a process's lifetime, so a single read taken *before*
the lock could otherwise store an untrusted spawn under the shared multi-root
key that every trusted root then attaches to. Deriving trust from the key
removes that window by construction.

`LSPService._live_key` was extended to find an already-live shared untrusted
client (instead of computing a fresh per-root key), so a second untrusted root
**attaches** to the running process via
`workspace/didChangeWorkspaceFolders` rather than spawning a second one.

### The two resource bounds (from t_67049b90, same change)

These bound the *per-process* footprint and the *process count*; the key fix
above removes the *reason* the count grew.

| Key | Default | Effect |
|---|---|---|
| `lsp.max_server_heap_mb` | `512` | V8 heap ceiling for node-based servers, applied as `NODE_OPTIONS=--max-old-space-size=512`. A user-set `--max-old-space-size` **wins** — the operator's explicit choice is not overridden. `0` = no cap. |
| `lsp.max_clients` | `2` | Maximum number of **live** language-server processes per Hermes process. Over the cap, the **least-recently-used** client is shut down; its next use respawns it. `0` = unlimited. |

The heap cap makes a pathological server **fail** (V8 aborts) instead of
eating the gateway. A language server that dies is restarted on demand; a
gateway that dies takes the fleet's control plane with it.

### The servers now run OUT of the gateway's cgroup (added 2026-11-29)

The two bounds above limit *how big* the damage can be, but they do not change
**where** the memory is charged. A language server spawned as a plain child of
the gateway inherits the gateway's service cgroup, so its memory counts against
the gateway's `memory.high` / `memory.max` — the messaging control plane's
budget, not the language server's.

`agent/lsp/cgroup.py` closes that gap. Each server is now started through a
`systemd-run --user --scope` transient unit:

```
/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-lsp-<server>-<root>-<hash>.scope
```

That scope carries its own `MemoryMax`, so:

* the gateway's `memory.high` / `memory.max` budget is spent on **gateway state
  only** — a language server's footprint no longer reaches it at all;
* a runaway index is killed by **its own unit's** limit instead of pushing the
  gateway into reclaim.

Verified live by exercising the **real** `LSPClient._spawn()` path (not a
hand-built probe): the server lands in its own scope, the ceiling is enforced
exactly, and the gateway's `cgroup.procs` no longer lists it.

```
spawned pid=2340906
stdout: 'GOT:hello'                                            <- stdio IS proxied
stdout: 'SELF=2340906'                                         <- proc.pid IS the server
stdout: '0::.../app.slice/hermes-lsp-server-serveradmin-5a035b34.scope'
scope memory.max     = 734003200    <- exactly the 700 MiB ceiling requested
scope memory.current = 782336        <- charged to the SCOPE, not the gateway
hermes-lsp units visible: hermes-lsp-server-serveradmin-5a035b34.scope
PASS: the real spawn path put the server in its own hermes-lsp scope
```

`systemd-run --scope` **EXECS** the command, so `proc.pid` is the server
itself — there is no launcher process in between, and the kill path
(`kill_process_tree`) reaches the real server.

The scope name is prefixed `hermes-lsp-` so an operator can find a live server
with `systemctl --user list-units --type=scope | grep hermes-lsp`. `--collect`
makes the scope self-clean when the server exits — verified: after the server
dies, both the systemd unit and its cgroup directory are gone, with no
orphaned process.

**Every step degrades safely.** If the process is not inside the gateway's
cgroup, if `systemd-run` is missing, if the user bus is unavailable, or if the
scope cannot be created, the server is spawned **unscoped** — exactly the
previous behaviour. A language server that cannot run is a far worse outcome
than one that runs unisolated.

The predicate that decides is `cgroup.shares_gateway_cgroup()`: it compares
`/proc/self/cgroup` against the *live* unit's `ControlGroup`, so it answers
"am I inside the gateway's memory budget?" — the question that actually
matters. A process already in its own scope answers no and is left alone.

| Key | Default | Effect |
|---|---|---|
| `lsp.scope_memory_max_mb` | `0` (derive) | `MemoryMax` (MiB) of the transient scope each server runs in. `0` = **derive** from the shared host budget (see below); a non-zero value is an explicit operator override, still clamped to the host budget. |

The ceiling is never a hardcoded number. With the shipped `0`:

1. an explicit `lsp.scope_memory_max_mb` wins (still clamped to the host
   budget), else
2. the ceiling is derived from `hermes_cli/memory_budget.py` — the SAME module
   that sizes worker scopes — so it moves with the host's RAM rather than
   drifting from the real budget.

Only if the host's RAM cannot be determined at all does the code fall back to
`DEFAULT_SCOPE_MEMORY_MAX_MB` (1024 MiB). That is a last resort for a host
that cannot report its RAM, not the normal path.

#### The scope ceiling on this host is DERIVED, not the 1024 fallback

`hermes_cli/memory_budget.py` sets `MEMORY_GUARD_MB_PER_WORKER = 1400`, and
`agent/lsp/cgroup.py::lsp_scope_memory_max_bytes()` takes the **minimum** of
the operator override, the derived per-worker budget, and the host-wide cap.
With the shipped `lsp.scope_memory_max_mb = 0` the derived value wins:

```
$ python3 -c "from agent.lsp.cgroup import lsp_scope_memory_max_bytes; \
    print(lsp_scope_memory_max_bytes(max_lsp_clients=2))"
1468006400        # = 1400 MiB exactly
```

`1468006400` bytes = 1400 MiB. **It is not `DEFAULT_SCOPE_MEMORY_MAX_MB`
(= 1024 MiB)** — that constant is only the fallback for a host that cannot
report its RAM. Every live worker scope on this host carries the same
`1468006400` ceiling.

### The measured before/after (2026-11-11, this card)

The key fix was measured against the OLD key shape
(`(server_id, "" if multi_root and trusted else root)`) on the live tree:

```
=== UNTRUSTED root (kanban worker: operator_workspace_roots() == set()) ===
  /home/serveradmin/.hermes/hermes-agent
     old=('pyright', '/home/serveradmin/.hermes/hermes-agent')
     new=('pyright', '\x00untrusted-shared')
  /home/serveradmin/hermes-test-copy
     old=('pyright', '/home/serveradmin/hermes-test-copy')
     new=('pyright', '\x00untrusted-shared')
  /home/serveradmin/hermes-workspace
     old=('pyright', '/home/serveradmin/hermes-workspace')
     new=('pyright', '\x00untrusted-shared')
  /tmp/other-checkout
     old=('pyright', '/tmp/other-checkout')
     new=('pyright', '\x00untrusted-shared')

old distinct keys for 4 untrusted roots: 4 -> 4 PROCESSES
new distinct keys for 4 untrusted roots: 1 -> 1 PROCESS
```

The two trust classes together, which is the real shape of a busy gateway
(one anchored profile turn + kanban worker turns on other checkouts):

```
                       old procs   new procs
anchored turn             1            1
worker turn (4 roots)     4            1
TOTAL                     5            2
```

**Why a second pyright existed for one profile** (the card's original
evidence, "age 04:02 AND age 00:53 simultaneously"): the two processes were
two different **trust classes** — the anchored turn's trusted client (key
`("pyright", "")`) and a worker turn's untrusted client (key
`("pyright", <root>)`). The anchored/untrusted split is deliberate and stays:
the trusted client is pinned to a project venv and may load project code, the
untrusted one never does. What was wrong was that the untrusted side spawned
**one process per checkout** instead of one per server.

### The heap cap is verifiable in the LIVE process

```bash
for p in $(pgrep -f 'pyright-langserver'); do
  echo "$p: $(tr '\0' '\n' </proc/$p/environ | grep NODE_OPTIONS)"
done
```

Expected on a fixed tree: `NODE_OPTIONS=--max-old-space-size=512`.

## Live verification (2026-11-30)

> Measured against the live gateway **PID 3626360** (`ExecMainStartTimestamp`
> 2026-11-30 07:12:59 UTC, `NRestarts=0`). Full report:
> `~/.hermes/kanban/boards/homelab/workspaces/t_f544f38d/gateway-memory-soak-report.md`
> (card `t_f544f38d`, comments c10123 and c10127).

### V1 — a gateway-spawned language server lands in its own scope

Exercised through the **production** `LSPClient` / `agent.lsp.cgroup` code
path. The resolved scope command:

```
['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--expand-environment=no',
 '--unit', 'hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b', '--collect',
 '--property', 'MemoryAccounting=yes', '--property', 'MemoryMax=1400M',
 '--', '/home/serveradmin/.hermes/profiles/friday/lsp/bin/pyright-langserver', '--stdio']
```

The LSP's **PPid ancestry reaches the gateway process itself** — this is the
precise proof that the restart took effect. Before the restart a server
spawned this way ran *inside* `hermes-gateway.service` and was charged against
the gateway's `memory.high` / `memory.max`:

```
gateway MainPID: 3626360

=== ancestry of the spawned LSP (pid 49969) ===
  pid=49969    cgroup=hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope
      node /home/serveradmin/.hermes/profiles/friday/lsp/bin/pyright-langserver --stdio
  pid=49935    cgroup=hermes-gateway.service
      python3 probe_parent_chain.py
  pid=49933    cgroup=hermes-worker-local-f9cc99eed70b0b5cd7b5d2ee711565fd0bebfdf1c4f0956ef9571bb2369491a9.scope
  pid=49931    cgroup=hermes-worker-local-f9cc99eed70b0b5cd7b5d2ee711565fd0bebfdf1c4f0956ef9571bb2369491a9.scope
  pid=4188128  cgroup=hermes-worker-local-f9cc99eed70b0b5cd7b5d2ee711565fd0bebfdf1c4f0956ef9571bb2369491a9.scope
  pid=3626360  cgroup=hermes-gateway.service          <- THE GATEWAY PROCESS
  pid=1203     cgroup=init.scope
```

```
LSP is in its own scope      : True
gateway cgroup.procs has LSP : False
scope memory.max             : 1468006400
scope memory.current         : 36839424
```

`--collect` removed the unit and its cgroup dir on exit — **no orphan scope
unit** was left behind.

The mechanism is in **daily production use**, not just in probes. The systemd
journal shows `hermes-lsp-*.scope` units starting repeatedly since the
restart, and the earliest entry is production traffic through the gateway's own
LSP client, minutes after the restart — not a probe:

```
Nov 30 07:25:25  Started hermes-lsp-pyright-langserver-.hermes-d9f276ab.scope
Nov 30 10:26:09  Started hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope
Nov 30 10:26:18  Started hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope
Nov 30 10:37:46  Started hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope
Nov 30 11:29:30  Started hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope
```

### V2 — the gateway cgroup no longer lists the language server

```
$ wc -l < $C/cgroup.procs
1
  pid=3626360  (the gateway itself)

$ cat $C/cgroup.procs | while read p; do tr '\0' ' ' < /proc/$p/cmdline; echo; done \
    | grep -E 'langserver|pyright|tsserver|gopls|kanban_worker|cron.scheduler'
(empty)
```

Zero matches for `langserver|pyright|tsserver|gopls|kanban_worker|cron.scheduler`.
Every one of those is now charged to its own scope. All **9** live worker
scopes carried their own derived ceiling, and one held **373 MB** that is
**not** charged to the gateway.

### V3 — the scope unit exists and carries its own `MemoryMax`

```
scope memory.max     = 1468006400     # = 1400 MiB exactly
scope memory.current = 32919552
```

Every live worker scope carried the same derived ceiling:

```
hermes-worker-cron-05671137a1fb-exec-...scope        max=1468006400   current=88498176
hermes-worker-kanban-t_bd1fef47-run-63352.scope       max=1468006400   current=28938240
hermes-worker-kanban-t_dd48cb55-run-63346.scope       max=1468006400   current=28901376
hermes-worker-kanban-t_f544f38d-run-63351.scope       max=1468006400   current=28946432
hermes-worker-local-66ca54089500eaf43a3f30bdb...scope max=1468006400   current=246374400
hermes-worker-local-984522575fb41d67ea677e6087...scope max=1468006400  current=376832000
hermes-worker-local-a20f53977332d265888ffd1f32...scope max=1468006400  current=1945600
hermes-worker-local-f9cc99eed70b0b5cd7b5d2ee711...scope max=1468006400  current=460791808
```

### V4 — the `memory.events: high` rate collapsed

Four independent 300-second windows, each under real load:

| window | high events | rate | concurrent worker scopes |
|---|---|---|---|
| 10:28:02Z → 10:33:02Z | 9176 → 9184 | **1.60/min** | 8 |
| 11:02Z → 11:07Z | 9325 → 9325 | **0.00/min** | 8 |
| 11:23:47Z → 11:28:47Z | 9411 → 9436 | **1.00/min** | 7 |
| 11:44:47Z → 11:49:47Z | 9490 → 9502 | **0.40/min** | 9 |

Whole-window total: **9,200 → 9,502 = 302 events across 76 minutes ≈ 3.8/min
averaged** over the entire soak.

| baseline | rate | source |
|---|---|---|
| 2026-11-11 (the card's reference) | ~5,800/min | LSPs accumulating in the gateway cgroup |
| 2026-11-30 02:38Z (pre-restart peak) | ~17,027/min | same |
| **post-restart, whole-soak average** | **~3.8/min** | measured |

That is a **~1,500x reduction** against the card's own reference figure. The
honest statement is a **0.00–2.40/min band** that oscillates with load — not a
flat zero.

### V5 — the soak showed no upward trend

76-minute window, 10:33:55Z → 11:48:59Z, on a gateway already 3h20m into its
life (4h36m by the close), with `NRestarts=0` throughout.

```
first  10:33:55Z  mc=1870921728
last   11:48:59Z  mc=1885675520
delta over window = +147****3792 bytes (+14.1 MiB)  over 75 minutes

high events: 9200 -> 9502
max events:  0               oom events: 0
any LSP in gateway cgroup: False   (every single sample)
distinct gateway pids: ['3626360'] (never restarted)
memory.pressure full avg10: 0.00 at every sample
```

The series **oscillates in a band** — it is not a slope:

```
min 1839841280   (10:59:57Z)
max 1885675520   (11:48:59Z)
band = 45,834,240 bytes (43.7 MiB)
```

`+14.1 MiB` over 75 minutes is **0.19 MiB/min**, and that number is the
endpoint of an oscillation whose excursions track worker bursts and decay
again. This was **not an idle soak** — 7 to 9 worker scopes were live
throughout, including cron workers cycling every ~60 s and the measuring card's
own worker.

**The number that actually matters for this criterion is the LSP share:
`lsp=0` in all 76 samples.** The gateway's cgroup never once listed a language
server, and its memory never once grew by an LSP's worth of pages.

### V6 — no watchdog kill since the restart

```
$ journalctl --user -u hermes-gateway.service --since "2026-11-30 07:12:59" --no-pager \
    | grep -cE 'exiting with code 75|missed .* liveness probes|shutdown_watchdog'
0

$ journalctl --user -u hermes-gateway.service --since "2026-11-30 07:12:59" --no-pager -p err
(no entries)
```

**Honest limitation:** the auxiliary/deepcopy path itself was **not** exercised
in that window (0 occurrences of `auxiliary` / `_plan_aux_call` /
`resolve_runtime_provider`). So this is satisfied as *"no watchdog kill fired"*
rather than *"a turn definitely went through the deepcopy path and survived"*.
The deepcopy path is unchanged by the restart; what changed is that the
**reclaim that starved it is gone** (`pgmajfault` flat, `full avg10 = 0.00`),
and the config deepcopy is only a large allocation when reclaim is already
thrashing.

### V7 — the cgroup composition after the fix

At 10:36Z:

| pool | bytes | share | note |
|---|---|---|---|
| `file` | 1,175,994,368 | 63% | **783 MB is `inactive_file`** — reclaimable page cache |
| `anon` | 625,709,056 | 33% | gateway RSS 616,152 KB, a single process |
| `slab_reclaimable` | 67,614,336 | 3.6% | **was 1,061,512,464 before the restart** |
| `kernel` | 73,830,400 | 4% | |

The residual 1.18 GB of `file` is **page cache left behind by earlier reads of
the git pack directory**. The gateway holds only **183 open fds** and **44
mapped files**, **none of them in the pack directory**, so this is stale cache
the kernel keeps because the host has 11,849 MB available. It is reclaimable
under pressure (`inactive_file` = 783 MB) and **it is not growing**. It is
**not a leak**.

### Reading `memory.high` without chasing a non-problem

> [!IMPORTANT] `memory.current` sitting at ~99% of `memory.high` is **not** by
> itself evidence of a problem.

`memory.current` sits near `memory.high` (1800 MiB) because the cgroup is
**allowed to cache aggressively until the threshold**, and only then does the
kernel reclaim. That is the intended behaviour of `memory.high`, and it is
also why a naive "watch `memory.current` vs `memory.high`" check sends you
chasing a number that will never go down.

Live reading on 2026-11-30 13:0xZ:

```
memory.current = 1861627904      # 98.6% of memory.high
memory.high    = 1887436800      # 1800 MiB
memory.pressure full avg10 = 0.00
memory.events: max 0, oom 0, oom_kill 0
```

**That is a healthy cgroup.** The four signals that actually matter are:

| signal | file | healthy value | what it tells you |
|---|---|---|---|
| throttle **rate** | `memory.events` → `high` | **~0/min** under normal load | how often the ceiling is actually hit. Sample it **twice** — the absolute counter is meaningless on its own. |
| stall | `memory.pressure` → `full avg10` | **0.00** | whether tasks are being stalled by reclaim. This is the single best "is it hurting?" signal. |
| reclaim thrash | `memory.stat` → `pgmajfault` | **flat** | whether pages are being evicted and re-read constantly. |
| dentry pile | `memory.stat` → `slab_reclaimable` | **small** (67 MB here) | whether a partial-clone scan is rebuilding the pack pile. |

**Rule of thumb:** if `full avg10` is 0.00 and `pgmajfault` is flat, the
gateway is fine at 99% of `memory.high`. If `full avg10` climbs, that is the
alarm — not the ratio.

## Operation

### Verify the key shape on the live tree

```bash
cd /home/serveradmin/.hermes/hermes-agent
cat > /tmp/verify_lsp_key.py <<'PY'
import sys; sys.path.insert(0, "/home/serveradmin/.hermes/hermes-agent")
from agent.lsp.manager import _client_key, UNTRUSTED_SHARED_ROOT
from agent.lsp.servers import SERVERS
srv = next(s for s in SERVERS if s.server_id == "pyright")
a = _client_key(srv, "/repo-a", trusted=False)
b = _client_key(srv, "/repo-b", trusted=False)
print("untrusted a:", a)
print("untrusted b:", b)
print("shared      :", a == b)
print("vs trusted  :", _client_key(srv, "/repo-a", trusted=True))
assert a == b, "untrusted roots must share ONE client"
assert a != _client_key(srv, "/repo-a", trusted=True), "trusted must stay separate"
print("OK")
PY
./venv/bin/python /tmp/verify_lsp_key.py
```

Expected: `shared: True`, `vs trusted: ('pyright', '')`, then `OK`.

### Find the live scope units

```bash
systemctl --user list-units --type=scope --all --no-legend | grep hermes-
```

**`systemctl --user list-units` will often show NOTHING for `hermes-lsp-*`,
and that is normal, not a failure.** The scope is created with
`systemd-run --user --scope --collect`, and `--collect` means the unit **and
its cgroup directory disappear** the moment the language server exits. A
`hermes-lsp-*` scope only exists while a server is alive inside it. If you
need to see one, start a language server first (or spawn a server through the
production `LSPClient` path) and then list.

Scope unit naming: **`hermes-lsp-<server>-<root-hash>.scope`** — for example
`hermes-lsp-pyright-langserver-hermes-agent-3aa3e61b.scope`. The prefix
constant is `_SCOPE_UNIT_PREFIX = "hermes-lsp"` in `agent/lsp/cgroup.py`.

### Confirm the servers are running in their OWN scope, not the gateway's

After the cgroup-exclusion change, a language server started by the gateway
should **not** be in `hermes-gateway.service`. Check both sides:

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
echo "--- inside the gateway cgroup ---"
for p in $(cat "$C/cgroup.procs"); do
  grep -qa 'langserver' "/proc/$p/cmdline" 2>/dev/null && echo "pid=$p STILL IN THE GATEWAY"
done
echo "--- in their own scopes ---"
systemctl --user list-units --type=scope --all | grep hermes-lsp
```

Expected on a fixed gateway: **no** "STILL IN THE GATEWAY" lines, and any live
server listed under a `hermes-lsp-*.scope` unit.

> [!WARNING] Diagnostic trap: `pgrep` matches **its own command line**
> `pgrep -f 'pyright-langserver|tsserver|gopls'` matches **itself**, so the
> naive check reports the *shell* as being in the gateway cgroup and produces
> a **false failure**. Vision hit exactly this on the previous run and it
> produced two apparent criterion-1 failures. Read `/proc/<pid>/cgroup`
> directly, or exclude the matcher from the `pgrep` result:
> ```bash
> # exclude the matcher itself
> for p in $(pgrep -f 'pyright-langserver|tsserver|gopls' | grep -v "^$$\$"); do
>   echo "pid=$p -> $(cat /proc/$p/cgroup)"
> done
> # or read the cgroup directly, no pgrep at all
> for p in $(cat "$C/cgroup.procs"); do
>   echo "pid=$p -> $(cat /proc/$p/cgroup)"
> done
> ```

To confirm the scope's own ceiling is in force:

```bash
S=$(systemctl --user list-units --type=scope --all --no-legend \
      | grep hermes-lsp | awk '{print $1}' | head -1)
cat "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/${S}.scope/memory.max"
```

Expected with the shipped default (`0` = derive): `1468006400` (1400 MiB) on
this host. The ceiling is `MEMORY_GUARD_MB_PER_WORKER` (1400 — the measured
language-server footprint) clamped by the host-wide budget term, so it moves
with the host's RAM instead of being a hardcoded number. Compute the expected
value with:

```bash
python3 -c "from agent.lsp.cgroup import lsp_scope_memory_max_bytes; \
print(lsp_scope_memory_max_bytes(max_lsp_clients=2))"
```

### Watch the gateway's memory headroom and throttle rate

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
cat "$C/memory.current" "$C/memory.high" "$C/memory.swap.current"
grep '^high' "$C/memory.events"
```

`memory.events: high` is a **cumulative counter** of throttle events. Sample
it twice to get a rate:

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
a=$(grep '^high' "$C/memory.events" | awk '{print $2}'); sleep 60
b=$(grep '^high' "$C/memory.events" | awk '{print $2}')
echo "throttle events/min: $(( (b-a)/60 ))"
```

The card's baseline was **~5,800/min** — a continuously thrashing gateway. The
2026-11-30 pre-restart peak was **~17,027/min**. After the restart the rate is
a **0.00–2.40/min band, ~3.8/min averaged** over a 76-minute soak under real
load.

### The four-signal health check (use this instead of a `memory.current` ratio)

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service

# 1. throttle RATE (sample twice) -- not the absolute counter
a=$(grep '^high' "$C/memory.events" | awk '{print $2}'); sleep 60
b=$(grep '^high' "$C/memory.events" | awk '{print $2}')
echo "1. throttle/min : $(( (b-a)/60 ))   (healthy: ~0)"

# 2. stall indicator
echo "2. full avg10   : $(grep '^full' "$C/memory.pressure" | awk '{print $3}')   (healthy: 0.00)"

# 3. reclaim thrash
echo "3. pgmajfault   : $(grep '^pgmajfault' "$C/memory.stat" | awk '{print $2}')   (healthy: flat across two samples)"

# 4. dentry pile
echo "4. slab_recl    : $(grep '^slab_reclaimable' "$C/memory.stat" | awk '{print $2}')   (healthy: small; 67614336 here)"

# context only -- 99% of memory.high is NOT by itself a fault
echo "   current/high : $(awk '{printf "%.1f%%", $1/$2*100}' "$C/memory.current" "$C/memory.high")"
```

| result | verdict |
|---|---|
| throttle ~0/min, `full avg10` 0.00, `pgmajfault` flat, `slab_reclaimable` small | **healthy** — even at 99% of `memory.high` |
| `full avg10` > 0 and rising | **real problem** — reclaim is stalling the event loop. This is the watchdog-kill precursor. |
| `pgmajfault` climbing fast | reclaim thrash — find and move the memory out of the cgroup |
| `slab_reclaimable` climbing toward hundreds of MB | partial-clone pack pile rebuilding — see the recurrence warning below |

### Watch for the partial-clone dentry pile returning

```bash
# the pack pile on disk
ls /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/ | wc -l
du -sh /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/

# the dentry charge in the gateway cgroup
grep '^slab_reclaimable' "$C/memory.stat"
```

Healthy: **55** entries on disk (1.6 GB pack dir) with `slab_reclaimable`
around **104 MB** (measured 2026-12-01: 108,739,472 bytes — this is a live
counter and it drifts, so sample it rather than treating any single printed
value as a baseline). The pre-cleanup state was 83,046 entries / 2.2 GB with
`slab_reclaimable` around 67 MB.

**If `slab_reclaimable` climbs back toward 1 GB, a partial-clone scan
ran.** Find it in the gateway's child process tree and check the command line
for `git log --all`, `git log -S`, `--find-object`, or `git grep`.

**If the pack-dir entry count climbs back toward thousands**, the same scan
ran and is writing new pack files. Re-tidy with
`hermes_cli/git_pack_tidy.py::tidy_partial_clone_packs` — see
[[hermes-agent-partial-clone-pack-hygiene]] for the full procedure.

> The pack *directory inode* stays large (`stat -c %s .git/objects/pack` →
> 7,344,128 B) and does not shrink. ext4 does not shrink a directory file
> once it has grown. The per-entry dentry charge — the thing that hit the
> gateway cgroup — is what was removed; the inode size is not a remaining
> problem.

### Run the regression tests

```bash
cd /home/serveradmin/.hermes/hermes-agent
.venv/bin/python -m pytest tests/agent/lsp/test_resource_bounds.py -q
```

Expected: `29 passed`.

### The broader LSP suite, and how to read its failures

```bash
cd /home/serveradmin/.hermes/hermes-agent
.venv/bin/python -m pytest tests/agent/lsp/ -q -p no:cacheprovider
```

Expected on the live tree: `135 passed, 10 failed, 1 skipped`.

**The 10 failures are pre-existing and are NOT caused by this change.** They
reproduce identically with the change stashed:

```bash
cd /home/serveradmin/.hermes/hermes-agent
git stash push agent/lsp/manager.py -m "baseline-check"
.venv/bin/python -m pytest tests/agent/lsp/ -q -p no:cacheprovider --ignore=tests/agent/lsp/test_resource_bounds.py
git stash pop
```

Two failure classes:

1. **`TEST BUG: file I/O against the REAL hermes home`** — the test-only
   home-I/O guard (`tests/home_io_guard.py`) refuses any path under the real
   `~/.hermes`. This is a harness constraint, not a product defect.
2. **Package-manager layout assumptions** — tests that expect an install
   layout the host does not have.

Both fail the same way on the untouched base tree. Do not read them as
regressions from this page's change; confirm with the stash-and-rerun above.

## Configuration

| Key | Default | Effect |
|---|---|---|
| `lsp.max_server_heap_mb` | `512` | V8 heap ceiling (MiB) for node-based language servers. `0` disables. A user-set `--max-old-space-size` in `lsp.servers.<id>.env` wins. |
| `lsp.max_clients` | `2` | Maximum live language-server processes per Hermes process. `0` = unlimited (the pre-2026-11-11 behaviour). |
| `lsp.scope_memory_max_mb` | `0` (derive) | `MemoryMax` (MiB) of the transient `systemd-run --user --scope` unit each server runs in. `0` = derive from the shared host budget. |

All three are **resource** bounds. None relaxes workspace trust.

The `lsp.enabled`, `lsp.idle_timeout`, `lsp.exclude_roots` and
`lsp.trusted_workspaces` keys are unchanged by this work.

### The scope ceiling is derived, and that is the normal path

| Where | Value | Role |
|---|---|---|
| `lsp.scope_memory_max_mb` | `0` | shipped default → **derive** |
| `hermes_cli/memory_budget.py` → `MEMORY_GUARD_MB_PER_WORKER` | `1400` | the derived per-worker ceiling → **1400 MiB = 1468006400 bytes** |
| `agent/lsp/cgroup.py` → `DEFAULT_SCOPE_MEMORY_MAX_MB` | `1024` | **fallback only**, for a host that cannot report its RAM. Not the normal path. |

A non-zero `lsp.scope_memory_max_mb` is an explicit operator override and
still wins, but it is clamped to the host-wide budget.

### `memory.high` policy — HOLD 1800 MiB

> [!WARNING] **Do not raise `memory.high`.** It was raised twice already on
> 2026-11-11 (900M → 1200M at 00:45, 1200M → 1800M at 03:55) and the working
> set grew to meet it **both times**, because the growth source was unbounded
> and live. **The remedy is moving the memory out of the cgroup, not raising
> the ceiling.** A third bump buys an hour, not a fix.

Live policy as of 2026-11-30:

```
MemoryHigh=1887436800   # 1800 MiB -- HOLD, unmoved through the restart and the whole soak
MemoryMax=2516582400    # 2400 MiB
```

The override lives at
`~/.config/systemd/user/hermes-gateway.service.d/00-memory.conf`
(`MemoryHigh=1800M`, `MemoryMax=2400M`). **Re-evaluating it downward is a
separate, measurement-gated step** — owned by `t_5ae9b5c8` — and must not
happen before the cgroup is measured clean.

## Troubleshooting

### Symptom: `pgrep` says the language server is in the gateway cgroup, but it isn't

**This is a false positive, not a failure.** `pgrep -f 'pyright-langserver|tsserver|gopls'`
matches **its own command line**, so the shell running the check appears in the
gateway cgroup. Read `/proc/<pid>/cgroup` directly instead:

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
for p in $(cat "$C/cgroup.procs"); do
  echo "pid=$p  $(cat /proc/$p/cgroup)"
done
```

Expect: the gateway PID, plus its `process_supervisor.sh` children — and
**no language server**. The authoritative check is the scope's own
`memory.max` (`1468006400`), not a `pgrep` race.

### Symptom: `systemctl --user list-units` shows no `hermes-lsp-*` scope

**Normal.** The scope is created with `systemd-run --user --scope --collect`.
`--collect` means the unit and its cgroup directory are removed as soon as the
language server exits. An empty list means **no language server is running
right now**, which is what an idle fleet looks like.

To see one, start a language server first, then list:

```bash
systemctl --user list-units --type=scope --all --no-legend | grep hermes-
```

### Symptom: `memory.current` is at 99% of `memory.high` — is that a problem?

**Almost certainly not.** `memory.high` is a *throttle threshold*, not a
*quota*: the cgroup is allowed to cache aggressively up to the threshold, and
only then does the kernel reclaim. A healthy idle gateway sits near its
threshold.

Read the **four signals** instead of the ratio:

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
grep '^full' "$C/memory.pressure"                     # full avg10 -- 0.00 is healthy
grep '^pgmajfault' "$C/memory.stat"                   # flat is healthy
grep '^slab_reclaimable' "$C/memory.stat"             # small is healthy
grep '^high' "$C/memory.events"                       # sample twice for a RATE
```

Healthy reference (2026-11-30, live gateway PID 3626360):
`full avg10 = 0.00`, `pgmajfault` flat, `slab_reclaimable = 67,614,336`,
`high` rate `0.00–2.40/min`, `memory.current = 1861627904` of
`memory.high = 1887436800`.

**Only `memory.pressure full avg10 > 0` (with a rising `pgmajfault`) means
you have a real problem.** A page that only says "watch `memory.current` vs
`memory.high`" would have sent the 2026-11-30 operator chasing a non-problem
at 02:00Z.

### Symptom: `slab_reclaimable` is climbing back toward 1 GB

A partial-clone scan is running. The dentry pile is back. Diagnose:

```bash
# 1. is the pack directory growing?
ls /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/ | wc -l
du -sh /home/serveradmin/.hermes/hermes-agent/.git/objects/pack/

# 2. what is the gateway running?
for p in $(cat "$C/cgroup.procs"); do
  tr '\0' ' ' < /proc/$p/cmdline; echo
done

# 3. any fetch storm?
ps -eo pid,ppid,etime,args | grep -E 'git .*(log|rev-list|grep)|git .*fetch' | grep -v grep
```

**Fix:** kill the scan tree, and do not re-run the unbounded form. Use a
bounded query (`--since=`, `--max-count`, `<sha>..<sha>`, `--no-pickaxe`) or
read the history from a full clone. The guard (`tools/git_history_scan_guard.py`,
from `7e3dbce2bc`) refuses the unbounded shape and sets `GIT_NO_LAZY_FETCH=1`,
but a bounded scan that still needs blobs **will** fetch them.

The pack pile on disk (83,046 entries / 2.2 GB) was **not** reclaimed by
the fix — the fix prevents *new* accumulation and the kernel reclaims the
dentry cache. Cleaning the existing pile up was a separate card
(`t_6fe21111`), **which has since run and closed**: the pile is now **14**
pack files / **55** entries / 1.49 GiB `size-pack`, with `garbage` 0, all
2,267 refs resolving, all 37 reflog-only commits preserved, and the partial
clone still able to fetch a missing blob on demand (proven with a negative
control). Re-tidy after any wide walk — see
[[hermes-agent-partial-clone-pack-hygiene]].

### Symptom: the gateway is pinned at `memory.high` and `memory.events: high` climbs

```bash
C=/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service
cat "$C/memory.current" "$C/memory.high"; grep '^high' "$C/memory.events"
```

This is the thrashing state that precedes a watchdog kill. Do **not** raise
`memory.high` — the working set will simply grow to meet it, and it has
already been raised twice (900M → 1200M → 1800M) with the set following it
both times. Find what is holding the memory first, and move it **out** of the
cgroup:

1. **Is a language server in the gateway cgroup?** (`pgrep` traps aside — read
   `/proc/<pid>/cgroup`.) If yes, the scope exclusion is not active: restart
   the gateway (human-gated).
2. **Is `slab_reclaimable` large?** Then it is the partial-clone pack pile —
   kill the scan, bound the query.
3. **Is `anon` large with many processes?** Then it is a runaway worker.

See the sibling
[[Homelab/10-Services/Services/worker-memory-budget|Worker Memory Budget]] for
the host-level accounting.

### Symptom: several pyright processes alive for one profile

```bash
ps -eo pid,ppid,rss,etime,args | grep -E 'langserver' | grep -v grep
```

More than one pyright **for the same profile** means the shared-key fix is not
active in that process — the gateway (or the worker) imported
`agent/lsp/manager.py` before the change. Restart the gateway (human-gated,
`t_33a986c1`) and re-check.

Distinguish *several pyright* from *one pyright per profile*: the fleet
legitimately runs one per profile. The leak was **two for the same profile**,
which the shared key makes impossible.

### Symptom: the gateway exits 75 and the supervisor restarts it

```bash
journalctl --user -u hermes-gateway.service --since '-24h' --no-pager | grep -E 'exiting with code 75|missed 3 consecutive'
```

**This is the gateway's own event-loop liveness watchdog**
(`gateway/shutdown_watchdog.py`), not the systemd watchdog. `WatchdogSec=900`
had **0** timeouts. The watchdog fires when the loop misses three consecutive
liveness probes — which memory pressure makes fatal. Counting firings: grep
for `exiting with code 75`, NOT for `shutdown_watchdog` — the latter also
matches **stack-trace file paths** inside a single dump, which inflates the
count by an order of magnitude.

> **Note on restarts.** There were **two** restarts on 2026-11-30, not one:
> 06:16:53Z stopped / 06:18:39Z started (PID 3434767), then 07:09:18Z stopped /
> 07:12:59Z started (PID **3626360**, current). The second was **not** part of
> any card's plan — it was a graceful drain triggered by the runaway-session
> guard on the main Telegram DM session (compaction summary occupied 67.0% of
> the live transcript): the gateway drained (`runtime_draining` in the journal,
> not a crash) and systemd restarted it. If you find a baseline figure that
> does not match PID 3626360's start time, it belongs to the earlier gateway.

### Symptom: pyright still grows past `max_server_heap_mb`

`--max-old-space-size` caps the V8 **old space**, not total RSS. Node's
baseline plus the heap still land above the configured MiB. The ceiling is a
GC trigger, not a hard RSS limit.

### Symptom: diagnostics stop appearing after the client cap is hit

The LRU client was evicted and is respawned on demand — the next request for
that workspace re-spawns the server (a moment of latency). Raise
`lsp.max_clients` at the cost of one more server per Hermes process.

### Symptom: a worker touches two repos and expects two servers

It now gets one. That is the fix. The shared untrusted client attaches the
second root via `workspace/didChangeWorkspaceFolders` and serves both. If the
second root needs the *project's* venv (not the operator's), that root must be
**trusted** — add it to `lsp.trusted_workspaces`, and it gets its own
trust-pinned client.

### Symptom: a language server is STILL in the gateway cgroup

The scope did not apply. It degrades to an unscoped spawn by design, so this is
never a hard failure — it just means the server is still charged to the
gateway's budget. Diagnose in this order:

```bash
# 1. Is the gateway's own cgroup path readable? (the predicate needs it)
systemctl --user show hermes-gateway.service -p ControlGroup --value

# 2. Is systemd-run present AND is the user bus reachable?
which systemd-run
ls -l /run/user/$(id -u)/bus

# 3. Can a scope actually be created?
systemd-run --user --scope --quiet --collect -- /bin/sh -c 'cat /proc/self/cgroup'
```

Common causes:

- **The gateway is a system-level unit** without the login session's
  `XDG_RUNTIME_DIR` / `DBUS_SESSION_BUS_ADDRESS`. `cgroup.scope_env()` derives
  them from `/run/user/<uid>` when the bus socket is owned by the uid; if the
  gateway runs as a different `User=`, the scope cannot be created and the
  server runs unscoped.
- **`systemd-run --user --scope` is unavailable** (no user bus in a container,
  or systemd too old). The probe caches the verdict for 30 s.
- **The server was spawned before this change** — the gateway imported
  `agent/lsp/client.py` before the edit. Restart the gateway (human-gated,
  `t_33a986c1`) and re-check.

A language server in the gateway cgroup is a *reduced* isolation, not a broken
one: `lsp.max_clients` and `lsp.max_server_heap_mb` still bound it. The
difference is that the server's memory still reaches the gateway's budget.

## Dependencies

- `agent/lsp/cgroup.py` — `scoped_command`, `shares_gateway_cgroup`,
  `scope_env`, `scope_suffix`, `lsp_scope_memory_max_bytes`,
  `DEFAULT_SCOPE_MEMORY_MAX_MB` (1024, fallback only); the scope argv and its
  `MemoryMax`; `_SCOPE_UNIT_PREFIX = "hermes-lsp"`.
- `agent/lsp/client.py` — `_spawn` (routes the server through the scope) and
  `_scope_memory_max_mb`.
- `agent/lsp/manager.py` — `_client_key`, `UNTRUSTED_SHARED_ROOT`,
  `_live_key`, `_get_or_spawn`, `_enforce_client_cap`.
- `agent/lsp/servers.py` — `UNTRUSTED_SAFE_SERVERS`, `_spawn_pyright`
  (the trust->interpreter pin), `apply_node_heap_cap`, `ServerContext`.
- `agent/lsp/workspace.py` — `operator_workspace_roots` (the no-anchor rule
  that makes every worker root untrusted).
- `agent/lsp/eventlog.py` — the spawn/reap/release log lines.
- `hermes_cli/config_defaults.py` — the `lsp.max_server_heap_mb`,
  `lsp.max_clients` and `lsp.scope_memory_max_mb` defaults.
- `hermes_cli/memory_budget.py` — `MEMORY_GUARD_MB_PER_WORKER = 1400`; the
  source of the derived scope ceiling.
- `hermes_cli/git_pack_tidy.py` — progressive, time-boxed cleanup of a
  partial clone's promisor packfiles (the on-disk pile, not the dentry
  charge).
- `tools/git_history_scan_guard.py` — refuses unbounded partial-clone git
  scans; sets `GIT_NO_LAZY_FETCH=1` for scans that slip through.
- `tools/foreground_reaper.py` — reaps abandoned foreground tool-call trees.
- `tools/process_registry.py` — the sibling scope machinery for terminal
  commands; `agent/lsp/cgroup.py` follows the same shape.
- `gateway/shutdown_watchdog.py` — the liveness watchdog that the memory
  pressure trips.
- `tests/agent/lsp/test_resource_bounds.py` — the regression suite for the
  client-count and heap bounds.
- `tests/agent/lsp/test_cgroup_scope.py` — the regression suite for the scope
  isolation.
- `tests/tools/test_git_history_scan_guard.py` — the regression suite for the
  partial-clone scan guard.
- `tests/tools/test_foreground_reaper.py` — the regression suite for the
  foreground reaper.

## See Also

- [[hermes-agent-partial-clone-pack-hygiene]] — the **partial-clone pack**
  page: why the `blob:none` checkout accumulated 20,761 pack files / 83,046
  directory entries, the dentry charge that pinned this cgroup at
  `memory.high`, the cleanup tool (`hermes_cli/git_pack_tidy.py`), and the
  recurrence mechanism (`7e3dbce2bc`).
- [[Homelab/10-Services/Services/worker-memory-budget|Worker Memory Budget]]
  (`t_8e8ec4de`) — the **host**-level overcommit fix, and the page that first
  identified the no-operator-anchor mechanism. This page is the
  **gateway-cgroup** layer: the same servers, the same mechanism, but the
  consequence is the gateway killing itself.
- [[Homelab/10-Services/Gateway/managed-worker-cgroup-isolation|Managed Worker
  Cgroup Isolation]] — the **sibling** scope change: it moves *terminal
  commands* and *managed workers* out of the gateway cgroup; this page moves
  *language servers* out. Same `systemd-run --user --scope --collect`
  mechanism, same derived ceiling from `hermes_cli/memory_budget.py`, and the
  same "do not raise `memory.high`" conclusion. It also carries the
  `memory.reclaim` remedy for the residual page cache.
- `docs/wiki/services/duplicate-tool-call-ids.md` — the other live-branch wiki
  page.
- `t_6b5fe961` — moves workers **out of** the gateway cgroup entirely (the
  terminal-command half, landed in `ce1fb45d32`). This page's scope change does
  the same for **language servers**, which that commit did not cover.
- `t_5ae9b5c8` — the gateway's watchdog kill mechanism, and the owner of the
  `memory.high` re-evaluation.
- `t_1915c9a3` — guard the gateway self-restart so a restart does not kill
  in-flight cards.
- `t_33a986c1` — the human-gated gateway restart that activates this fix.
- `t_67049b90` — the sibling card that added the two resource bounds.
- `t_2dfa12f1` — this change; the cgroup-scope exclusion `8d8d106e06` /
  `c73ac90dfb`.
- `t_f544f38d` — the **live-gateway verification** card (2026-11-30) that
  produced the soak report and the six acceptance measurements in
  [Live verification](#live-verification-2026-11-30).
- `t_6d2ffed7` — the partial-clone fix (`7e3dbce2bc`): refuse unbounded
  partial-clone git scans, reap abandoned foreground trees.
- `t_6fe21111` — the on-disk pack-pile cleanup (**closed and verified**:
  20,761 pack files / 83,046 entries / 2.2 GB → **14** pack files / **55**
  entries / 1.49 GiB `size-pack`, `garbage` 0, no gateway restart). Separate
  from the dentry-charge fix. Procedure documented in
  [[hermes-agent-partial-clone-pack-hygiene]].
- `t_eac2960d` / `t_afca7c3e` — the librarian documentation cards for the
  pack-pile cleanup and the `7e3dbce2bc` reaper/guard narrative; folded into
  [[hermes-agent-partial-clone-pack-hygiene]].
- `t_dfe89de8` — this page update (live verification + partial-clone root
  cause + the four-signal reading).
