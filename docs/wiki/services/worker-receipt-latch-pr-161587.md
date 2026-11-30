# Worker Receipt Latch (upstream PR #161587) (t_fbfadef3)

> Wiki page for the worker-side receipt-latch fix.
>
> Status: **COMMITTED.** A late owner receipt no longer latches the worker
> session store shut, and a turn that already produced its answer is no
> longer discarded by the close-time bookkeeping.
>
> Ported from upstream `NousResearch/hermes-agent` PR #161587
> ("fix(workers): a late worker receipt must not latch the store shut or
> discard a finished turn", commits `ed62fc9804` + `dc82e579e9`).

Obsidian mirror: `Homelab/10-Services/Services/worker-receipt-latch-pr-161587.md` — the vault copy is the canonical published page and carries the same content.

## Overview

`agent/runtime_session_store.py` **latched** a receipt timeout. One slow
owner reply poisoned every later store call in that worker process, so the
worker died at `flush_token_counts()` / `close()` with
`worker_receipt_timeout`, the run was booked `crashed`, and the card
re-queued — frequently after the turn's work was already finished.

Measured on the homelab board on 2026-11-29/30: **6 distinct cards** crashed
this way between 21:16 and 00:10Z (`t_2dfa12f1` x2, `t_aa941a8e` x2,
`t_d624287b`, `t_ab54b417`, `t_8cc7b68a`, `t_2ba7f62b`) out of 22 crashed runs
in that window, across the `friday` and `ultron` lanes.

The trigger is a **gateway event-loop stall**, not the worker's own code. The
gateway logged `deadline expired but the event loop has not processed the
expiry after a further 5s` 10 times since 20:00Z that evening. During a stall
the owner's `worker.persist` reply misses the budget; the latch then turned
one slow reply into a dead worker.

**The budget was never the defect.** `worker_receipt_timeout_seconds` was
already 120s (raised from a hardcoded 20s by `t_c3e25704` / commit
`529f457d72`). The upstream fix explicitly does not change the budget; it
makes a transient stall survivable.

## Architecture

### The three defects

| Site | Before | After |
|---|---|---|
| `agent/runtime_session_store.py` `retry_pending()` | `self.failure = str(exc)` on **any** exception, including `TimeoutError` — nothing in a turn clears `failure`, so one timeout was permanent for the process | `except TimeoutError: raise` — the entry stays durably pending; only a definitive failure latches |
| `agent/runtime_session_store.py` `_apply()` / `flush_token_counts()` | `if self.journal['pending']: raise WorkerPersistenceError('pending_receipt')` — the refusal blocked the exact retry that would settle the lost ACK | `self.retry_pending()` — drain the pending entry first, then proceed |
| `agent/managed_worker.py` `execute()` | `store.flush_token_counts()` ran **before** `channel.send('result', …)`; both it and `store.close()` in the `finally` raised, so `main()`'s catch-all answered `managed_worker_failed` and the owner settled the admission `unknown` | the `result` frame is published **before** the closing bookkeeping; the flush is wrapped and logged, never fatal; `store.close()` is suppressed |

### The idempotency the fix relies on

A late ACK is retryable because the owner's receipt transaction is idempotent
for an exact `(execution, sequence, digest)` retry — it returns the **stored**
receipt instead of applying the operation twice.

In this deployment that transaction lives in `hermes_state_runtime.py`
(`apply_worker_receipt`), not in upstream's `persistence/sqlite/workers/_receipt.py`
(the upstream `persistence/` package tree does not exist here). The deployed
`apply_worker_receipt` reads the `worker_receipts` row for
`(execution_id, sequence)` and returns its stored `result_json` when the digest
matches — the same contract, different module.

That is why the re-send cannot double-write.

### The re-send

`RuntimeSessionStore._persist_entry()` re-sends an entry whose **receipt** was
late, up to `RECEIPT_RETRIES` (2) times, waiting `RECEIPT_RETRY_DELAY_SECONDS`
(5.0s) between attempts. Only a timeout that outlives every re-send is
surfaced to the caller — and even then it is *transient* (pending, not latched).

Any other failure (a refused owner, a broken link, a fenced generation) is
raised untouched, exactly as before. A definitive refusal still latches;
`test_a_definitive_failure_still_latches` pins that.

### What this card did NOT port

Upstream's `dc82e579e9` also raises two budgets:

- `_OwnerLink.REPLY_BUDGET_S` (180s, `HERMES_WORKER_RECEIPT_TIMEOUT`)
  replacing the 20s literal.
- `FINISH_ACK_SECONDS` (120s, `HERMES_WORKER_FINISH_ACK_TIMEOUT`) replacing the
  30s wait for the owner's finish ACK.

The **20s → 120s receipt budget was already deployed here** by `t_c3e25704`
(`_RECEIPT_TIMEOUT_SECONDS()` in `agent/runtime_session_store.py`, read fresh
each call from `agent.worker_receipt_timeout_seconds` /
`HERMES_WORKER_RECEIPT_TIMEOUT_SECONDS`). Upstream's `REPLY_BUDGET_S` would
have been a *second* budget knob for the same wait, so it was not ported —
this card's scope forbids raising the budget further.

The `FINISH_ACK_SECONDS` wait **was** ported: it is a different wait (the
owner's finish ACK, not a persistence receipt) and it was still the 30s
literal here.

### The client change was already deployed

Upstream's `hermes_cli/kanban_worker_client.py` change separates a *worker
loss* from an *owner refusal*. The deployed tree already has a strictly more
refined version of it (`_submit()` catches `GatewayClientError` first and
prints one of `Kanban owner unavailable:` / `Kanban handshake failed:`, with
`Kanban owner refused:` reserved for a genuine refusal) — landed under
`t_bdfd455e`. No change was needed there.

## Operation

### Verify the deployed store no longer latches

```bash
cd ~/.hermes/hermes-agent
grep -n 'self.failure = str(exc)' agent/runtime_session_store.py
grep -c 'pending_receipt' agent/runtime_session_store.py
```

Expected: two `self.failure = str(exc)` sites (the local outbox-save failure
and the definitive owner-failure path) and **zero** `pending_receipt`
occurrences.

### Verify the re-send and the unlatch are present

```bash
grep -n 'RECEIPT_RETRIES\|def _persist_entry\|except TimeoutError' \
  agent/runtime_session_store.py
grep -n 'FINISH_ACK_SECONDS\|flush_token_counts' agent/managed_worker.py
```

### Run the regression tests

```bash
cd ~/.hermes/hermes-agent
pytest tests/persistence_sqlite/workers/test_runtime_worker_receipt_timeout.py -v
pytest tests/agent/test_runtime_session_store.py -v
```

### Reproduce the bug against the un-fixed store

```bash
cd ~/.hermes/hermes-agent
git stash push -- agent/runtime_session_store.py
pytest tests/persistence_sqlite/workers/test_runtime_worker_receipt_timeout.py -v
git stash pop
```

Against the un-fixed store the four receipt cases fail with
`WorkerPersistenceError: worker_receipt_timeout` (the production error) and
only `test_a_definitive_failure_still_latches` passes.

## Configuration

- `agent.worker_receipt_timeout_seconds` (default 120) in
  `~/.hermes/config.yaml` — the owner-reply budget. **Not changed by this
  card.**
- `HERMES_WORKER_RECEIPT_TIMEOUT_SECONDS` — env override for the same.
- `RECEIPT_RETRIES = 2` and `RECEIPT_RETRY_DELAY_SECONDS = 5.0` — module
  constants in `agent/runtime_session_store.py`.
- `HERMES_WORKER_FINISH_ACK_TIMEOUT` (default 120) — the owner's finish-ACK
  wait, read by `agent/managed_worker.py::FINISH_ACK_SECONDS`.

## Troubleshooting

### Symptom: a card crashed with `worker_receipt_timeout`

The store no longer latches, so this can only mean the receipt was late on
**every** re-send. Look for the gateway stall that caused it:

```bash
journalctl --user -u hermes-gateway.service --since '1 hour ago' \
  | grep 'event loop has not processed the expiry'
```

and for the cgroup pressure that produces the stall:

```bash
CG=$(systemctl --user show hermes-gateway.service -p ControlGroup --value)
awk '{printf "current=%.0f MiB\n", $1/1048576}' /sys/fs/cgroup$CG/memory.current
grep high /sys/fs/cgroup$CG/memory.events
```

The store fix makes a stall **survivable**; it does not remove the stall.
The remedy for the stall itself is moving the LSP memory out of the gateway
cgroup (see `[[lsp-gateway-cgroup-footprint]]`), not raising `memory.high`.

### Symptom: `Kanban owner silent for Ns: TimeoutError`

This is a **different wait** from the receipt budget: it is the submitter's
handshake with the owner (`hermes_cli/kanban_worker_client.py`), and
`worker_receipt_timeout_seconds` does **not** cover it. It surfaces as
`EOFError` at the wrapper. See the scope note below.

### Symptom: a turn's work is done but the card still shows `crashed`

Check the ordering in `agent/managed_worker.py::execute()`: the `result`
frame must be sent **before** `wait_for_title_upgrades()`,
`store.flush_token_counts()` and `store.close()`. If the result goes out
first, a late flush is logged rather than fatal.

### Symptom: `pending_receipt` appears in a traceback

The un-fixed store is deployed. `grep -c pending_receipt
agent/runtime_session_store.py` must be 0.

## Dependencies

- `agent/runtime_session_store.py` — the store; the latch and the refusals.
- `agent/managed_worker.py` — the turn's result/close ordering.
- `hermes_state_runtime.py::apply_worker_receipt` — the owner-side
  idempotency the re-send relies on.
- `hermes_cli/kanban_worker_client.py` — the submitter handshake; already
  distinguishes owner-silent / handshake-failed / owner-refused.
- `hermes_cli/config.py::load_config` — the receipt budget knob.

## Scope note — the owner-silence wait is separate

This card fixes the **store-side** latch. The `Kanban owner silent for Ns:
TimeoutError` handshake wait is a **different** wait (the submitter's, at
`hermes_cli/kanban_worker_client.py`), is not covered by
`worker_receipt_timeout_seconds`, and surfaces as `EOFError`. The mechanism
(owner not answering) and the fix surface overlap with this card, so any
change there belongs here rather than in a sibling card.

The upstream source of both waits is the gateway's event-loop stall, which is
driven by the gateway cgroup sitting at its `memory.high` ceiling.

## See Also

- [[managed-worker-cgroup-isolation]] — moving workers (and the LSP
  servers) out of the gateway cgroup.
- [[lsp-gateway-cgroup-footprint]] — the other gateway-cgroup resident, and
  the larger holder.
- `Homelab/50-Agent-Memory/Friday/2026-11-29-worker-receipt-timeout-latch.md`
  — the triage that measured the blast radius.
