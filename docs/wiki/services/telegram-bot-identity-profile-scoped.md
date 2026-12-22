# Telegram Bot Identity — Profile-Scoped Token Resolution (t_43eff563 / t_8910ef7b / t_380891bd / t_02ebb908)

> Wiki page for the cross-profile Telegram bot-identity fix.
>
> Status: **MERGED INTO `canonical-deploy-live` — the tree the gateway executes.
> NOT YET ACTIVE IN THE RUNNING GATEWAY** (a restart is required, and a restart
> is human-gated).
>
> The fix is commit `5fd18e5579e7fc3cd0a8971f24c61e5dc2626ec3` on
> `canonical-deploy-live` (PHASE 2, card `t_8910ef7b`), pushed to the fork's
> `canonical-deploy-live`. It was rebased onto the tip of the remote
> `canonical-deploy-live` (which carried the sibling `t_ab25bd5a` queue-redelivery
> work) and re-verified on the rebased tree.
>
> The eleven files are **byte-identical** to the phase-3 commit `9ba3296b9c`
> (`fix/telegram-bot-identity-phase3-t_380891bd-live`), which was itself byte-identical
> in its five source files to the original `55184077da` — and to the pre-rebase
> PHASE 2 commit `c8139be7a1`, which is preserved on
> `fix/telegram-bot-token-scope-p2-t_8910ef7b`. Only `plugins/platforms/telegram/adapter.py`
> differs between `c8139be7a1` and the landed commit, and that difference is
> entirely the sibling `t_ab25bd5a` work — the fix's own hunks are identical.
>
> Regression on the landed tree: `tests/tools/test_telegram_bot_identity_profile_scoped.py`
> + `tests/gateway/test_telegram_outbound_bot_id_logged.py` -> **24 passed**, and
> **RED verified on the unfixed base**: the same two files against `canonical-deploy-live`
> @ `62fe4a0973` (pre-fix) -> **17 failed, 7 passed**.
>
> Obsidian mirror: `Homelab/10-Services/Services/telegram-bot-identity-profile-scoped.md`
> — the vault copy is the canonical published page and carries the same content.

## Overview

A **default-profile** worker posted to Telegram using **Ultron's bot token**, so a
message that should have read as "Vision said X" reached Bryan as "Ultron said X".

That breaks the **Identity Lock** — the rule that each bot speaks only as itself. Once
two bots can post to the same chat under the same identity, every message in that chat
is ambiguous, and no later audit can tell the two apart.

Two **independent** credential leaks put a sibling profile's token where the send path
could see it. Both were necessary for the observed mis-post, and both had to be closed.

### Leak A — a routed cron fire poisons the shared process environment

A routed cron fire calls `load_hermes_dotenv(hermes_home=<sibling>)`. The multiplex
guard in `hermes_cli/env_loader.py` decided whether that load may write into the
**process-global** `os.environ`:

```python
# hermes_cli/env_loader.py:685  (LIVE branch, still present)
if (is_multiplex_active() and get_hermes_home_override() is not None
        and (home_path.resolve() != launch_home or get_hermes_home().resolve() != launch_home)):
```

The guard requires `get_hermes_home_override() is not None`. A routed fire never
installs a home override — `cron/scheduler.py::_install_fire_secret_scope` calls
`set_multiplex_context(True)` and installs a **secret scope**, not a `HERMES_HOME`
override. So the clause was false, the guard did not fire, and the routed sibling's
`.env` was written into the shared `os.environ` with `override=True`.

Every later resolution that reads `os.environ` (any consumer with no secret scope
bound — including `gateway/config.py::_getenv`) then answered with the **routed**
profile's credential. A default-profile worker in that same process built its Telegram
adapter with Ultron's token.

> Live's own comment at `env_loader.py:679-680` already names the routed-cron-fire
> case — and the guard still required the one thing a routed fire does not set.

### Leak B — the cluster `secrets.command` bulk source overwrites the profile's own token

The root profile's `config.yaml` enables a cluster-level secret source:

```yaml
secrets:
  command:
    enabled: true
    override_existing: true
```

A **bulk** source (`secrets.command`) returns **one** value per process. That value
belongs to exactly one profile. With `override_existing: true` it overwrote the
launch profile's own `.env` token, so the *ambient* `os.environ` held a sibling's bot
token even with no routed fire involved.

