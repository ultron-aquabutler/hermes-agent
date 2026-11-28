# Hermes max-iterations summary request NameError

A `NameError` that killed every turn and every background-review fork the moment it
exhausted its iteration budget — the summary path existed, but the constant it
references was not in scope.

## Overview

On 2026-11-24 commit `ad259d108a7` ("feat(agent): bound a turn's tool calls when it
never produces an answer") refactored the iteration-budget summary path. In doing so it
moved a **function-local** import into the helper that builds the request, while a
**second** caller referenced the same name from outside that helper's scope.

The result: `agent/chat_completion_helpers.py::handle_max_iterations` raised

```
NameError: name 'MAX_ITERATIONS_SUMMARY_REQUEST' is not defined
```

the moment it was reached. Because the iteration budget is exactly the condition
that fires when a turn or a background-review fork runs long, the error appeared
precisely when it was needed — the guard was present but could not execute.

### Why it was not caught

The regression test already existed:

```
tests/agent/test_run_agent.py::TestHandleMaxIterations::test_summary_notice_uses_safe_print
```

It fails with the same `NameError` on the broken code. The test was simply never run
against the deployed commit — the bug reached production through a path that skipped
the suite.

### Blast radius

Not one profile — **every** profile that hit an iteration budget:

| Profile | `Background memory/skill review failed` events |
|---|---|
| root (`default` / Vision) | 9 |
| friday | 9 |
| shuri | 4 |
| ultron | 1 |
| librarian | 0 |
| curator | 0 |

The counts track **how long each profile's sessions run**, not any profile-specific
config. A profile whose turns rarely reach 16 iterations never sees it.

### The two-budget interaction

`agent/background_review.py` gives a review fork a hard budget of
`_REVIEW_MAX_ITERATIONS = 16` iterations. A fork that inherits a large parent
transcript burns those iterations reading it, and then hits the ceiling — which is
exactly the path that raised the `NameError`:

```
Background review complete: thread=bg-review calls=16 in=104790
Background memory/skill review failed: name 'MAX_ITERATIONS_SUMMARY_REQUEST' is not defined
```

`calls=16` is the fork's ceiling. The fork did not merely fail — it failed *at the
ceiling*, every time.

## Architecture

### The scope bug

Before `ad259d108a7`, the import lived at the top of the function that used it:

```python
def handle_max_iterations(agent, messages, api_call_count):
    from agent.context_compressor import MAX_ITERATIONS_SUMMARY_REQUEST   # local — worked
    nudge = append_message(messages, {"role": "user", "content": MAX_ITERATIONS_SUMMARY_REQUEST})
```

The refactor split that function in two. The import moved into `_request_summary`,
but the *call site* in `handle_max_iterations` kept referencing the bare name:

```python
def handle_max_iterations(agent, messages, api_call_count):
    return _request_summary(
        agent, messages,
        warning=f"⚠️  Reached maximum iterations ({agent.max_iterations}). Requesting summary...",
        request=MAX_ITERATIONS_SUMMARY_REQUEST,   # <-- resolves in THIS module's globals
        ...
    )
```

A function-local import in `_request_summary` does not bind the name in the
*caller's* module globals, so the argument expression raised `NameError` before
`_request_summary` was ever entered.

### The fix

Bind the name at module level, where both the caller and the helper can see it:

```python
from agent.context_compressor import MAX_ITERATIONS_SUMMARY_REQUEST
```

`agent/context_compressor.py` does **not** import `agent/chat_completion_helpers.py`
or `run_agent.py` at module level, so a top-level import introduces no cycle. The
function-local import inside `_request_summary` is left in place — it also binds
`NO_ANSWER_BUDGET_SUMMARY_REQUEST` and others.

## Configuration

None. This is a code defect, not a tunable.

## Operation

### Verifying the fix is live

```python
import agent.chat_completion_helpers as h
hasattr(h, "MAX_ITERATIONS_SUMMARY_REQUEST")   # -> True
```

A `False` here means the deployed tree still carries the bug.

### Reading the log lines

A healthy budget-exhausted turn ends with a summary, not an exception:

```
No-answer tool budget exhausted (120/120) without an answer — requesting summary
```

The failure signature to watch for — this exact string means the bug is still
deployed:

```
Background memory/skill review failed: name 'MAX_ITERATIONS_SUMMARY_REQUEST' is not defined
```

## Troubleshooting

### A background review failed with a NameError

Check the deployed tree carries the fix:

```bash
grep -n "^from agent.context_compressor import MAX_ITERATIONS_SUMMARY_REQUEST" \
    ~/.hermes/hermes-agent/agent/chat_completion_helpers.py
```

No output means the fix is not in the running tree. Note that a landed commit is not
a running commit — the gateway must be restarted to pick up new module-level imports.

### A fork ends with `calls=16`

That is the review fork's iteration ceiling (`_REVIEW_MAX_ITERATIONS = 16`), not a
crash. A fork that inherits a large parent transcript can exhaust it while reading.
The `NameError` fix means the fork now produces a summary at the ceiling instead of
dying.

### Reviews are failing but nothing else is

The bug only fires on the iteration-budget path. Ordinary turns that finish inside
their budget are unaffected, which is why the symptom can look isolated to one
profile or one long-running session.

## Dependencies

- `agent/chat_completion_helpers.py` — `handle_max_iterations`, `handle_no_answer_budget`,
  the shared `_request_summary` helper
- `agent/context_compressor.py` — `MAX_ITERATIONS_SUMMARY_REQUEST`,
  `NO_ANSWER_BUDGET_SUMMARY_REQUEST`
- `agent/background_review.py` — `_REVIEW_MAX_ITERATIONS`, the review fork's budget
- `agent/turn_finalizer.py` — invokes the review fork after a turn completes

## Tests

`tests/agent/test_run_agent.py::TestHandleMaxIterations` — the pre-existing
behaviour contract that catches this regression. It fails with the same `NameError`
on the broken code, so it is the invariant to run after any change to the
iteration-budget summary path.

## See Also

- `docs/wiki/services/hermes-no-answer-tool-call-budget.md` — the shared
  `_request_summary` helper this bug lived in
- `docs/wiki/services/hermes-compaction-fleet-ceiling.md` — the compaction ceiling

Obsidian mirror: `Homelab/10-Services/Services/hermes-max-iterations-summary-request-nameerror.md`
— the vault copy is the canonical published page and carries the same content.
