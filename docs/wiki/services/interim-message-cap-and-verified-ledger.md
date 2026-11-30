# Interim-Message Cap and Verified-Ledger Anti-Re-Fetch (t_646d425b)

> Wiki page for the interim-message cap and the verified-ledger anti-re-fetch guard.
>
> Status: **COMMITTED, PENDING DEPLOY.** The two modules the orphan patch
> imported were written from scratch and the call sites re-integrated. The
> working tree is the deployed code, but a running gateway keeps the OLD code
> in memory — this page's feature is **not live** until the branch is merged to
> the canonical-deploy branch AND the gateway restarts. Compare the gateway's
> process start time against the commit time before claiming it is deployed.
>
> **Deploy state as of 2026-11-30:** commit `f6fac8bc7a` landed 2026-11-29
> 16:26 UTC. The gateway (PID 3626360) started 2026-11-30 07:12:59 UTC —
> *after* the commit — so the feature **is live**. Dispatcher ticks since
> then report `crashed=0`.

## Overview

Two independent features, one orphan patch.

### The incident: a half-applied patch and a fleet-wide outage

On 2026-11-29 the deployed agent core (`/home/serveradmin/.hermes/hermes-agent`)
carried an **uncommitted** patch to `agent/agent_init.py` and
`agent/tool_executor.py`, applied in place at 13:27:40 UTC. `git log` showed no
HEAD move since 2026-11-28 17:08 and the reflog showed no checkout or pull, so
nothing in git produced that diff.

The patch imported two modules that **were never written**:

```python
from agent.interim_message_cap import interim_message_cap_from_config
```

and, worse, the guarded import's `except` branch re-imported the **same**
missing module:

```python
except Exception as _imc_err:
    from agent.interim_message_cap import DEFAULT_INTERIM_MESSAGE_CAP
```

So the worker died with `ModuleNotFoundError` whether the guarded import
succeeded or failed. Every managed worker died at construction:

```
File ".../agent/agent_init.py", line 1130, in _apply_display_config
    from agent.interim_message_cap import interim_message_cap_from_config
ModuleNotFoundError: No module named 'agent.interim_message_cap'
```

The dispatcher ran `spawned=3 crashed=3` **every minute** from 13:27 to
14:49 — one provider call burned per spawn — and auto-blocked 32 cards.

Note the wrapper the dispatcher recorded (`managed_worker_failed (cause:
ModuleNotFoundError)`) names no module; the module name only appears in the
worker's own log tail. Read the tail.

### Why the `except` branch was the worse half

A guarded import exists to **degrade**: if the optional module is missing, use
a fallback and keep working. An `except` branch that re-imports the module
that just failed to import throws away that property — the fallback raises
the identical error. A soft degradation became a hard crash of every worker on
the fleet. This is the shape this card's CI guard now blocks.

### A second defect, latent behind the first

The patch's `_blocked_tool_result(...)` call omitted the **`guardrail_decision`**
kwarg, which the live signature requires:

```python
def _blocked_tool_result(agent, ref, *, block_body, block_error_type,
                         guardrail_decision) -> dict:
```

So even with both modules present, the verified-ledger guard would have raised
`TypeError` the first time it fired. The crash masked it.

## Architecture

### Interim-message cap

A model that narrates alongside every tool call emits one interim assistant
message per tool round, and the gateway delivers each as its own chat bubble.
A 104-call turn produced **50 bubbles** for the user on 2026-11-24 — the user
sees a wall of noise instead of the work happening.

The cap is enforced at the **single point every interim delivery passes
through**, `agent/stream_delivery.py::StreamDeliveryMixin._deliver_interim`:

```
agent/conversation_loop.py   resets agent._interim_message_count = 0 per turn
        |
        v
agent/stream_delivery.py     _deliver_interim(): the cap is checked HERE
        |                     count increments only AFTER callback success
        v
gateway                      delivers each interim as its own chat bubble
```

Counting **delivered** interims means suppressed messages do not consume
budget: a callback that raises leaves the counter untouched, so a later good
delivery still gets through.

| `display.interim_message_cap` | Behaviour |
|---|---|
| unset | `DEFAULT_INTERIM_MESSAGE_CAP` (8) |
| `0` | no interim messages at all; only the final response |
| `> 0` | at most that many delivered interims per turn |
| `< 0` | unlimited (the pre-cap behaviour) |

The **final response is never affected** — the cap governs the interim path
only.

### Verified ledger (anti-re-fetch)

The compaction summary carries a `## Verified — Do Not Re-Fetch` section: the
artifacts the compacted turns already read, and what each one established.

```
agent/context_compressor.py   summary template asks for the section
        |
        v
agent/compression_facade.py    _capture_verified_ledger() after a successful compaction
        |                     -> agent._verified_ledger
        v
agent/tool_executor.py        _verified_ledger_refetch() BEFORE the tool runs
                              detect_refetch(ledger, ref.name, ref.args)
                              -> advisory notice; the tool does NOT run
```