`agent/secret_scope.build_profile_secret_scope` already applied the right rule
(a profile's own `.env` wins) — but only for the **per-profile scope** path. The
**process-global** path did not, so the two paths disagreed about the same credential.

### The consumer link

```
gateway/config.py::load_gateway_config()
  -> _apply_env_overrides(config)
     -> gateway/config_env.py
        -> gateway/config.py::_getenv(name)
           -> os.environ.get(name)          # when no secret scope is bound
  -> config.platforms[Platform.TELEGRAM].token
     -> plugins/platforms/telegram/adapter.py -> Bot(token) -> api.telegram.org/bot<id>/sendMessage
```

`os.environ` is shared by every profile in the process. That single fact is what turns
both leaks into a mis-post.

## Architecture

### Before (live, pre-fix HEAD `62fe4a0973`)

```
  routed cron fire (sibling)
        |
        v
  load_hermes_dotenv(hermes_home=<sibling>)
        |  guard needs get_hermes_home_override() -> None  ==>  DOES NOT FIRE
        v
  sibling's .env  --override=True-->  os.environ   [LEAK A]
        |
        |  cluster secrets.command (bulk, one value per process)
        |  override_existing: true
        v
  os.environ[TELEGRAM_BOT_TOKEN] = a sibling's token   [LEAK B]
        |
        v
  gateway/config.py::_getenv  ->  os.environ.get("TELEGRAM_BOT_TOKEN")
        |
        v
  TelegramAdapter -> Bot(token) -> posts as the WRONG bot
```

### After

```
  routed cron fire (sibling)
        |
        v
  load_hermes_dotenv(hermes_home=<sibling>)
        |  guard keys on the ROUTED TARGET home, not on an override a fire never sets
        v
  SKIPPED - the sibling's .env never reaches os.environ        [LEAK A CLOSED]

  cluster secrets.command (bulk)
        |
        |  a bulk source may not override a name the profile's own .env defines
        v
  "kept the profile's own .env value" - skipped_existing         [LEAK B CLOSED]

  gateway/config.py::_reassert_profile_scoped_tokens(config, home)
        |
        |  the profile's own .env is authoritative for the platform-identity credential
        v
  config.platforms[TELEGRAM].token = THIS profile's token

  tools/telegram_identity.py::resolve_profile_bot_token(token)
        |
        |  refuse to borrow another profile's bot; log which bot posted
        v
  send proceeds only under the CALLING profile's own bot
```

### Files

| File | Role |
|---|---|
| `hermes_cli/env_loader.py` | The multiplex guard: keys on the routed **target** home instead of a home override a routed fire never sets. Closes Leak A. |
| `agent/secret_sources/registry.py` | A **bulk** source may not override a name the profile's own `.env` defines. Placeholder values (`__SOURCE_MANAGED__`) stay source-managed. Closes Leak B. Reports one line per source, and only for a credential where the two sides actually disagree. |
| `gateway/config.py` | `_reassert_profile_scoped_tokens()` — re-asserts the profile's own `.env` token for the platform-identity credentials after the ambient env overrides. |
| `tools/telegram_identity.py` | **New.** Resolves the bot token for the **calling** profile; refuses to borrow another profile's bot; records which bot posted. |
| `plugins/platforms/telegram/standalone.py` | The one-shot send path: resolve the token before anything is sent; log the bot id on every send. |
| `plugins/platforms/telegram/adapter.py` | The **gateway** send path (cron delivery, gateway replies, media, drafts) — logs the bot id on every outbound send. |
| `tools/audit_telegram_bot_identity.py` | **New.** Audits retained logs for sends made under the wrong bot. |
| `tests/tools/test_telegram_bot_identity_profile_scoped.py` | The credential-scoping regression tests. |
| `tests/gateway/test_telegram_outbound_bot_id_logged.py` | The bot-id-logging regression tests. |

> **Note on `tools/send_message_senders.py`:** the original PHASE 3 commit
> (`55184077da`) patched the Telegram send inside `tools/send_message_senders.py`.
> Live has since moved the Telegram send into the plugin
> (`plugins/platforms/telegram/standalone.py`), so that file no longer contains a
> Telegram send and the port adapts the same change to the plugin. The port's
> `tools/send_message_senders.py` is therefore **identical to live** — deliberately.

## Operation

Nothing to run. The fix is a library change; it takes effect when the tree that
contains it is the tree the gateway executes.

### Verifying the fix is live

```bash
cd /home/serveradmin/.hermes/hermes-agent
git rev-parse canonical-deploy-live                     # expect the live HEAD

# Leak A closed: the guard keys on the routed TARGET home. Match the CODE, not the
# comment that names the old clause:
grep -n "routed_target = home_path.resolve() != launch_home" hermes_cli/env_loader.py
                                                       # expect a match

# Leak B closed: a bulk source may not override the profile's own .env credential
grep -n "bulk_cannot_override" agent/secret_sources/registry.py   # expect a match

# The profile's own token wins for the platform-identity credential
grep -n "_reassert_profile_scoped_tokens" gateway/config.py      # expect a match

# The bot id is logged on every outbound send
grep -n "sent via bot" tools/telegram_identity.py                # expect a match
```

A gateway **restart** is required for the change to affect running sessions. A restart
tears down the unit cgroup and kills in-flight workers, so it is a **human-gated** step
requiring Bryan's explicit permission — it is not part of this change.

## Configuration

No configuration is added or changed by this fix. It makes the **existing**
configuration behave as documented:

- The profile's own `.env` is authoritative for any key it defines (the rule
  `agent.secret_scope.build_profile_secret_scope` already applied to the per-profile
  scope; the process-global path now applies it too).
- A bulk `secrets.command` source returns one value per process, so it may not own a
  per-profile credential.

The bot id is **not** a secret (the token is) — it is logged so that "which bot spoke?"
is answerable from a log line.

## Troubleshooting

