#!/usr/bin/env python3
"""
Blocking check: every ``from agent.X import Y`` in the tree must resolve to a
module that exists.

On 2026-11-29 a half-applied patch to the deployed agent core added
``from agent.interim_message_cap import interim_message_cap_from_config`` to
``agent/agent_init.py`` and ``agent/tool_executor.py`` — but the module it
imported was never written. Worse, the guarded import's ``except`` branch
re-imported the SAME missing module, so the worker died with
``ModuleNotFoundError`` whether the guarded import succeeded or failed.

Every managed worker died at construction. The dispatcher ran
``spawned=3 crashed=3`` every minute from 13:27 to 14:49 UTC, burning one
provider call per spawn, and auto-blocked 32 cards.

The failure mode is silent until runtime because the import sits inside a
function. This check makes it loud at CI time: it parses the import
statements out of the tracked Python sources and resolves each ``agent.*``
target to a file on disk. A target with no file is a build failure.

It also flags the specific shape that turned a soft degradation into a fleet
crash: an ``except`` branch that imports a module the guarded import just
failed on.

Usage:
    # Check the checkout this script lives in (CI + the common local case)
    python scripts/ci/check_agent_imports_resolve.py

    # Check an arbitrary checkout
    python scripts/ci/check_agent_imports_resolve.py /path/to/other/repo

Exit status:
    0 — every ``agent.*`` import target resolves
    1 — at least one unresolvable target (targets printed to stdout)
    2 — not a checkout / git failed
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

#: Top-level packages whose imports are resolved against the repo root.
#: Only ``agent`` is checked: it is the package the 2026-11-29 outage broke,
#: and its modules are all repo-rooted (``agent/<name>.py``).
#:
#: ``plugins.*`` and ``gateway.platforms.*`` are deliberately excluded — plugin
#: packages are installed from the plugin catalog into a separate root, and
#: ``gateway.platforms`` is a namespace assembled at runtime, so neither
#: resolves to a repo-relative file even when perfectly healthy.
CHECKED_ROOTS = ("agent",)

#: Directories whose sources are skipped. ``tests/`` imports optional
#: providers inside test functions on purpose (a missing plugin is the
#: condition under test), so those are not production import paths.
SKIP_PREFIXES = ("tests/", "website/", "docs/", "scripts/")


def _git_tracked_python(repo: str) -> list[str]:
    """Return tracked ``*.py`` paths under *repo*, minus the skipped prefixes."""
    try:
        out = subprocess.run(
            ["git", "-C", repo, "ls-files", "-z", "--", "*.py"],
            capture_output=True, text=True, timeout=120, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"check_agent_imports_resolve: git failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
    return [
        p for p in out.split("\0")
        if p and not p.startswith(SKIP_PREFIXES)
    ]


def _module_exists(repo: str, dotted: str) -> bool:
    """Return True when *dotted* names a module file (or package) under *repo*."""
    parts = dotted.split(".")
    base = os.path.join(repo, *parts)
    if os.path.isfile(base + ".py"):
        return True
    if os.path.isfile(os.path.join(base, "__init__.py")):
        return True
    return False


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(lineno, module)`` for every absolute ``from X import`` / ``import X``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:  # relative import — resolves inside the package
                continue
            if node.module:
                found.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
    return found


def _guarded_self_import(tree: ast.AST, target: str) -> list[int]:
    """Return linenos of ``except`` handlers that re-import *target* themselves.

    This is the shape that turned the 2026-11-29 outage into a fleet-wide
    crash: the guarded import failed, the handler re-imported the very module
    that was missing, and the fallback raised the same ModuleNotFoundError.

    Only a handler that re-imports a module its OWN try body guarded counts.
    A nested try whose handler imports a DIFFERENT module is the normal
    "degrade to the fallback" pattern and is not the defect.

    "Guarded" means the try body imports the module as a DIRECT statement
    of the try body — that is the import whose failure the handler is
    catching. An import nested deeper inside the try body (inside an ``if``,
    a ``for``, a nested ``try``) is not the guarded import: it runs on a
    different path, so a handler importing the same module is an
    independent, first-use import rather than a re-import of a failed one.

    That distinction matters. ``hermes_cli/main_agent_cmds.py`` imports
    ``agent.i18n`` inside a conditional in the try body and imports it again
    in the handler: the handler's import is the first use of ``agent.i18n``
    on most paths, not a fallback for a failed one.
    """
    hits: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        # Only the try BODY's own DIRECT imports count. ast.walk() would also
        # descend into nested blocks, the handlers, and their nested try
        # blocks, which would make an unrelated fallback import look like a
        # self-import.
        body_modules: set[str] = set()
        for statement in node.body:
            if isinstance(statement, ast.ImportFrom) and statement.module \
                    and not statement.level:
                body_modules.add(statement.module)
            elif isinstance(statement, ast.Import):
                body_modules.update(alias.name for alias in statement.names)
        if target not in body_modules:
            continue
        for handler in node.handlers:
            for sub in ast.walk(handler):
                modules: list[str] = []
                if isinstance(sub, ast.ImportFrom) and sub.module and not sub.level:
                    modules.append(sub.module)
                elif isinstance(sub, ast.Import):
                    modules.extend(alias.name for alias in sub.names)
                for module in modules:
                    if module == target:
                        lineno = getattr(sub, "lineno", None)
                        if lineno is not None:
                            hits.add(lineno)
    return sorted(hits)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", nargs="?", default=REPO_ROOT,
                        help="checkout to scan (default: this script's checkout)")
    args = parser.parse_args(argv)

    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        print(f"check_agent_imports_resolve: not a directory: {repo}", file=sys.stderr)
        return 2
    if not os.path.isdir(os.path.join(repo, ".git")) and not os.path.isfile(
        os.path.join(repo, ".git")
    ):
        print(f"check_agent_imports_resolve: not a git checkout: {repo}", file=sys.stderr)
        return 2

    paths = _git_tracked_python(repo)

    unresolved: list[tuple[str, int, str]] = []
    self_imports: list[tuple[str, int, str]] = []

    for rel in paths:
        full = os.path.join(repo, rel)
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                source = handle.read()
        except OSError:
            continue
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError:
            # A syntax error is the linter's problem, not this check's.
            continue

        checked_targets: set[str] = set()
        for lineno, dotted in _imported_modules(tree):
            root = dotted.split(".")[0]
            if root not in CHECKED_ROOTS:
                continue
            if not _module_exists(repo, dotted):
                unresolved.append((rel, lineno, dotted))
            # An except branch re-importing the module that just failed
            # to import turns a soft degradation into a hard crash.
            #
            # This is checked for EVERY target, not only the unresolved ones:
            # the defect is the SHAPE, and it is just as fatal when the module
            # happens to exist. If the guarded import fails for any reason
            # other than "the file is absent" (a syntax error in the module, a
            # broken transitive import, a bad package install), the fallback
            # raises the identical error and the guard has bought nothing.
            # Gating this on "the file is missing" made the guard blind to
            # the shape the moment the module landed — it only caught the
            # outage, not the recurrence.
            #
            # One check per distinct module per file: a file that imports the
            # same module twice would otherwise report the same hit twice.
            if dotted in checked_targets:
                continue
            checked_targets.add(dotted)
            for hit in _guarded_self_import(tree, dotted):
                self_imports.append((rel, hit, dotted))

    for rel, lineno, dotted in unresolved:
        print(f"UNRESOLVED IMPORT  {rel}:{lineno}: {dotted}")
    for rel, lineno, dotted in self_imports:
        print(f"SELF-IMPORT IN EXCEPT  {rel}:{lineno}: {dotted}")

    if unresolved or self_imports:
        print(
            f"check_agent_imports_resolve: FAIL "
            f"({len(unresolved)} unresolved, {len(self_imports)} self-import)",
            file=sys.stderr,
        )
        return 1

    print(f"check_agent_imports_resolve: OK ({len(paths)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
