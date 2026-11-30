"""The burst controller: turn N card events into a bounded number of notices.

This is the piece the kanban notifier lacked. It sits between event
collection and delivery:

    claimed deliveries ──▶ BurstController ──▶ notices (≤ cap per chat)

The controller is deliberately PURE with respect to I/O — it takes the
claimed delivery dicts and returns notices. The notifier then sends them.

Guarantees:

* Every claimed event appears in EXACTLY one notice's members (so the
  per-card ping checkpoint stays correct — no event is silently dropped and
  none is delivered twice).
* At most ``max_per_chat`` notices are produced per chat per interval; the
  overflow is folded into the last notice with a suppressed count.
* Provider-wide incidents collapse to a single notice regardless of how many
  cards they killed.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from gateway.kanban_notify_burst import (
    FAILURE_KINDS,
    Notice,
    chat_key,
    destination_key,
    event_reason,
    is_provider_incident,
    notice_fingerprint,
    provider_incident_reason,
)

# Default ceiling: one aggregate message per chat per interval. The card
# asks for "a hard ceiling on notices per chat per interval (e.g. 1 aggregate
# message), with a count of what was suppressed in the message itself".
DEFAULT_MAX_NOTICES_PER_CHAT = 1

# How many cards to NAME inside one aggregate message before truncating the
# list. Beyond this the message carries a count instead of more lines.
DEFAULT_MAX_LISTED_MEMBERS = 20


class _HeadShim:
    """Minimal stand-in for a notifier, exposing what the event formatters read.

    The per-event formatters (``_EVENT_FORMATTERS``) take ``(event, notifier)``
    and read ``notifier.head`` — the same header the ordinary delivery path
    shows. The controller is pure and holds no notifier, so it builds the
    header from the delivery dict's own task/sub data instead.
    """

    __slots__ = ("head", "title", "task", "sub", "board_slug", "platform_str", "task_id")

    def __init__(self, delivery: dict) -> None:
        from agent.i18n import t

        sub = delivery.get("sub") or {}
        task = delivery.get("task")
        self.sub = sub
        self.task = task
        self.board_slug = delivery.get("board")
        self.platform_str = str(sub.get("platform") or "").lower()
        self.task_id = sub.get("task_id") or ""
        self.title = (getattr(task, "title", "") or self.task_id)[:120]
        board_tag = t("gateway.kanban.ping.board_tag", board=self.board_slug) if self.board_slug else ""
        assignee = getattr(task, "assignee", "") if task else ""
        assignee_tag = t("gateway.kanban.ping.assignee_tag", assignee=assignee) if assignee else ""
        self.head = t(
            "gateway.kanban.ping.head",
            board_tag=board_tag, assignee_tag=assignee_tag, task_id=self.task_id,
        )


class BurstController:
    """Aggregate, cap and idempotently shape card events into notices.

    ``seen_fingerprints`` is a caller-owned set of notice fingerprints that
    have already been delivered. Passing it in (rather than owning it here)
    keeps the controller stateless and lets the notifier own the lifetime.
    """

    def __init__(
        self,
        *,
        max_per_chat: int = DEFAULT_MAX_NOTICES_PER_CHAT,
        max_listed_members: int = DEFAULT_MAX_LISTED_MEMBERS,
        seen_fingerprints: Optional[set[str]] = None,
    ) -> None:
        self.max_per_chat = max(1, int(max_per_chat))
        self.max_listed_members = max(1, int(max_listed_members))
        self.seen_fingerprints: set[str] = seen_fingerprints if seen_fingerprints is not None else set()

    # -- public API --------------------------------------------------------

    def build(self, deliveries: Iterable[dict], *, board: Any = None) -> list[Notice]:
        """Shape claimed deliveries into notices.

        ONLY failure events become notices. Non-failure events
        (``completed``, ``blocked``, ``review_requested``, ...) are per-card
        decisions with per-card content, and they keep the ordinary
        per-subscription delivery path — collapsing them would lose the
        handoff detail the recipient needs, and routing them through the
        notice path would deliver them twice.

        The returned notices are ordered so the most important content comes
        first: provider incidents, then aggregates.
        """
        groups: dict[tuple, list[tuple[dict, Any]]] = {}
        for d in deliveries:
            for ev in (d.get("events") or []):
                if getattr(ev, "kind", "") in FAILURE_KINDS:
                    groups.setdefault(destination_key(d.get("board") or board, d.get("sub") or {}), []).append((d, ev))

        notices: list[Notice] = []
        for _key, pairs in groups.items():
            notices.extend(self._notices_for_failure_group(pairs))
        return notices

    # -- group shaping -----------------------------------------------------

    def _notices_for_failure_group(self, pairs: list[tuple[dict, Any]]) -> list[Notice]:
        """One group's failure events → one (or zero) notice.

        A provider-wide incident collapses to ONE notice naming every card it
        killed. Otherwise the cards are aggregated into a single message
        listing them.

        A LONE failure is not an aggregate. One card that died is one card's
        news and keeps the detailed per-card message (the real reason, the
        card's own title and id) — "1 Kanban cards failed at once (batched)"
        throws both away and reads like a batch when nothing was batched.
        """
        if not pairs:
            return []
        incident = any(is_provider_incident(ev) for _d, ev in pairs)
        if incident:
            return [self._incident_notice(pairs)]
        if len(pairs) == 1:
            return [self._single_failure_notice(pairs[0])]
        return [self._aggregate_failure_notice(pairs)]

    def _single_failure_notice(self, pair: tuple[dict, Any]) -> Notice:
        """One card's failure → its detailed per-card message.

        The text comes from the SAME per-card formatter the ordinary
        delivery path uses, so the reason ("stopped unexpectedly", its time
        limit, the last error) survives. The compact card line is used when
        the formatter gives nothing back, so the message always names the
        card.
        """
        d, ev = pair
        text = ""
        try:
            from gateway.kanban_watchers_notifier import _EVENT_FORMATTERS
            formatter = _EVENT_FORMATTERS.get(getattr(ev, "kind", ""))
            if formatter is not None:
                msg = formatter(ev, _HeadShim(d))[0]
                text = (msg or "").strip()
        except Exception:
            text = ""
        # The card's TITLE is not part of the event formatter's header (the
        # header carries board / assignee / id), so it is appended here —
        # otherwise a lone failure names the card by id only.
        title = (getattr(d.get("task"), "title", "") or "").strip()
        if title and title not in text:
            text = f"{text}\n• {self._card_line(d, ev)}".strip()
        if not text:
            # Fall back to the compact line, which carries the card title,
            # id, and the failure detail the controller can derive.
            text = self._card_line(d, ev)
        return Notice(text, members=[pair], kind="single")

    def _incident_notice(self, pairs: list[tuple[dict, Any]]) -> Notice:
        """A provider-wide failure: ONE incident, N affected cards."""
        from agent.i18n import t

        reasons: list[str] = []
        for _d, ev in pairs:
            label = provider_incident_reason(event_reason(ev))
            if label and label not in reasons:
                reasons.append(label)
        reason = reasons[0] if reasons else ""
        cards = sorted({str((d.get("sub") or {}).get("task_id") or "") for d, _ev in pairs})
        listed = cards[: self.max_listed_members]
        extra = len(cards) - len(listed)
        header = t("gateway.kanban.ping.incident_header", count=len(cards), reason=reason or "provider")
        lines = [header]
        for card_id in listed:
            lines.append(f"• {card_id}")
        if extra > 0:
            lines.append(t("gateway.kanban.ping.more_items", count=extra))
        body = "\n".join(lines)
        notice = Notice(body, members=list(pairs), incident=True, kind="incident")
        return notice

    def _aggregate_failure_notice(self, pairs: list[tuple[dict, Any]]) -> Notice:
        """N cards failing for ordinary reasons → ONE message listing them."""
        from agent.i18n import t

        listed = pairs[: self.max_listed_members]
        extra = len(pairs) - len(listed)
        lines = [t("gateway.kanban.ping.failure_batch_header", count=len(pairs))]
        for d, ev in listed:
            lines.append(f"• {self._card_line(d, ev)}")
        if extra > 0:
            lines.append(t("gateway.kanban.ping.more_items", count=extra))
        body = "\n".join(lines)
        return Notice(body, members=list(pairs), kind="aggregate")

    def rebuild(self, notice: Notice) -> Notice:
        """Re-render a notice's text after its members changed.

        The staleness gate drops cards that closed before their failure event
        landed; the message must then name only the cards still worth
        reporting, and its counts must match.
        """
        if not notice.members:
            return notice
        if notice.incident:
            rebuilt = self._incident_notice(notice.members)
        else:
            rebuilt = self._aggregate_failure_notice(notice.members)
        notice.text = rebuilt.text
        notice.count = len(notice.members)
        notice.suppressed = 0
        return notice

    # -- helpers -----------------------------------------------------------

    def _card_line(self, d: dict, ev: Any) -> str:
        """One compact line for a card in an aggregate message."""
        from agent.i18n import t

        sub = d.get("sub") or {}
        task = d.get("task")
        title = (getattr(task, "title", "") or sub.get("task_id") or "")[:100]
        task_id = sub.get("task_id") or ""
        detail = ""
        kind = getattr(ev, "kind", "")
        if kind == "gave_up":
            payload = getattr(ev, "payload", None) or {}
            err = payload.get("error") if isinstance(payload, dict) else ""
            if err:
                detail = t("gateway.kanban.ping.last_error", value=str(err)[:120])
        elif kind == "timed_out":
            payload = getattr(ev, "payload", None) or {}
            limit = int((payload or {}).get("limit_seconds") or 0)
            if limit:
                detail = " " + t("gateway.kanban.ping.limit_minutes", minutes=max(1, round(limit / 60)))
        return f"{title} ({task_id}){detail}"

    # -- capping and idempotence ------------------------------------------

    def apply_cap(self, notices: list[Notice]) -> list[Notice]:
        """Enforce the per-chat ceiling, folding overflow into the last notice.

        Notices are grouped by chat. A chat keeps at most ``max_per_chat``
        notices; the rest are folded into the final kept notice, whose
        suppressed count is raised so the message itself reports how many
        were dropped.

        The folded notice is RE-RENDERED, not just re-counted: otherwise the
        message would keep the text of the first notice while accounting
        for every card in the group — the operator would see "3 cards
        failed" and never learn which three.
        """
        by_chat: dict[tuple, list[Notice]] = {}
        order: list[tuple] = []
        for n in notices:
            if not n.members:
                continue
            sub = n.members[0][0].get("sub") or {}
            key = chat_key(sub)
            if key not in by_chat:
                by_chat[key] = []
                order.append(key)
            by_chat[key].append(n)

        out: list[Notice] = []
        for key in order:
            group = by_chat[key]
            if len(group) <= self.max_per_chat:
                out.extend(group)
                continue
            keep = group[: self.max_per_chat]
            overflow = group[self.max_per_chat:]
            last = keep[-1]
            extra_members = [m for n in overflow for m in n.members]
            last.members = list(last.members) + extra_members
            # Re-render so the message names every card it accounts for and
            # the header count matches the members.
            #
            # ``rebuild`` re-renders from the members and RESETS ``suppressed``
            # to 0 (the staleness gate rebuilds a notice after dropping stale
            # members, and there is nothing suppressed in that case). The count
            # accumulated here has to survive that reset, so it is applied
            # AFTER the rebuild — otherwise the folded-away notices are counted
            # in the object and then thrown away, and the message the operator
            # reads never says how much was collapsed.
            suppressed = last.suppressed + sum(len(n.members) for n in overflow)
            last = self.rebuild(last)
            last.suppressed = suppressed
            last.text = self._with_suppressed(last.text, last.suppressed)
            out.extend(keep)
        return out

    def _with_suppressed(self, text: str, suppressed: int) -> str:
        if suppressed <= 0:
            return text
        from agent.i18n import t

        return text + "\n" + t("gateway.kanban.ping.suppressed_count", count=suppressed)

    def dedupe(self, notices: list[Notice]) -> list[Notice]:
        """Drop notices whose content was already delivered.

        A retried tick re-derives the same notices; the fingerprint is
        content-derived, so an already-seen fingerprint means the operator
        already has that information. This is what stops a transient agent
        failure from producing two copies of the same notice.
        """
        out: list[Notice] = []
        for n in notices:
            fp = notice_fingerprint(n.text)
            if fp in self.seen_fingerprints:
                continue
            out.append(n)
        return out

    def mark_delivered(self, notices: Iterable[Notice]) -> None:
        """Record notices as delivered so a later tick does not repeat them."""
        for n in notices:
            if n.text:
                self.seen_fingerprints.add(notice_fingerprint(n.text))

    def trim_fingerprints(self, limit: int) -> None:
        """Bound the fingerprint memory.

        The set is content-derived and only needs to outlive a RETRY (the
        next tick or two), so an old fingerprint is dead weight. When the set
        grows past ``limit`` the oldest entries are dropped.
        """
        if limit <= 0 or len(self.seen_fingerprints) <= limit:
            return
        # set preserves insertion order, so the head is the oldest.
        for fp in list(self.seen_fingerprints)[: len(self.seen_fingerprints) - limit]:
            self.seen_fingerprints.discard(fp)
