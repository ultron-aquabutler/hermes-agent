"""Burst control for the kanban notifier's card-event delivery path.

The 2026-11-29 MiniMax quota wall produced 375 ``gave_up`` events in two
hours against 264 subscriptions on the ``homelab`` board — 260 of which
deliver into one human's personal DM. Each terminal event was its own
Telegram message, so one provider incident became a wall of near-identical
pings.

This module is the burst-control layer the notifier lacked:

* **Aggregate** — one message per (board, destination) per interval listing
  the affected cards, instead of one message per card.
* **Cap** — a hard ceiling on aggregate messages per destination per
  interval, with the suppressed count reported inside the message that does
  go out.
* **Incident collapse** — provider-wide failures (quota wall, 429 storm,
  auth outage) are ONE incident, not N card failures, so they collapse to a
  single notice naming the affected cards.
* **Idempotence** — a notice is keyed by its content so a retried tick
  cannot deliver the same notice twice.

Nothing here performs I/O. The notifier collects events, hands them to this
layer for shaping, and sends whatever comes back.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

# The failure family: "the card did not work" events. These are the ones
# that storm, and the ones that get aggregated.
FAILURE_KINDS = frozenset({"gave_up", "crashed", "timed_out"})

# --- provider-wide incident detection -------------------------------------
#
# A quota wall / 429 storm / provider outage fails EVERY card at once. The
# operator needs to know "the provider is down, 40 cards are stuck", not 40
# separate "card X failed" pings. These patterns match the provider-flavoured
# error text that lands in a ``gave_up`` / ``crashed`` payload.
#
# Deliberately NARROW: an ordinary card failure ("the worker exited without
# calling kanban_complete") is NOT a provider incident and must still be
# reported per card. Only text that names the provider's own failure modes
# collapses. This mirrors the quota/auth split in
# ``hermes_cli/kanban_db_dispatch.py`` — reuse its vocabulary so the two
# layers agree on what "quota wall" means.

PROVIDER_INCIDENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # HTTP 429 / rate limit / quota exhaustion.
    re.compile(r"\b429\b", re.IGNORECASE),
    re.compile(r"\brate[\s_\-]?limit(?:ed)?\b", re.IGNORECASE),
    re.compile(r"\bquota\b", re.IGNORECASE),
    re.compile(r"\bout[\s_]of[\s_]credits\b", re.IGNORECASE),
    re.compile(r"\bentitlement[\s_]exhausted\b", re.IGNORECASE),
    re.compile(r"\bexhausted\b", re.IGNORECASE),
    re.compile(r"\btoken[\s_]plan\b", re.IGNORECASE),
    # Billing / subscription state.
    re.compile(r"\bbilling\b", re.IGNORECASE),
    re.compile(r"\bsubscription\b", re.IGNORECASE),
    # Provider unreachable — the same "everything failed at once" shape.
    re.compile(r"\binsufficient_quota\b", re.IGNORECASE),
    re.compile(r"\boverloaded\b", re.IGNORECASE),
    re.compile(r"\bservice[\s_]unavailable\b", re.IGNORECASE),
    re.compile(r"\bbad[\s_]gateway\b", re.IGNORECASE),
    re.compile(r"\bgateway[\s_]timeout\b", re.IGNORECASE),
    re.compile(r"\bconnection[\s_](?:refused|reset|aborted)\b", re.IGNORECASE),
    re.compile(r"\btemporarily[\s_]unavailable\b", re.IGNORECASE),
)


def provider_incident_reason(text: Any) -> str:
    """Return a short incident label when ``text`` names a provider-wide failure.

    Returns the empty string when the text is not provider-flavoured, so the
    caller falls back to per-card reporting.
    """
    if not text:
        return ""
    raw = str(text)
    for pat in PROVIDER_INCIDENT_PATTERNS:
        m = pat.search(raw)
        if m:
            return m.group(0)
    return ""


def event_reason(ev: Any) -> str:
    """Best-effort machine-readable reason text carried by a failure event."""
    payload = getattr(ev, "payload", None) or {}
    if not isinstance(payload, dict):
        return ""
    for key in ("error", "last_error", "detail", "reason", "message", "stderr"):
        val = payload.get(key)
        if val:
            return str(val)
    return ""


def is_provider_incident(ev: Any) -> bool:
    """True when this failure event was caused by a provider-wide incident."""
    return bool(provider_incident_reason(event_reason(ev)))


# --- destination key ------------------------------------------------------


def destination_key(board: Any, sub: dict) -> tuple:
    """The grouping key for a destination: (board, platform, chat, thread).

    Two events land in the same aggregate only when they would arrive at the
    same human-visible place on the same board.
    """
    return (
        str(board or ""),
        str((sub or {}).get("platform") or "").lower(),
        str((sub or {}).get("chat_id") or ""),
        str((sub or {}).get("thread_id") or ""),
    )


def chat_key(sub: dict) -> tuple:
    """The per-chat cap key: (platform, chat, thread) — board-independent.

    The cap is a ceiling on what ONE human sees per interval, so it must
    span boards: a burst that spans two boards still lands in the same DM.
    """
    return (
        str((sub or {}).get("platform") or "").lower(),
        str((sub or {}).get("chat_id") or ""),
        str((sub or {}).get("thread_id") or ""),
    )


# --- notice shaping -------------------------------------------------------


class Notice:
    """One outbound notice: the text, and the members it accounts for.

    ``members`` are the (subscription, event) pairs the notice covers. Each
    member's own subscription is carried so the per-card ping checkpoint can
    be recorded against the right row.
    """

    __slots__ = ("text", "members", "suppressed", "incident", "count", "kind")

    def __init__(
        self,
        text: str,
        members: Optional[list] = None,
        *,
        suppressed: int = 0,
        incident: bool = False,
        kind: str = "",
    ) -> None:
        self.text = text
        self.members = members or []
        self.suppressed = suppressed
        self.incident = incident
        self.count = len(self.members)
        # "incident" (provider-wide) or "aggregate" (ordinary failures).
        # Kept for logging and for the cap's ordering, so the most important
        # notice is the one that survives the cap.
        self.kind = kind

    def keep_members(self, keep_ids: set[int]) -> "Notice":
        """Drop members whose ``id()`` is not in ``keep_ids``.

        Used by the staleness gate: a card that closed before its failure
        event landed must not appear in the notice, but the card's event
        still has to be settled (cursor advanced) — dropping it from the
        notice is what lets the caller advance it without delivering.
        """
        self.members = [m for m in self.members if id(m[1]) in keep_ids]
        self.count = len(self.members)
        return self

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Notice {self.count} members suppressed={self.suppressed} incident={self.incident}>"


def notice_fingerprint(text: str) -> str:
    """Stable idempotence key for a notice's CONTENT.

    Two notices with the same fingerprint carry the same information, so
    delivering both is a duplicate. Keying on content (not on a timestamp)
    is what makes a retried tick idempotent: the retry re-derives the same
    notice and the fingerprint is already known.
    """
    import hashlib

    normalized = " ".join((text or "").split())
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()[:32]
