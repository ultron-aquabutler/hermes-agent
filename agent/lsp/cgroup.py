"""Move a language server OUT of the gateway's cgroup, into its own scoped unit.

A language server is a THIRD-PARTY PROGRAM (pyright, tsserver, gopls) that Hermes
starts on the operator's behalf. It is not gateway state, but it is charged
against the gateway's ``memory.high`` / ``memory.max`` because it is spawned as a
plain child of the gateway process and therefore inherits the gateway's service
cgroup.

That coupling is what killed the gateway on 2026-11-11 (t_2dfa12f1, t_6b5fe961):

    unbounded LSP servers inside hermes-gateway.service
      -> the gateway's working set exceeds ``memory.high``
      -> continuous reclaim starves the event loop
      -> gateway/shutdown_watchdog.py fires and the gateway SIGKILLs ITSELF

Bounding the client COUNT (manager.py) and the V8 heap (servers.py) limit how big
the damage can be, but they do not change WHERE the memory is charged. A single
pathological index can still push a scoped client past the budget, and the
budget it eats is the messaging control plane's.

This module puts each language server in its own ``systemd-run --user --scope``
transient unit, exactly like the terminal tool already does for the commands an
agent runs (see :func:`tools.process_registry._build_systemd_scope_argv`). The
scope gets its own ``MemoryMax``, so:

* the gateway's ``memory.high`` / ``memory.max`` budget is no longer spent on
  language servers at all, and
* a runaway server is killed by ITS OWN unit's limit instead of pushing the
  gateway into reclaim.

Every step degrades safely. If the user bus is unavailable, ``systemd-run`` is
missing, or the scope cannot be created, the server is spawned UNSCOPED — the
previous behaviour — rather than not at all. A language server that cannot run
is a far worse outcome than one that runs unisolated.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Mapping, Optional, Sequence, cast

logger = logging.getLogger(__name__)

# The scope's own memory ceiling (MiB). A language server indexes a source tree
# and holds it in memory; this is a ceiling on that, not a target. It matches
# the V8 old-space cap applied in ``servers.apply_node_heap_cap`` so the two
# bounds agree: a Node server hits its V8 ceiling first, and the scope ceiling
# is the backstop for servers that are not Node-based.
DEFAULT_SCOPE_MEMORY_MAX_MB = 1024

# Unit name prefix. Scopes are transient and ``--collect``-ed, so they vanish
# when the server exits; the name is only for ``systemctl --user status`` while
# one is alive.
_SCOPE_UNIT_PREFIX = "hermes-lsp"

# The cgroup path of the live gateway unit, and this process's own cgroup path.
# Both are cached for a short TTL: they are consulted on every spawn, and both
# change only when the unit is restarted.
_CGROUP_CACHE_TTL_SECONDS = 30.0

_gateway_cgroup_cache: tuple[float, Optional[str]] | None = None
_scope_available_cache: tuple[float, bool] | None = None


class _AutoHost:
    """Sentinel: "look the host's RAM up now".

    ``None`` already means "the host's RAM is unknown", which is a DIFFERENT
    question from "not supplied yet". Using one value for both would make
    "unknown host RAM" silently fall back to a real measurement — the exact
    "never invent a number" failure this module exists to avoid.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<auto-host>"


_AUTO_HOST = _AutoHost()


def _enclosing_cgroup_path() -> Optional[str]:
    """This process's own cgroup path (the v2 unified ``0::`` line), or None."""
    try:
        from pathlib import Path

        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            if line.startswith("0::"):
                return line.partition("::")[2].strip() or None
    except OSError:
        pass
    return None


def _gateway_unit_cgroup_path() -> Optional[str]:
    """The cgroup path of the live ``hermes-gateway.service`` unit, or None."""
    global _gateway_cgroup_cache
    import time

    now = time.monotonic()
    cached = _gateway_cgroup_cache
    if cached is not None and now - cached[0] < _CGROUP_CACHE_TTL_SECONDS:
        return cached[1]

    path: Optional[str] = None
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "hermes-gateway.service", "-p", "ControlGroup", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        raw = (result.stdout or "").strip()
        if raw:
            path = raw if raw.startswith("/") else "/" + raw
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not read the gateway unit cgroup: %s", exc)
        path = None

    _gateway_cgroup_cache = (now, path)
    return path


