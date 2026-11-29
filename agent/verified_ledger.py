"""Anti-re-fetch ledger parsed out of the compaction summary.

The compaction summary carries a "## Verified — Do Not Re-Fetch" section: the
artifacts the compacted turns already read, and what each one established.
The ledger survives compaction because it lives IN the summary, which is what
lets the tool executor spot a re-read of an artifact the compacted turns
already read.

That re-read is the failure mode this guard exists to stop (observed
2026-11-24: one artifact read twelve times, each read right after a
compaction, while its contents were already in the summary). A compaction
also resets the consecutive-streak guardrails, so the re-reads slip past
everything else.

The guard is advisory: the tool does not run and the agent receives a notice
instead of the file's contents. Every public function is total — a malformed
summary, a missing section, or a surprising shape leaves the guard dormant
rather than raising into a worker turn.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

#: Heading the summary template writes the ledger under.
LEDGER_HEADING = "## Verified — Do Not Re-Fetch"

#: Heading terminator: the ledger runs until the next ``## `` heading.
_SECTION_END = re.compile(r"(?m)^## ")

#: Tool names whose arguments carry a single artifact path.
_PATH_ARG_KEYS = ("path", "file_path", "filename", "file")

#: Tool names that read an artifact. A call to one of these with a path that
#: the ledger already lists is a re-read.
_READ_TOOLS = frozenset({"read_file"})

#: Tool names that run a command whose text may name an artifact.
_COMMAND_TOOLS = frozenset({"terminal"})

#: How many ledger entries are kept. The summary is capped, so the ledger is
#: small; the bound stops a pathological summary from bloating the agent.
_MAX_ENTRIES = 200


def _normalize_path(value: str) -> str:
    """Return a comparable form of *value* for path identity.

    Normalizes separators and strips a trailing slash. Does NOT resolve
    symlinks or ``~`` — the ledger and the tool call may spell the same file
    differently, and a false negative (missing a re-read) is the safe
    direction: the guard is advisory.
    """
    text = value.strip().strip('"').strip("'")
    if not text:
        return ""
    text = text.replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text


def _entry_paths(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the normalized artifact paths an entry refers to."""
    paths = []
    for raw in entry.get("paths") or ():
        normalized = _normalize_path(str(raw))
        if normalized:
            paths.append(normalized)
    return tuple(paths)


def _parse_ledger_section(section: str) -> list[dict[str, Any]]:
    """Parse the body of the ledger section into entry dicts.

    The summary template asks for one line per artifact: the source (file
    path, command, or endpoint) followed by the specific fact(s) it proved.
    The model may answer "None." when nothing was read, may bullet the lines,
    or may number them — the parser accepts any of those.
    """
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip list markers: "- ", "* ", "1. ", "1) ".
        line = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", line).strip()
        if not line:
            continue
        if line.startswith("#"):
            continue
        # "None." / "None" means the ledger is empty.
        if line.strip(".").strip().lower() in {"none", "n/a", "nothing"}:
            continue

        # The source is the first path-looking token in the line: a quoted
        # path, an absolute path, or a path with a known extension.
        paths: list[str] = []
        for match in re.finditer(r"[`\"']([^`\"']+)[`\"']", line):
            candidate = _normalize_path(match.group(1))
            if candidate and candidate not in paths:
                paths.append(candidate)
        if not paths:
            for match in re.finditer(r"(?<![\w/])(/[\w./\-]+)", line):
                candidate = _normalize_path(match.group(1))
                if candidate and candidate not in paths:
                    paths.append(candidate)
        if not paths:
            # A bare relative path with a known extension, e.g. "agent/foo.py".
            for match in re.finditer(r"(?<![\w/])([\w./\-]+\.(?:py|md|ya?ml|json|toml|txt|sh|js|ts|cfg|ini))", line):
                candidate = _normalize_path(match.group(1))
                if candidate and candidate not in paths:
                    paths.append(candidate)

        fact = line
        for candidate in paths:
            fact = fact.replace(candidate, "", 1)
        fact = re.sub(r"\s{2,}", " ", fact).strip(" -—:;,.\t")

        key = "|".join(paths) or fact.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append({"paths": tuple(paths), "fact": fact, "text": line})
        if len(entries) >= _MAX_ENTRIES:
            break
    return entries