The ledger **survives compaction** because it lives *in* the summary. That is
what lets the guard catch the re-reads a compaction would otherwise reset the
consecutive-streak guardrails out of. The failure mode it exists to stop:
one artifact read twelve times, each read right after a compaction, while its
contents were already in the summary.

A detected re-read does **not** execute the tool. The agent receives a notice
instead of the file's contents, and the result carries error type
`verified_ledger_refetch`.

### The modules

Both modules are dependency-free (stdlib only) and every public function is
**total** — it never raises. A malformed summary, a missing section, or a
surprising shape leaves the guard dormant instead of raising into a worker
turn.

- `agent/interim_message_cap.py` — `interim_message_cap_from_config()`,
  `DEFAULT_INTERIM_MESSAGE_CAP`
- `agent/verified_ledger.py` — `capture_verified_ledger()`, `detect_refetch()`,
  `refetch_notice()`

## Operation

### Prove the agent package imports in a fresh process

The way the worker does it — cwd = the card workspace, `PYTHONPATH` = the
deployed tree, the bundled interpreter:

```bash
cd ~/.hermes/hermes-agent
PYTHONPATH="$PWD" ~/.hermes/tools/python-3.14.9*/bin/python3 \
  -c "import agent.agent_init, agent.tool_executor"
```

A `ModuleNotFoundError` here is the 2026-11-29 outage, live.

### Run the CI guard

```bash
cd ~/.hermes/hermes-agent
python3 scripts/ci/check_agent_imports_resolve.py
```

It resolves every `from agent.X import` in the tracked production sources to a
file on disk, and flags an `except` branch that re-imports a module its own
try body already imported. Wired into `.github/workflows/repo-guards.yml` as
"Check agent package imports resolve".

#### What the guard does and does not flag

The self-import check fires on the **shape**, not on the absence of the file.
Both of these fail the build:

```python
# the module is missing                    # the module EXISTS
try:                                       try:
    from agent.interim_message_cap import X     from agent.interim_message_cap import X
except Exception:                          except Exception:
    from agent.interim_message_cap import Y     from agent.interim_message_cap import Y
```

The second case is the subtle one, and it is the case that matters most: the
defect is that the fallback raises the *same* error the guard was meant to
absorb. If the guarded import fails for any reason other than "the file is
absent" — a syntax error in the module, a broken transitive import, a bad
package install — the fallback fails identically. Gating the check on "the
file is missing" made the guard blind to the shape the moment the module
landed: it caught the 2026-11-29 outage and nothing after it.

Two shapes are deliberately **not** flagged:

```python
# NOT a defect — the fallback uses a DIFFERENT module
try:
    from gateway.session_context import publish_session_id
except Exception:
    from agent.delegation_context import publish_session_id

# NOT a defect — the handler's import is the FIRST use of the module on most
# paths, not a re-import of a failed one (this is hermes_cli/main_agent_cmds.py)
try:
    if not path.exists():
        from agent.i18n import t
except Exception:
    from agent.i18n import t
```

The second is the reason the guard only counts imports that are **direct
statements of the try body**: an import nested inside a conditional runs on a
different path, so the handler's import of the same module is an independent
first use. Flagging it would be a false positive, and a guard that cries wolf
gets turned off.

Both behaviours are pinned by tests in
`tests/agent/test_interim_message_cap_and_verified_ledger.py`, which recreate
each shape in a throwaway git checkout and assert on the guard's exit code. A
guard that passes on everything is not a guard.

### Run the regression tests

```bash
cd ~/.hermes/hermes-agent
scripts/run_tests.sh tests/agent/test_interim_message_cap_and_verified_ledger.py
```

37 passed on 2026-11-30 (32 feature tests + 5 guard-coverage tests).

### Verify the deploy actually took

The working tree IS the deployed code, but a running gateway keeps the old
code in memory:

```bash
systemctl --user show hermes-gateway -p ExecMainStartTimestamp -p MainPID
git -C ~/.hermes/hermes-agent log -1 --format='%H %ci %s'
```

If the gateway's start time is **older** than the commit time, the gateway is
still running the previous code. A merged file is not a live file.

### Confirm a worker spawn completes

```bash
tail -f ~/.hermes/logs/managed-worker.log
```

A dispatcher tick reporting `crashed=0` is the acceptance signal. Read the
log tail for the module name — the dispatcher's wrapper
(`managed_worker_failed (cause: ...)`) names no module.

## Configuration

- `display.interim_message_cap` (int, default `8`) — per-turn cap on
  **delivered** interim messages. `0` disables interims entirely; negative is
  unlimited. Registered in `hermes_cli/config_defaults.py`.