def shares_gateway_cgroup() -> bool:
    """True when this process runs INSIDE the gateway's own service cgroup.

    A language server spawned by the gateway is, by construction, in the
    gateway's cgroup — that is the problem this module solves. This predicate
    asks the question that matters for isolation: "am I inside the gateway's
    memory budget?" A descendant answers yes; an unrelated process (one that
    already lives in its own scope) does not, because its memory is already
    isolated and wrapping it again would be pointless churn.
    """
    own = _enclosing_cgroup_path()
    if not own:
        return False
    gateway = _gateway_unit_cgroup_path()
    if not gateway:
        return False
    return own.rstrip("/") == gateway.rstrip("/")


def _scope_argv(command: Sequence[str], unit_suffix: str, memory_max_mb: int) -> list[str]:
    """``systemd-run --user --scope`` argv for a language server.

    ``--collect`` self-cleans the scope after the server exits; ``--unit`` names
    it so an operator can find it with ``systemctl --user status``. No
    ``OOMPolicy=``: transient scopes reject it on systemd < 253 (#102486).
    ``--expand-environment=no`` keeps the command byte-identical (#132385).
    """
    binary = shutil.which("systemd-run")
    if binary is None:  # pragma: no cover - the caller probes first
        return list(command)
    return [
        binary, "--user", "--scope", "--quiet", "--expand-environment=no",
        "--unit", f"{_SCOPE_UNIT_PREFIX}-{unit_suffix}", "--collect",
        "--property", "MemoryAccounting=yes",
        "--property", f"MemoryMax={max(64, int(memory_max_mb))}M",
        "--", *command,
    ]