def capture_verified_ledger(agent: Any, result: Any) -> None:
    """Cache the compaction summary's "Verified — Do Not Re-Fetch" ledger on *agent*.

    *result* is the value returned by the compression path — a tuple whose
    first element is the compressed message list. The summary is the row in
    that list carrying the compaction summary text.

    The captured ledger is stored on ``agent._verified_ledger`` as a list of
    entry dicts. Failures are swallowed: a missing ledger only means the
    anti-re-fetch guard stays dormant.
    """
    try:
        messages = _summary_messages(result)
        if not messages:
            _clear_ledger(agent)
            return
        section = _extract_ledger_section(messages)
        if section is None:
            _clear_ledger(agent)
            return
        entries = _parse_ledger_section(section)
        if not entries:
            _clear_ledger(agent)
            return
        try:
            agent._verified_ledger = entries
        except Exception:
            pass
    except Exception:
        pass


def _clear_ledger(agent: Any) -> None:
    """Drop any previously captured ledger from *agent*."""
    try:
        agent._verified_ledger = None
    except Exception:
        pass


def _summary_messages(result: Any) -> list[dict[str, Any]]:
    """Return the compressed message list carried by a compression *result*."""
    if result is None:
        return []
    if isinstance(result, tuple):
        if not result:
            return []
        result = result[0]
    if isinstance(result, list):
        return [m for m in result if isinstance(m, dict)]
    if isinstance(result, Mapping):
        for key in ("messages", "result_messages"):
            value = result.get(key)
            if isinstance(value, list):
                return [m for m in value if isinstance(m, dict)]
    return []


def _message_text(message: Mapping[str, Any]) -> str:
    """Return the text of a message row, whatever shape its content has."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _extract_ledger_section(messages: Sequence[Mapping[str, Any]]) -> str | None:
    """Return the body of the ledger section, or None when there is none.

    The summary may be merged into a tail row rather than standing alone, so
    every message's text is searched. The section runs from the heading to the
    next ``## `` heading.
    """
    for message in messages:
        text = _message_text(message)
        if LEDGER_HEADING not in text:
            continue
        start = text.index(LEDGER_HEADING) + len(LEDGER_HEADING)
        remainder = text[start:]
        end = _SECTION_END.search(remainder)
        return remainder[:end.start()] if end else remainder
    return None


def _call_paths(tool_name: str, args: Any) -> tuple[str, ...]:
    """Return the artifact paths a tool call refers to."""
    if not isinstance(args, Mapping):
        return ()
    paths: list[str] = []
    for key in _PATH_ARG_KEYS:
        raw = args.get(key)
        if isinstance(raw, str):
            normalized = _normalize_path(raw)
            if normalized:
                paths.append(normalized)
    if tool_name in _COMMAND_TOOLS:
        command = args.get("command")
        if isinstance(command, str):
            for match in re.finditer(r"(?<![\w/])(/[\w./\-]+)", command):
                normalized = _normalize_path(match.group(1))
                if normalized and normalized not in paths:
                    paths.append(normalized)
    return tuple(paths)


def detect_refetch(ledger: Any, tool_name: str, args: Any) -> dict[str, Any] | None:
    """Return the ledger entry when this call re-reads a listed artifact.

    Returns None when the call is not a re-read, when the ledger is empty, or
    when the tool is not a read.
    """
    try:
        if not ledger or tool_name not in _READ_TOOLS:
            return None
        wanted = _call_paths(tool_name, args)
        if not wanted:
            return None
        for entry in ledger:
            if not isinstance(entry, Mapping):
                continue
            known = _entry_paths(entry)
            if not known:
                continue
            for path in wanted:
                for candidate in known:
                    if path == candidate or path.endswith("/" + candidate) or candidate.endswith("/" + path):
                        return dict(entry)
        return None
    except Exception:
        return None


def refetch_notice(entry: Any) -> str:
    """Return the notice handed to the agent in place of the file's contents."""
    try:
        if isinstance(entry, Mapping):
            fact = str(entry.get("fact") or "").strip()
            paths = ", ".join(entry.get("paths") or ())
        else:
            fact = str(entry).strip()
            paths = ""
        source = paths or "the artifact listed in the summary"
        detail = f" Established: {fact}" if fact else ""
        return (
            f"Skipped a re-read of {source} — its contents are already in the "
            f"compaction summary's \"Verified — Do Not Re-Fetch\" section."
            f"{detail} Use the summary instead of reading it again."
        )
    except Exception:
        return (
            "Skipped a re-read of an artifact already verified in the compaction "
            "summary. Use the summary instead of reading it again."
        )


def ledger_entry_paths(entry: Any) -> tuple[str, ...]:
    """Return the normalized paths of a ledger *entry* (public helper)."""
    try:
        if isinstance(entry, Mapping):
            return _entry_paths(entry)
        return ()
    except Exception:
        return ()


def iter_ledger_paths(ledger: Any) -> Iterable[str]:
    """Yield every normalized path held by *ledger* (public helper)."""
    try:
        for entry in ledger or ():
            for path in ledger_entry_paths(entry):
                yield path
    except Exception:
        return
