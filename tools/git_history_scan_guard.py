"""Guard against unbounded git history scans that trigger a promisor lazy-fetch storm.

A ``blob:none`` partial clone keeps only the blobs of the checked-out tree.  Any
history query that needs a blob it does not have (``git log --all --find-object``,
``git log --all -S'<text>'``, ``git log --all -G<regex>``) makes git fetch that blob
from the promisor remote, one network fetch per missing blob.  On a repo with
thousands of refs that is unbounded work, and it is exactly what leaked a
subprocess tree into the gateway cgroup on 2026-11-30 (see t_6d2ffed7):

    git log --all --format=%h --find-object=<hash> | head -1

walked a 2.2 GB pack twice (rchar 10.8 GB) while spawning a fresh
``git -c fetch.negotiationAlgorithm=noop fetch origin`` every ~20 s.  The scan
never finished, so the tree outlived the tool call that started it.

Two layers, both needed:

1. **Refusal** — a scan that cannot be bounded is refused with a message that
   names the bounded alternative, so the agent is not left guessing.
2. **Offline enforcement** — even a scan that slips through must not be able to
   spawn a fetch.  ``GIT_NO_LAZY_FETCH=1`` makes git fail the missing object
   instead of fetching it, which turns an unbounded network storm into a bounded
   local error.

The refusal is deliberately narrow: it fires on the *unbounded* shape (all refs
plus a blob-needing pickaxe) in a repo that is actually a partial clone.  A
bounded scan (``git log --since=``, a limited ref set, ``--no-pickaxe``) is left
alone, and a full clone is left alone.
"""

import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tools.terminal_tool")

# ``git log``/``git rev-list``/``git show`` — the history-reading commands whose
# pickaxe options need blobs.
_HISTORY_COMMANDS = ("log", "rev-list", "whatchanged")

# The pickaxe options that force git to read (and therefore fetch) blob content.
# ``--find-object=<sha>`` names an object directly; ``-S``/``-G`` scan blob
# content for a string/regex.  ``--raw``/``--name-only`` do not, so they are
# not in this set.
_PICKAXE_FLAGS = (
    "--find-object", "--find-object=", "-S", "-G", "--pickaxe-regex",
)

# Options that make the scan unbounded in *scope* (every ref).
_ALL_REF_FLAGS = ("--all", "--branches", "--tags", "--remotes", "--glob", "--exclude")

# Options that BOUND the scan.  Any one of these makes the query answerable
# from local objects only, so the guard stands down.
_BOUNDING_FLAGS = (
    "--since", "--until", "--after", "--before", "--max-count", "-n",
    "--author", "--committer", "--grep", "--no-pickaxe",
)

# A ref-ish limit: ``git log HEAD~100..``, ``git log <sha>..<sha>``.  A range with
# an explicit start AND end is bounded by the local history.
_RANGE_RE = re.compile(r"\b[0-9a-f]{7,40}\.\.[0-9a-f]{7,40}\b")

# ``git log -- path`` — a pathspec narrows the walk, but a pathspec does NOT stop
# git from fetching blobs for the commits it visits when a pickaxe is present.
# So a pathspec alone is not treated as bounding here.

_GIT_SUBCOMMAND_RE = re.compile(
    r"(?:^|[;&|]\s*|\bgit\s+)(?P<cmd>log|rev-list|whatchanged)\b(?P<rest>[^;&|]*)",
    re.IGNORECASE,
)

# A second git invocation in the same command line (``git log ... ; git fetch``).
_GIT_ANY_RE = re.compile(r"\bgit\s+(?P<cmd>[a-z][a-z0-9-]*)", re.IGNORECASE)


def _split_flags(rest: str) -> tuple[list[str], list[str]]:
    """Split a git subcommand's argument tail into (flags, positional words).

    Good enough for a guard: it only needs to know WHICH option families are
    present, not their exact values.  Quoted words are blanked so a string
    inside quotes (``-S"latch the store shut"``) is still attributed to its flag.
    """
    blanked = re.sub(r"'[^']*'", " ", rest)
    blanked = re.sub(r'"[^"]*"', " ", blanked)
    words = blanked.split()
    flags = [w for w in words if w.startswith("-")]
    positional = [w for w in words if not w.startswith("-")]
    return flags, positional


def _has_any(flags: list[str], prefixes: tuple[str, ...]) -> bool:
    for flag in flags:
        for prefix in prefixes:
            if flag == prefix or flag.startswith(prefix):
                return True
    return False