def _scope_available() -> bool:
    """True if ``systemd-run --user --scope`` can create a cgroup here.

    ``shutil.which`` alone is insufficient: a system-level gateway unit may
    have no user D-Bus bus even with the binary on PATH, and every spawn would
    fail with "Failed to connect to user bus". A cheap probe decides it, and
    the verdict is cached so the probe is not on the spawn path.
    """
    global _scope_available_cache
    import time

    now = time.monotonic()
    cached = _scope_available_cache
    if cached is not None and now - cached[0] < _CGROUP_CACHE_TTL_SECONDS:
        return cached[1]

    available = False
    try:
        binary = shutil.which("systemd-run")
        if binary is not None:
            result = subprocess.run(
                [binary, "--user", "--scope", "--quiet", "--collect", "--", "/bin/sh", "-c", "exit 0"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                env=scope_env(),
            )
            available = result.returncode == 0
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("systemd-run --user --scope probe failed: %s", exc)
        available = False

    _scope_available_cache = (now, available)
    return available


def scope_env(base_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """An environment that can reach this user's systemd manager.

    A system-level gateway unit does not inherit the login session's
    ``XDG_RUNTIME_DIR`` / ``DBUS_SESSION_BUS_ADDRESS``, so without this the
    scope spawn fails with "Failed to connect to user bus". The variables are
    derived fresh on every call rather than adopted once at boot: linger may be
    enabled after the gateway started, and the bus can appear later.
    """
    env = dict(os.environ if base_env is None else base_env)
    runtime_dir = env.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        runtime_dir = f"/run/user/{os.getuid()}"
    try:
        import stat
        from pathlib import Path

        path = Path(runtime_dir)
        metadata = path.lstat()
        if not (metadata.st_uid == os.getuid() and not (metadata.st_mode & 0o022)):
            return env
        bus = path / "bus"
        bus_metadata = bus.lstat()
        if not stat.S_ISSOCK(bus_metadata.st_mode) or bus_metadata.st_uid != os.getuid():
            return env
    except OSError:
        return env

    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
    return env


def scope_suffix(command: Sequence[str], workspace_root: str) -> str:
    """A short, stable unit-name suffix for *command* at *workspace_root*.

    The name shows up in ``systemctl --user status`` output, so it is meant to
    be readable: the server id, and the basename of the root it serves.
    """
    import hashlib
    import re

    server_id = "server"
    for part in command:
        if "langserver" in part or "pyright" in part or "tsserver" in part:
            server_id = Path(part).name
            break
    server_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", server_id)[:40] or "server"
    root_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", os.path.basename(workspace_root.rstrip("/")))[:24] or "root"
    digest = hashlib.sha1(workspace_root.encode("utf-8", "replace")).hexdigest()[:8]
    return f"{server_id}-{root_name}-{digest}"


def lsp_scope_memory_max_bytes(
    host_bytes: Optional[int] | _AutoHost = _AUTO_HOST,
    *,
    max_lsp_clients: int = 2,
    configured_mb: int = 0,
) -> int:
    """The ``MemoryMax`` (bytes) for a language server's transient scope.

    This is a DIFFERENT resource class from a worker scope, but the rule that
    matters is the same: never introduce a second, independent memory number.
    The ceiling is the MINIMUM of:

      * ``configured_mb`` — the operator's explicit ``lsp.scope_memory_max_mb``,
      * the HOST-wide budget — at most a fraction of RAM, and never more than
        the shared module's per-scope maximum.

    A language server is a *bounded population* (at most ``lsp.max_clients``),
    so unlike a worker scope it does not need a per-scope host share — but it
    must still not be able to claim the host. Hence the cap.

    ``host_bytes`` distinguishes three states, because "the host's RAM is
    unknown" and "look the host's RAM up" must not be the same value:

      * omitted (``_AUTO_HOST``) — detect the host's RAM now,
      * ``None`` — the host's RAM is KNOWN to be unknown; no bound can be
        derived, so the answer is 0 and the caller uses its own fallback,
      * an int — the host's RAM, for tests and for callers that measured it.

    Returns bytes; 0 means "no usable bound" (host RAM unknown), in which case
    the caller falls back to its own default rather than inventing a number.
    """
    from hermes_cli.memory_budget import (
        MEMORY_BUDGET_FRACTION,
        MAX_WORKER_MEMORY_MAX_BYTES,
        host_memory_total_bytes,
        per_worker_memory_max_bytes,
    )

    host: Optional[int]
    if host_bytes is _AUTO_HOST:
        host = host_memory_total_bytes()
    elif host_bytes is None:
        host = None
    else:
        host = int(cast(int, host_bytes))
    if configured_mb and configured_mb > 0:
        explicit = int(configured_mb) * 1024 * 1024
        candidates = [explicit, MAX_WORKER_MEMORY_MAX_BYTES]
        if host:
            candidates.append(int(host * float(MEMORY_BUDGET_FRACTION)))
        return max(0, min(candidates))

    if host is None:
        return 0
    # Treat the language servers as the "workers" for budget purposes: the
    # population is bounded by max_lsp_clients, so the host-wide term is
    # fraction x host / max_lsp_clients.
    per_server = per_worker_memory_max_bytes(int(host), max(1, int(max_lsp_clients)))
    if per_server is None:
        return 0
    return int(per_server)


def scoped_command(
    command: Sequence[str],
    workspace_root: str,
    *,
    memory_max_mb: int = DEFAULT_SCOPE_MEMORY_MAX_MB,
) -> Optional[list[str]]:
    """The ``systemd-run`` argv that runs *command* in its own scope, or None.

    None means "do not scope it": the caller then spawns the command directly,
    exactly as it did before this module existed. That happens when the process
    is not inside the gateway's cgroup (its memory is already isolated), when
    the user bus is unavailable, or when the scope probe failed.
    """
    if not shares_gateway_cgroup():
        return None
    if not _scope_available():
        return None
    try:
        return _scope_argv(command, scope_suffix(command, workspace_root), memory_max_mb)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Could not build an LSP scope argv: %s", exc)
        return None


__all__ = [
    "DEFAULT_SCOPE_MEMORY_MAX_MB",
    "lsp_scope_memory_max_bytes",
    "scope_env",
    "scope_suffix",
    "scoped_command",
    "shares_gateway_cgroup",
]