### "Which bot posted this?"

```bash
grep -h "sent via bot" ~/.hermes/logs/gateway.log ~/.hermes/profiles/*/logs/*.log
```

Before this fix the only way to answer was to count `bot<id>/sendMessage` URLs in the
httpx request lines — which is exactly how the original mis-post went unnoticed for a
day. `tools/audit_telegram_bot_identity.py` automates that reading and is explicit
about what the retained logs **cannot** prove.

### The audit reports "0 outbound calls seen" — is that good news?

**No — it means the retained logs do not record outbound bot ids at all.** The httpx
request line (`POST https://api.telegram.org/bot<id>:<token>/sendMessage`) is only
present in a log whose logging captures it. "No bot id in this log" means "this log
does not record outbound bot ids", **not** "no mis-post happened". The fix exists
because that blind spot is what made the original incident invisible.

### A send was refused with "Telegram send refused: ..."

`tools/telegram_identity.resolve_profile_bot_token()` refuses a send that would go out
under another profile's bot. The refusal means the calling profile could not resolve
**its own** token. Check that the profile's own `.env` defines `TELEGRAM_BOT_TOKEN`
(or that its per-profile secret scope resolves it) — do **not** work around it by
copying a sibling's token in.

### "kept the profile's own .env value" in the source log

That is the Leak B fix working, not an error. The bulk source offered a value for a
credential the profile's own `.env` already defines; the profile's value won. The
message names the credential, never its value.

**One line per source, and only for a real divergence.** The guard reports a
credential only when the bulk source offered a **different** value than the
profile's `.env` holds — a divergence an operator may need to act on. When both
sides already agree the guard changed nothing, so it stays silent; a cluster-wide
helper overlapping a profile's whole `.env` used to print one near-identical
sentence per name (eight for a fleet profile), which trains operators to ignore
the line that matters. When something *is* contested, every contested credential
is named in a single sentence.

**A fleet-wide credential belongs to the vault, not to the profile's `.env`.**
The guard protects a *per-profile* credential (a bot token that differs between
profiles) from being aliased into another profile's runtime. It cannot protect a
credential that is identical everywhere — there is nothing to alias. A `.env` that
holds a *stale copy* of such a credential is what blocks the rotation from
reaching the profile.

Two ways to give the vault ownership of a name:

- **Do not put the value in the profile `.env` at all.** The vault is then the
  only source and its value always wins. The cost is that a vault outage leaves
  no fallback literal for that credential.
- **Write a `__<SOURCE>_MANAGED__` placeholder** in the profile `.env` instead of
  the value. A placeholder is explicitly *not* profile-owned, so the source owns
  the name and a rotation reaches the profile — while the `.env` still records
  that the profile expects that credential. The source then **overwrites the
  placeholder** with the real value at load time, so nothing sensitive is left on
  disk.

The placeholder form is the one to prefer: it keeps the `.env` self-describing
(which credentials this profile expects) without keeping the secret itself
local.

**Verified on the live fleet** (2026-12-22, profile `friday`): with
`OBSIDIAN_API_KEY`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USERS` written
as placeholders and no value stored locally, the loader resolved every one from
the vault — `TELEGRAM_BOT_TOKEN` from the per-profile path `/telegram/<profile>`,
which names the owner, so no local copy is needed to prove ownership. The
resolved values were byte-identical to that profile's own previous literals.

A profile whose credential has **no** per-profile vault path resolves to the
placeholder and stays unresolved rather than borrowing another profile's value —
the shared path is only emitted when it is byte-identical to the profile's own
`.env` literal, so with no literal there is nothing to prove ownership with and
the credential is simply absent. That is the fail-closed direction: no
cross-profile leak, and the missing credential is visible instead of silently
being someone else's.

Per-profile credentials stay in the profile `.env`: the profile's own value is
the authority for them, and the bulk source must not be able to replace it.

## Dependencies

- `agent.secret_scope` — `load_env_file`, `is_multiplex_active`, `build_profile_secret_scope`.
- `hermes_constants` — `get_hermes_home`, `get_hermes_home_override`, `get_process_hermes_home`.
- `cron.scheduler` — `_install_fire_secret_scope` (the routed-fire producer of Leak A).
- `gateway.config_env` — `_apply_env_overrides` (the ambient-env consumer).

## See Also

- `docs/wiki/services/duplicate-tool-call-ids.md` — the other live-branch port that
  needed the same "the fix is committed but not merged" treatment.
- `Homelab/50-Agent-Memory/Friday/2026-11-18-telegram-token-resolution-live-verification.md` —
  the PHASE 1 live-verification note, including the correction that the poisoned
  `os.environ` value was already unreachable by the scope-aware reader the send path
  uses (the leak is a latent hazard this page closes at the source).
- Cards: `t_43eff563` (the parent fix), `t_d7ea1581` (PHASE 1 — live verification),
  `t_8910ef7b` (PHASE 2 — the landed commit `5fd18e5579`),
  `t_380891bd` (PHASE 3 — the bot-id logging), `t_45fa4871` (the earlier, narrower
  attempt), `t_02ebb908` (this port's card).
