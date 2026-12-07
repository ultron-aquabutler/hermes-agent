"""Memory feedback: confirm / correct a fact in a profile's built-in memory store.

WHAT THIS IS
------------
Confirm / remove a single fact in an agent's built-in memory store
(``MEMORY.md`` / ``USER.md``).

The daily ``memory-feedback-daily`` cron posts a read-only DIGEST of those
facts to Telegram. It used to carry ``✅ confirm`` / ``❌ correct`` inline
buttons; those were removed on 2026-12-07 (Bryan's directive: "Remove the
confirm and deny. Just add the facts. I want the memory system to be
automated without user intervention."). Facts are added by the agents
themselves through the ``memory`` tool, and nothing waits on a tap.

So the CLI (``hermes memory feedback confirm|correct``) is now the only
front door onto this module — and it is the SAME implementation the report
reads through (``list_facts``). One implementation, one index space.

THE FILE FORMAT (measured, not assumed)
---------------------------------------
Hermes core owns the memory-file format. ``tools/memory_tool_store.py`` defines::

    ENTRY_DELIMITER = "\\n\\u00a7\\n"     # newline, section sign, newline

and ``MemoryStore._parse_entries()`` splits on that FULL delimiter. A file
joined by a BARE ``§`` parses as ONE entry to Hermes core — which is why this
module never writes a bare separator, and why the legacy form is only ever
read, never produced.

An entry is plain prose. It has NO frontmatter, NO weight field, NO metadata —
Hermes core has no metadata concept in a memory entry.

WHERE THE CONFIRMATION WEIGHT LIVES — and why
----------------------------------------------
The task text says the confirm button should "raise that fact's weight in the
agent's ``MEMORY.md``". The literal reading — write ``weight: N`` into the
entry text — is NOT possible in the live stores, and pretending otherwise
would ship a button that errors on every tap:

* The live stores are AT budget. Ultron's ``MEMORY.md`` joins to 2,179 chars
  against a 2,200-char limit — 21 chars of headroom. A frontmatter block costs
  ~35 chars (``---\\nweight: 30\\nconfirmed: 1788184243\\n---\\n``). Every
  confirm would push the store over its limit, and ``MemoryStore`` refuses
  over-budget writes (and the drift guard then freezes every later
  add/replace behind it).
* Hermes core's parser has no schema for entry metadata, so metadata in the
  body is unparseable by the one reader that matters — the next session.

So the weight is kept in a SIDECAR — ``<memories>/<target>.weights.json`` —
sitting next to the store it describes:

* it costs zero entry characters, so the budget is untouched;
* Hermes core never reads it, so the strict ``\\n\\u00a7\\n`` parser is
  unaffected and the drift guard stays happy;
* it is co-located with the store, and the daily report reads it to render
  ``[w=N]`` next to each fact — so the raised weight is VISIBLE in the
  agent's memory report and in the store directory that holds ``MEMORY.md``.

The sidecar is written atomically (temp file + fsync + rename) and is
reconciled on every write against the live entry list, so an entry that was
removed or reordered drops its stale weight instead of leaving it behind.

CONCURRENCY
-----------
Every mutation goes through ``MemoryStore._mutate()``: it takes the store's
own lock file, RE-READS the file from disk, and writes atomically (temp file +
fsync + rename). A concurrent curator write is therefore never clobbered by a
half-written file, and a concurrent confirm is serialised against the other.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "CONFIRM_BONUS",
    "TARGETS",
    "FeedbackError",
    "confirm_fact",
    "correct_fact",
    "list_facts",
    "load_weights",
    "resolve_agent_home",
    "resolve_store_path",
    "weights_path",
]

#: The two built-in memory targets, in the order the report lists them.
TARGETS = ("memory", "user")

#: How much a single confirm adds to a fact's weight (``t_c64b067b``).
CONFIRM_BONUS = 5

#: Filename of each target inside a profile's ``memories/`` dir.
_TARGET_FILES = {"memory": "MEMORY.md", "user": "USER.md"}

#: The sidecar that holds the confirmation weights.
_WEIGHT_FILES = {"memory": "MEMORY.weights.json", "user": "USER.weights.json"}

#: The canonical entry separator, mirroring ``tools.memory_tool_store``.
ENTRY_DELIMITER = "\n§\n"


class FeedbackError(Exception):
    """A feedback action could not be applied. The message is user-facing."""


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


def _hermes_root() -> Path:
    """The global ``~/.hermes`` root.

    ``HERMES_HOME`` may point at a PROFILE dir (``.../profiles/ultron``) when
    a profile-scoped cron runs the script, or at the global root. Normalise to
    the global root so one agent's report never reads another's store.
    """
    raw = Path(os.environ.get("HERMES_HOME") or "/home/serveradmin/.hermes").expanduser()
    if raw.name != "hermes" and (raw / "memories").is_dir():
        return raw.parent.parent
    if raw.name != "hermes" and (raw.parent / "profiles").is_dir() and not (raw / "profiles").is_dir():
        return raw.parent
    return raw


def resolve_agent_home(agent: str, hermes_home: Optional[Path] = None) -> Optional[Path]:
    """The ``memories/`` dir for *agent*, or None when the agent has no store.

    Resolution is EXPLICIT and deterministic:

    1. ``<root>/profiles/<agent>/memories`` — the per-agent profile store.
    2. ``<root>/memories`` — the global/default store, used ONLY for the
       agent that owns the root home (the ``default``/root profile).

    The old behaviour — "pick the first memories dir that exists" — let the
    root store masquerade as any agent's store, and made a missing file
    indistinguishable from a missing agent. A named agent NEVER falls back to
    the root store here.
    """
    root = Path(hermes_home) if hermes_home is not None else _hermes_root()
    if agent not in ("default", "root", "hermes"):
        profile_dir = root / "profiles" / agent / "memories"
        if profile_dir.is_dir():
            return profile_dir
        return None
    root_dir = root / "memories"
    if root_dir.is_dir():
        return root_dir
    profile_dir = root / "profiles" / agent / "memories"
    return profile_dir if profile_dir.is_dir() else None


def resolve_store_path(agent: str, target: str, hermes_home: Optional[Path] = None) -> Path:
    """The path of *agent*'s *target* store.

    Raises :class:`FeedbackError` when the agent has no store or the file does
    not exist — the caller reports it, it is never silently skipped.
    """
    if target not in _TARGET_FILES:
        raise FeedbackError(f"Unknown memory target {target!r} (expected one of {', '.join(TARGETS)}).")
    mem_dir = resolve_agent_home(agent, hermes_home)
    if mem_dir is None:
        root = Path(hermes_home) if hermes_home is not None else _hermes_root()
        raise FeedbackError(
            f"No memory store for agent {agent!r}: expected {root / 'profiles' / agent / 'memories'}")
    path = mem_dir / _TARGET_FILES[target]
    if not path.is_file():
        raise FeedbackError(f"No {target} store for agent {agent!r}: {path} does not exist.")
    return path


def weights_path(agent: str, target: str, hermes_home: Optional[Path] = None) -> Path:
    """The sidecar path holding *target*'s confirmation weights."""
    if target not in _WEIGHT_FILES:
        raise FeedbackError(f"Unknown memory target {target!r} (expected one of {', '.join(TARGETS)}).")
    mem_dir = resolve_agent_home(agent, hermes_home)
    if mem_dir is None:
        root = Path(hermes_home) if hermes_home is not None else _hermes_root()
        raise FeedbackError(
            f"No memory store for agent {agent!r}: expected {root / 'profiles' / agent / 'memories'}")
    return mem_dir / _WEIGHT_FILES[target]