def _git_config_values(repo: Path, key: str) -> list[str]:
    """Values of *key* in *repo*'s config, read with ``git config --get-all``.

    ``git config`` is authoritative: it resolves the real config file (including
    the ``gitdir:`` pointer of a worktree), reads include files, and applies
    git's own parsing rules.  A hand-rolled regex over ``.git/config`` gets the
    key names wrong — the live repo records the partial-clone filter as
    ``remote.origin.partialclonefilter = blob:none`` (not
    ``extensions.partialclone``), and the section/key spelling varies by git
    version.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "config", "--get-all", key],
            capture_output=True, text=True, timeout=10, check=False,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("Could not read %s from %s: %s", key, repo, exc)
        return []
    if result.returncode != 0:
        return []
    return [(result.stdout or "").strip()]


def _is_partial_clone(repo: Path) -> bool:
    """True when *repo* is a partial clone with a promisor remote.

    A partial clone is a repo that has a *promisor* remote (the remote is
    trusted to serve objects on demand) AND a partial-clone filter (which
    objects are actually missing).  Both are required: a promisor remote with no
    filter still has every blob locally, and a filter without a promisor cannot
    lazily fetch anything.

    Two spellings are accepted for the filter, because git has used both:
      * ``extensions.partialclone = blob:none`` (git >= 2.26)
      * ``remote.<name>.partialclonefilter = blob:none`` (git >= 2.27)
    """
    if not any(v.lower() == "true" for v in _git_config_values(repo, "remote.origin.promisor")):
        # The promisor remote may not be named "origin".
        found_promisor = False
        for remote in ("origin", "upstream", "fork"):
            if any(v.lower() == "true" for v in _git_config_values(repo, f"remote.{remote}.promisor")):
                found_promisor = True
                break
        if not found_promisor:
            return False
    if _git_config_values(repo, "extensions.partialclone"):
        return True
    for remote in ("origin", "upstream", "fork"):
        if _git_config_values(repo, f"remote.{remote}.partialclonefilter"):
            return True
    return False


def _resolve_repo_root(start: Path) -> Optional[Path]:
    """The repository root at or above *start*, or None when there is none."""
    try:
        result = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10, check=False,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("Could not resolve the repository root: %s", exc)
        return None
    if result.returncode != 0:
        return None
    root = (result.stdout or "").strip()
    return Path(root) if root else None


def _candidate_roots(command: str, cwd: Path) -> list[Path]:
    """Repository roots that a ``git`` invocation in this command could touch.

    The command may ``cd`` first (``cd /some/repo && git log --all ...``), so
    every path-like token in the command is probed as a possible repository
    root, alongside the command's own cwd.
    """
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path) -> None:
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        key = str(resolved)
        if key in seen:
            return
        seen.add(key)
        roots.append(resolved)

    _add(cwd)
    for token in re.findall(r"(?:/[^\s;&|'\"()]+)+", command):
        try:
            _add(Path(token))
        except (OSError, ValueError):
            continue
    return roots


def find_unbounded_history_scan(command: str, cwd: Path) -> Optional[dict]:
    """Describe the unbounded history scan in *command*, or None when there is none.

    A scan is flagged when ALL of these hold:
      * the command reads history (``git log``/``rev-list``/``whatchanged``),
      * it spans every ref (``--all``/``--branches``/``--tags``/``--remotes``),
      * it needs blob content (``--find-object``/``-S``/``-G``),
      * it is not bounded by a scope limit (``--since``/``--until``/``--max-count``/
        an explicit range),
      * the repository is a partial clone with a promisor remote.

    The last condition is what makes this a *network* hazard rather than merely
    a slow one.
    """
    if "git" not in command:
        return None

    for match in _GIT_SUBCOMMAND_RE.finditer(command):
        cmd = match.group("cmd").lower()
        rest = match.group("rest")
        flags, positional = _split_flags(rest)
        if not _has_any(flags, _ALL_REF_FLAGS):
            continue
        if not _has_any(flags, _PICKAXE_FLAGS):
            continue
        if _has_any(flags, _BOUNDING_FLAGS):
            continue
        if _RANGE_RE.search(rest):
            continue
        # ``--no-pickaxe`` is in _BOUNDING_FLAGS; also honour it when it appears
        # after the pickaxe (git takes the last occurrence).
        if "--no-pickaxe" in flags:
            continue
        for root in _candidate_roots(command, cwd):
            repo = _resolve_repo_root(root)
            if repo is None:
                continue
            if not _is_partial_clone(repo):
                continue
            return {
                "repo": str(repo),
                "subcommand": cmd,
                "flags": sorted(set(flags)),
            }
    return None


def _bounded_alternative() -> str:
    return (
        "Use a bounded query instead: scope the scan to a ref range or a date "
        "window (for example `git log --since='2 weeks ago' -- <path>`), cap it "
        "with `--max-count`, drop `--all` in favour of an explicit ref, or use "
        "`--no-pickaxe` when the commit list alone is enough."
    )


def git_history_scan_block(
    *, command: str, cwd: "str | Path", workdir: Optional[str] = None,
) -> Optional[str]:
    """Refuse an unbounded git history scan in a partial clone.

    Returns the blocked-result JSON when the command must not run, else None.
    """
    base = Path(workdir) if workdir else Path(str(cwd))
    try:
        hit = find_unbounded_history_scan(command, base)
    except Exception as exc:
        logger.debug("git history scan guard failed open: %s", exc)
        return None
    if hit is None:
        return None
    logger.warning(
        "Blocked unbounded git history scan in a partial clone (repo=%s, flags=%s)",
        hit["repo"], ",".join(hit["flags"]),
    )
    return (
        "Blocked: unbounded git history scan in a partial clone. "
        f"`git {hit['subcommand']} {' '.join(hit['flags'])}` in {hit['repo']} would "
        "make git lazily fetch every missing blob from the promisor remote, one "
        "network fetch per blob — unbounded work that can outlive the tool call "
        "and charge the gateway's memory budget. " + _bounded_alternative()
    )


def lazy_fetch_env_guard() -> dict[str, str]:
    """Environment that forbids git from lazily fetching a missing blob.

    ``GIT_NO_LAZY_FETCH=1`` (git >= 2.36) makes a missing promisor object a
    hard error instead of a network fetch.  It is injected into every git
    invocation so that a scan which slips past the refusal cannot start a
    fetch storm.  Older git ignores the variable, which is why the refusal
    above is the primary defence and this is the backstop.
    """
    return {"GIT_NO_LAZY_FETCH": "1"}
