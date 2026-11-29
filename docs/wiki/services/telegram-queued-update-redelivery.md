# Telegram queued-update redelivery (cold boot and stall recovery)

Why a message Bryan sent while the gateway was down used to vanish without
a trace, what changed, and how to tell the three "no reply" cases apart.

> **Status (2026-11-29, kanban `t_ab25bd5a`).** The behaviour described here
> is **live**. `drop_pending_on_cold_boot` defaults to `false`, all four
> polling profiles set it explicitly to `false`, and the redelivery counter
> logs every preserved backlog. This page ships in the same commit as the
> code it describes; the operator-facing mirror is
> `Homelab/20-Infrastructure/Hermes/hermes-gateway.md` in the Obsidian vault.
>
> **Provenance.** The card that owns this work is `t_ab25bd5a`. The incident
> behind it was diagnosed under `t_1915c9a3` ("never silently drop an inbound
> DM" — the 2026-10-23 outage, item C3), which is where the "five DMs
> received and flushed, no obligation row written" finding came from.

## Overview

Telegram holds an inbound update **server-side** until a bot's `getUpdates`
polls for it. The pending-update window is 24 hours. That makes a "message I
sent while you were down" survivable — *if* the bot asks Telegram to hand
over the queue instead of asking it to throw the queue away.

The defect this page documents: on a cold boot the adapter called
`getUpdates(drop_pending_updates=True)`, which tells Telegram to **discard**
every update it was holding. A DM sent during the downtime was destroyed at
the next boot. From the outside that is indistinguishable from "the bot
ignored me" — no error, no log line, no reply, ever.

## Architecture

| Piece | Where |
|---|---|
| Cold-boot decision | `plugins/platforms/telegram/adapter.py` → `_cold_boot_drop_pending()` |
| Redelivery counter | `plugins/platforms/telegram/adapter.py` → `_count_queued_update_redelivery()`, `_arm_queued_update_redelivery()` |
| Queued-vs-fresh classifier | `plugins/platforms/telegram/adapter.py` → `_is_queued_update()`, `_update_sent_timestamp()` |
| Episode close / log emission | `plugins/platforms/telegram/adapter.py` → `_flush_queued_update_redelivery()` |
| Polling instrumentation | `plugins/platforms/telegram/adapter.py` → `_instrument_polling_request()` |
| Per-bot receipt file | `plugins/platforms/telegram/update_admission.py` → `telegram_update_receipts_<bot_id>.json` |
| Config key | `platforms.telegram.extra.drop_pending_on_cold_boot` (also accepted at the top level of the `platforms.telegram` block) |
| Tests | `tests/gateway/test_telegram_cold_boot_queue.py`, `tests/gateway/test_telegram_conflict.py`, `tests/gateway/test_telegram_queued_update_redelivery.py` |

### The three decisions, and which one governs

The adapter asks Telegram to preserve or drop the pending queue at several
points. They are not all the same decision:

| Path | `drop_pending_updates` | Governed by the knob? |
|---|---|---|
| Cold boot after a full gateway restart | `self._cold_boot_drop_pending(is_reconnect=...)` | **Yes** — this is the knob's home |
| Reconnect after a confirmed polling stall | forced to `False` | No — always preserves |
| Polling-conflict recovery (409) | forced to `False` | No — always preserves |
| Routine polling restart | `False` | No — always preserves |

**Only the cold-boot row reads `drop_pending_on_cold_boot`.** The other three
preserved the queue even when the old default was `true`, which is why a
*stall* never lost a message while a *restart* did. Setting the knob to
`false` therefore governs the destructive path, and the reconnect paths are
already safe by construction.

## Operation

### Configuration

```yaml
# ~/.hermes/config.yaml  (and each profile's config.yaml)
platforms:
  telegram:
    extra:
      drop_pending_on_cold_boot: false
```

Set it **explicitly** in every profile that polls Telegram, even though the
default is now `false`. The default is a code-level default; the config value
is what survives a future change to that default, and it is visible to an
operator reading the config rather than the source.

Profiles that poll Telegram on this host: `default` (Vision's bot),
`friday`, `ultron`, `shuri`. Each holds a **distinct** bot token, and a
per-token platform lock refuses a second poller on the same token.

### Verify the knob is actually in effect

Read the value through the real config loader, not by reading YAML — the
root-level `telegram:` block works because `gateway/config_loader.py`
promotes every non-typed key of a root platform block into
`PlatformConfig.extra`:

```bash
grep -n -A2 drop_pending_on_cold_boot ~/.hermes/config.yaml
grep -n -A2 drop_pending_on_cold_boot ~/.hermes/profiles/*/config.yaml
```

### Confirm the queue is being preserved at runtime

```bash
grep "Cold boot:" ~/.hermes/logs/gateway.log | tail -5
```

- `Cold boot: preserving Telegram updates queued while offline` — the
  backlog was kept. **This is the expected line.**
- `Cold boot: dropping Telegram updates queued while offline` — the backlog
  was destroyed. Must not appear unless someone deliberately set the knob
  to `true`.

### Confirm a preserved backlog actually came back

```bash
grep "redelivered .* queued update" ~/.hermes/logs/gateway.log | tail -5
```

The adapter emits **one** INFO line per preservation episode:

```
[Telegram] redelivered 3 queued update(s) after stall (preserved Telegram queue)
```

#### What the line means — and what it does not

**The line is evidence that Telegram held a backlog and it came back.** It is
*not* a generic "something arrived after a restart" marker. Two rules make
that true:

1. **Only provably-queued updates are counted.** Telegram stamps every
   message with its server-side send time. The adapter records the wall-clock
   instant of the preserving connect and compares it against that send time.
   An update sent **before** the connect was sent while the adapter was not
   polling — Telegram held it and handed it back — and it is counted. An
   update sent **after** the connect is a fresh message that merely arrived
   late, and it is **never** claimed.
2. **An update with no send time is never claimed.** Polls, poll answers and
   chat-member churn carry no datable payload, so they cannot be *proven*
   queued. Under-claiming costs visibility; a fabricated line costs trust.

The episode closes on the first poll that contains nothing queued — that is
Telegram handing the queue back — and the line reports the **full episode
total**, not just the first batch. So a backlog split across two polls
(`40` then `28`) is reported as `redelivered 68 queued update(s) after stall`,
once. If a busy gateway keeps every poll full and the episode never drains,
the total is reported when the next preserving connect arms the counter, so
a count is never lost.

**A preserving cold boot with no redelivery line is normal** — it means
Telegram's queue was empty (already delivered, or expired past the 24h
window), or everything it held arrived as fresh traffic. It is not evidence
of a dropped message.

> **The wording is historical.** "after stall" is the card's acceptance-criteria
> string and operators grep for it, so it is preserved verbatim — but the
> episode may equally be a cold boot after a gateway restart. Read it as
> *"N updates that Telegram had queued were redelivered after the connection
> was re-established"*, not as a claim that a stall was detected.

#### The false positive this replaces

An earlier version of this counter armed itself on **every** cold boot and
never disarmed, so the *first* update of any kind after a restart was logged
as a redelivery. In the live journal that produced 23 claims against 3 real
stall episodes — 21 of them for a single ordinary inbound DM, with no stall
and nothing queued. The line fired on every ordinary message after a
restart, carried no information about loss, and read to an operator like a
replay incident that never happened. The send-time comparison above closes
that path: an ordinary message now produces no line at all.

### Why "preserve" is safe: the receipt file

Preserving the queue means Telegram will re-deliver updates the adapter has
already seen. Double-answering is prevented by the per-bot receipt file:

```
<hermes_home>/state/telegram_update_receipts_<bot_id>.json
```

`plugins/platforms/telegram/update_admission.py` records each completed
update id with a **24 hour** TTL. A redelivered update whose id is in the
receipt file is recognised as already-handled and is not answered twice.

## Configuration

| Key | Default | Meaning |
|---|---|---|
| `platforms.telegram.extra.drop_pending_on_cold_boot` | `false` | `false` preserves Telegram's pending queue on a cold boot. `true` restores the pre-2026-10 discard behaviour and **loses messages a human is waiting on**. |

## Troubleshooting

### "I sent a DM and got nothing" — pick the right case first

There are three distinct causes with three distinct signatures. Check the
logs before assuming the message was dropped.

**Case 1 — held by Telegram, not lost.** The getUpdates consumer was wedged;
the DM sat server-side in Telegram's queue and was never handed to the
gateway. No `_pending_messages` entry, no `delivery_obligations` row, no
`response ready` line.

```bash
hermes gateway status   # shows "⚠ telegram: N inbound update(s) held by Telegram for Ns"
```

The adapter publishes the held count into runtime status with
`needs_attention=True` and `error_code=inbound_updates_outstanding`.

**Case 2 — discarded on the next boot (the defect this page fixes).** The
gateway was down, the DM sat in Telegram's queue, the gateway came back, and
the adapter asked Telegram to drop it. Look for the `Cold boot: dropping`
line. After 2026-10-29 this line must not appear unless the knob was
explicitly set to `true`.

**Case 3 — delivered but slow.** The turn ran, but the session was busy or
the turn lease was held. Look for the `response ready` line — if it is
present, the message was answered and the delay is upstream of delivery.

### Confirm the DM lane is the one you think it is

Every response-ready line names its session lane. Check which lane actually
carries traffic:

```bash
grep "response ready" ~/.hermes/logs/gateway.log \
  | grep -o "session=agent:[a-z:_0-9]*" | sort | uniq -c | sort -rn
```

A lane with no `response ready` lines is usually a lane nobody is writing
to — the message went to a different bot, or to a group topic rather than
the DM.

### A polling conflict (409)

```bash
grep "polling conflict" ~/.hermes/logs/gateway.log | tail
```

A 409 means another `getUpdates` was still open on the same bot token. The
recovery path **preserves** the queue and retries on a `20s..60s` ladder; it
never deletes pending updates. A rising conflict count means two pollers
share a token — check the per-profile `.env` bot ids and the platform lock.

### A polling stall

```bash
grep "polling stall" ~/.hermes/logs/gateway.log | tail
```

A stall rebuilds the adapter through the reconnect path, which preserves the
queue. The rebuild is followed by a `redelivered N queued update(s) after
stall` line if Telegram actually had anything queued — i.e. if it held
updates that were sent **before** the reconnect. **No redelivery line after a
stall means the queue was empty** (or everything it held arrived as fresh
traffic) — not that a message was eaten.

### A redelivery line appears for an ordinary message

It should not. If you see `redelivered 1 queued update(s) after stall` for a
message that was plainly typed *after* the gateway came up, the classifier
is not seeing the update's send time — check that the update payload carries
a `date` (Telegram sets it on the server) and that the adapter's clock is
sane. A `callback_query` is dated by its **tap** time, not by the date of the
message it refers to, so tapping a button on an old message is not a queued
update.

## Dependencies & Topology

- **Telegram Bot API** — `getUpdates` long polling. `get_webhook_info().pending_update_count`
  is the only signal that says "I am holding your messages". The
  pending-update window is **24 hours**.
- **`<hermes_home>/state/telegram_update_receipts_<bot_id>.json`** — the
  per-bot receipt file that makes a preserved queue safe (no double-reply).
- **Distinct bot tokens per profile** — plus the per-token platform lock
  that refuses a second poller on the same token.
- **`gateway/config_loader.py`** — promotes a root-level platform block's
  non-typed keys into `PlatformConfig.extra`.
- **`plugins/platforms/telegram/update_admission.py`** — the receipt
  mechanism.
- **`agent/` turn machinery** — session turn leases and the delivery ledger
  govern whether a delivered message gets answered, independently of
  whether it was delivered.

## See Also

- `Homelab/20-Infrastructure/Hermes/hermes-gateway.md` (Obsidian vault) —
  the operator-facing mirror of this page: gateway lifecycle, systemd
  watchdog, crash forensics, and the full troubleshooting runbook.
- `tests/gateway/test_telegram_queued_update_redelivery.py` — the
  redelivery-counter contract and the **simulated-stall-during-a-DM**
  regression: the message is redelivered and answered, not dropped.
- `tests/gateway/test_telegram_cold_boot_queue.py` — the cold-boot
  preserve/drop contract.
- `tests/gateway/test_telegram_conflict.py` — the conflict-retry contract.
- `plugins/platforms/telegram/adapter.py` — the cold-boot decision
  (`_cold_boot_drop_pending`) and the redelivery counter
  (`_arm_queued_update_redelivery`, `_count_queued_update_redelivery`).
- `plugins/platforms/telegram/update_admission.py` — the per-bot receipt
  file.
- `Homelab/50-Agent-Memory/Friday/2026-10-29-telegram-cold-boot-discarded-bryan-dms.md` —
  the memory card for the original incident.
- `Homelab/50-Agent-Memory/Shared/2026-08-29-doc-in-commit-protocol` — why
  this page ships with the code it describes.

## Change History

| Date | Change | Commit |
|---|---|---|
| 2026-11-29 | **Corrected the redelivery counter.** It armed on every cold boot and never disarmed, so the first update of any kind after a restart was claimed as a redelivery — 23 claims against 3 real stall episodes in the live journal, 21 of them for a single ordinary inbound DM. The counter now compares Telegram's server-side send time against the instant of the preserving connect, so only provably-queued updates are counted; an ordinary message after a routine restart produces no line. The episode closes on the first empty poll and reports the full total. Regression test added for the false-positive path. | kanban `t_ab25bd5a` (review round 1), branch `fix/telegram-queued-redelivery-t_ab25bd5a` |
| 2026-11-29 | Landed the redelivery counter and the stall-during-a-DM regression test on `canonical-deploy-live`. The counter was live in the working tree but **uncommitted**, so a checkout or deploy would have silently lost it. This page ships with that commit. | kanban `t_ab25bd5a`, branch `fix/telegram-queued-redelivery-t_ab25bd5a` |
| 2026-10-29 | Cold boot preserves Telegram's pending queue; conflict recovery no longer discards it; stalled redelivery is logged instead of being silent. | `9684574a6c` (`fix/telegram-dm-drop-pending-t_ab25bd5a`) |