- Read once at agent construction in `agent/agent_init.py::_apply_display_config`,
  stored on `agent._interim_message_cap`.

The import there is deliberately **unguarded**. A guarded import whose
fallback re-imports the same module is the 2026-11-29 fleet-crash shape; the
module is dependency-free and its public function is total, so the import
cannot fail in a way that matters — and if it ever does, the worker must crash
loudly here rather than silently run with an unknown cap.

## Troubleshooting

### Symptom: every managed worker crashes with ModuleNotFoundError

The module the core imports does not exist. Check:

```bash
cd ~/.hermes/hermes-agent
python3 scripts/ci/check_agent_imports_resolve.py
ls agent/interim_message_cap.py agent/verified_ledger.py
```

This is the 2026-11-29 outage. The failure was invisible to CI because the
import sat inside a function — only a runtime crash surfaced it. The guard now
fails the build.

### Symptom: the dispatcher reports `spawned=3 crashed=3` every minute

Read the worker log tail, not the dispatcher's wrapper:

```bash
tail -40 ~/.hermes/logs/managed-worker.log
```

The dispatcher records `managed_worker_failed (cause: ModuleNotFoundError)`
without naming the module; the module name is only in the worker's own
traceback.

### Symptom: a worker still crashes but the guard passes

The guard only covers `agent.*` imports in tracked production sources. A
crash from a missing module outside that scope (a plugin, a `gateway.*`
target) will not be caught. Read the traceback and add the target to
`CHECKED_ROOTS` if it belongs there.

The guard resolves the **shape** of a self-importing `except` branch, not
whether the module is present. If the guard passes but the tree still has a
re-importing fallback, the shape is not the one it detects: the guarded
import is probably nested inside a conditional rather than being a direct
statement of the try body. Read the call site — the guard deliberately
excludes nested imports, because a handler's import of a module the try body
imported inside a conditional is a first use, not a re-import.

### Symptom: interims are not being capped

Check the config reached the agent:

```bash
grep -n 'interim_message_cap' ~/.hermes/config.yaml
```

Then check the counter is being reset per turn — a stale
`agent._interim_message_count` suppresses interims for the whole session
rather than for one turn. The reset lives in `agent/conversation_loop.py`
alongside `agent._delivered_interim_texts`.

### Symptom: the cap suppresses too much

The cap counts **delivered** interims. If the callback raises, the counter
does not advance, so a failing callback inflates the apparent budget rather
than consuming it. A callback error is swallowed and logged at debug level by
`_deliver_interim`.

### Symptom: a legitimate read is blocked by the verified ledger

**Expected and accepted.** The guard matches on **normalized path string**,
not resolved paths: a `read_file` of the same file through a symlink or a
different relative spelling can slip past. That is deliberate — the guard is
advisory, and blocking a legitimate read is worse than missing a re-read.
Raise the false-negative risk with the user rather than loosening the match.

### Symptom: the verified ledger is never populated

The ledger comes from the compaction summary. If compaction has not run, there
is no ledger and the guard stays dormant — that is correct, not a bug. Check
that the summary actually contains the section:

```bash
grep -c 'Verified — Do Not Re-Fetch' ~/.hermes/logs/*.log
```

The template asks for `"None."` when nothing was read, and a `None.` ledger
clears the cache.

## Dependencies

- `agent/interim_message_cap.py` — the cap contract (new, this card).
- `agent/verified_ledger.py` — the ledger contract (new, this card).
- `agent/agent_init.py` — reads `display.interim_message_cap` at construction.
- `agent/stream_delivery.py` — `_deliver_interim()`, the enforcement seam.
- `agent/conversation_loop.py` — per-turn counter reset.
- `agent/tool_executor.py` — `_verified_ledger_refetch()`; calls
  `_blocked_tool_result()` with the required `guardrail_decision=None`.
- `agent/compression_facade.py` — `_capture_verified_ledger()`.
- `agent/context_compressor.py` — the summary template's ledger section.
- `hermes_cli/config_defaults.py` — `display.interim_message_cap`.
- `scripts/ci/check_agent_imports_resolve.py` — the CI guard (new, this card).

## See Also

- [[hermes-compaction-summary-original-results]] — the other thing that
  survives compaction, and why the ledger can too.
- [[hermes-compaction-loop-detector]] — compaction's other loop guard.
- [[managed-worker-cgroup-isolation]] — the managed worker this outage killed.
- `Homelab/50-Agent-Memory/Friday/2026-11-29-interim-cap-orphan-patch.md` —
  the memory card for this card.
- `Homelab/Services/Hermes/hermes-interim-message-cap-and-verified-ledger.md` —
  the Obsidian vault copy of this page. The repo file here is the source of
  truth; the vault copy is what the fleet reads. Keep them in step.