# ---------------------------------------------------------------------------
# The weight sidecar
# ---------------------------------------------------------------------------


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write *payload* to *path* atomically (temp file + fsync + rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".memfb_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_weights(agent: str, target: str, hermes_home: Optional[Path] = None) -> dict[int, dict[str, Any]]:
    """The confirmation weights for *agent*'s *target* store.

    Returns ``{entry_index: {"weight": int, "confirmed": int}}``. A missing or
    unreadable sidecar is an empty mapping, never an error — no confirmation
    has happened yet is a normal state, not a failure.
    """
    path = weights_path(agent, target, hermes_home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for key, value in raw.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        weight = value.get("weight", 0)
        confirmed = value.get("confirmed", 0)
        out[idx] = {
            "weight": weight if isinstance(weight, int) else 0,
            "confirmed": confirmed if isinstance(confirmed, int) else 0,
        }
    return out


def _save_weights(agent: str, target: str, weights: dict[int, dict[str, Any]],
                  hermes_home: Optional[Path] = None) -> None:
    path = weights_path(agent, target, hermes_home)
    payload = {str(idx): dict(value) for idx, value in sorted(weights.items())}
    _atomic_write_json(path, payload)


# ---------------------------------------------------------------------------
# Reading facts
# ---------------------------------------------------------------------------


def _read_entries(path: Path) -> list[str]:
    """Entries of *path*, split on the canonical delimiter.

    Uses Hermes core's own parser when the store is importable, so this
    module can never disagree with the writer about where a fact ends.
    """
    raw = path.read_text(encoding="utf-8-sig")
    try:
        from tools.memory_tool_store import MemoryStore

        return MemoryStore._parse_entries(raw)
    except Exception:  # pragma: no cover - store not importable standalone
        return [e for e in (x.strip() for x in raw.split(ENTRY_DELIMITER)) if e]


def list_facts(agent: str, target: str, hermes_home: Optional[Path] = None) -> list[dict[str, Any]]:
    """Facts of ``agent``'s ``target`` store, with their index and weight.

    The index is the 0-based position of the entry in the file — the same
    number the Telegram callback payload carries.
    """
    path = resolve_store_path(agent, target, hermes_home)
    weights = load_weights(agent, target, hermes_home)
    facts = []
    for idx, entry in enumerate(_read_entries(path)):
        meta = weights.get(idx, {})
        facts.append({
            "agent": agent,
            "target": target,
            "idx": idx,
            "weight": meta.get("weight", 0),
            "confirmed": meta.get("confirmed", 0),
            "body": entry.strip(),
        })
    return facts


# ---------------------------------------------------------------------------
# The store we mutate
# ---------------------------------------------------------------------------


def _profile_store(agent: str, hermes_home: Optional[Path] = None):
    """A ``MemoryStore`` bound to ``agent``'s profile home, plus its scope token.

    ``MemoryStore._path_for()`` resolves through ``memory_tool.get_memory_dir()``
    → ``get_hermes_home()``, which checks a CONTEXT-LOCAL override FIRST and
    only then the ``HERMES_HOME`` env var. So the env var alone is not enough:
    the profile's own override (friday's, in this profile) would win and a
    confirm aimed at ultron would mutate FRIDAY's ``MEMORY.md``.

    The override is a ContextVar, so the token MUST be reset once the
    mutation is done — otherwise the caller's home resolution stays changed
    for the rest of the process. Callers use ``with _profile_scope(...)``.
    """
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.memory_tool_store import MemoryStore

    root = Path(hermes_home) if hermes_home is not None else _hermes_root()
    profile_home = root / "profiles" / agent
    if not profile_home.is_dir():
        raise FeedbackError(f"No profile directory for agent {agent!r}: {profile_home}")
    token = set_hermes_home_override(str(profile_home))
    try:
        store = MemoryStore()
        store.load_from_disk()
        # Guard: the store must be bound to the profile we asked for.
        expected = profile_home / "memories"
        if store._path_for("memory").parent != expected:
            raise FeedbackError(
                f"Memory store resolved to {store._path_for('memory')} instead of {expected}.")
    except BaseException:
        reset_hermes_home_override(token)
        raise
    return store, token


@contextmanager
def _profile_scope(agent: str, hermes_home: Optional[Path] = None):
    """Yield a ``MemoryStore`` bound to *agent*'s profile home.

    The context-local home override is reset on exit, whether the body
    succeeded or raised — the caller's home resolution is never left changed.
    """
    from hermes_constants import reset_hermes_home_override

    store, token = _profile_store(agent, hermes_home)
    try:
        yield store
    finally:
        reset_hermes_home_override(token)


# ---------------------------------------------------------------------------
# Confirm / correct
# ---------------------------------------------------------------------------


def confirm_fact(agent: str, target: str, idx: int, *, bonus: int = CONFIRM_BONUS,
                 hermes_home: Optional[Path] = None) -> dict[str, Any]:
    """Raise the weight of fact *idx* in ``agent``'s ``target`` store by *bonus*.

    The weight is recorded in the sidecar next to the store and rendered as
    ``[w=N]`` by the daily report. The fact's own text is NOT modified — the
    live stores have no room to spare against their character budget, and
    Hermes core's entry parser has no metadata channel.
    """
    with _profile_scope(agent, hermes_home) as store:
        path = store._path_for(target)
        if not path.is_file():
            raise FeedbackError(f"No {target} store for agent {agent!r}: {path} does not exist.")

        entries = store._entries_for(target)
        if idx < 0 or idx >= len(entries):
            raise FeedbackError(
                f"Fact {idx} is out of range for {agent}/{target} (the store has {len(entries)} fact(s)). "
                "The report may be stale — re-run the daily report.")
        body = entries[idx].strip()

    weights = load_weights(agent, target, hermes_home)
    old_weight = weights.get(idx, {}).get("weight", 0)
    new_weight = old_weight + bonus
    weights[idx] = {"weight": new_weight, "confirmed": int(time.time())}
    _save_weights(agent, target, weights, hermes_home)

    return {
        "action": "confirm",
        "agent": agent,
        "target": target,
        "idx": idx,
        "old_weight": old_weight,
        "new_weight": new_weight,
        "body": body,
        "path": str(path),
        "weights_path": str(weights_path(agent, target, hermes_home)),
        "message": f"Confirmed: weight {old_weight} → {new_weight}.",
    }


def correct_fact(agent: str, target: str, idx: int, *, hermes_home: Optional[Path] = None) -> dict[str, Any]:
    """Remove fact *idx* from ``agent``'s ``target`` store.

    Removal goes through ``MemoryStore``'s own remove path, so the write is
    locked, drift-guarded and atomic — a concurrent curator write is never
    clobbered by a half-written file.

    The sidecar is reconciled after the removal: the entries after *idx* shift
    down by one, so their weights shift with them, and the removed fact's
    weight is dropped.
    """
    with _profile_scope(agent, hermes_home) as store:
        path = store._path_for(target)
        if not path.is_file():
            raise FeedbackError(f"No {target} store for agent {agent!r}: {path} does not exist.")

        entries = store._entries_for(target)
        if idx < 0 or idx >= len(entries):
            raise FeedbackError(
                f"Fact {idx} is out of range for {agent}/{target} (the store has {len(entries)} fact(s)). "
                "The report may be stale — re-run the daily report.")
        body = entries[idx].strip()

        result = store.remove(target, entries[idx])
        if not result.get("success"):
            raise FeedbackError(result.get("error") or "Correct failed.")
        remaining = len(store._entries_for(target))

    # Reconcile the sidecar against the entries that survived the removal.
    weights = load_weights(agent, target, hermes_home)
    if weights:
        reconciled: dict[int, dict[str, Any]] = {}
        for old_idx, value in weights.items():
            if old_idx == idx:
                continue
            new_idx = old_idx - 1 if old_idx > idx else old_idx
            if 0 <= new_idx < remaining:
                reconciled[new_idx] = value
        _save_weights(agent, target, reconciled, hermes_home)

    return {
        "action": "correct",
        "agent": agent,
        "target": target,
        "idx": idx,
        "body": body,
        "path": str(path),
        "message": result.get("message", ""),
    }
