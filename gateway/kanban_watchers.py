"""Kanban board watcher methods for GatewayRunner.

Background loops that subscribe to kanban boards, deliver notifications and
artifacts, and drive the multi-agent dispatcher. They use only ``self`` state,
so they live on a mixin ``GatewayRunner`` inherits. Per-tick work lives in
``kanban_watchers_notifier`` / ``kanban_watchers_dispatcher``; shared plumbing
in ``kanban_watchers_common``.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Optional

from gateway.kanban_watchers_common import (
    _acquire_singleton_lock,
    _kanban_dispatch_allowed,
    _release_singleton_lock,
    _resolve_auto_decompose_settings,
    _gc_retention_days,
    _to_thread_process_service,
    logger,
)
from gateway.kanban_watchers_notifier import (
    FAILURE_KINDS,
    _KanbanNotification,
    _notifier_collect,
)
from gateway.kanban_notify_burst_ctrl import (
    DEFAULT_MAX_NOTICES_PER_CHAT,
    BurstController,
)
from gateway.kanban_watchers_dispatcher import (
    _KanbanDispatcher,
    _log_spawn_results,
    _resolve_dispatcher_settings,
)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
_GC_INTERVAL_SECONDS = 3600.0
_HEALTH_WINDOW = 6

# How many delivered notice fingerprints to remember per gateway. A notice
# fingerprint is content-derived, so remembering it is what makes a retried
# tick idempotent: the retry re-derives the same notice, sees the
# fingerprint, and skips it. The window is bounded so a long-lived gateway
# does not grow without limit; 2048 notices is far more than any interval
# produces.
_BURST_FINGERPRINT_MEMORY = 2048


def _burst_max_notices_per_chat() -> int:
    """The per-chat ceiling on notices per interval.

    Overridable via ``kanban.notify_max_notices_per_chat`` in the config, or
    the ``HERMES_KANBAN_NOTIFY_MAX_PER_CHAT`` environment variable.
    """
    raw = os.environ.get("HERMES_KANBAN_NOTIFY_MAX_PER_CHAT")
    if raw is None:
        try:
            from hermes_cli.config import load_config as _load_config

            cfg = _load_config()
            kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
            raw = kanban_cfg.get("notify_max_notices_per_chat")
        except Exception:
            raw = None
    if raw is None:
        return DEFAULT_MAX_NOTICES_PER_CHAT
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_NOTICES_PER_CHAT


def _burst_seen_fingerprints(runner: Any) -> set[str]:
    """The gateway's persistent set of already-delivered notice fingerprints."""
    seen = getattr(runner, "_kanban_notice_fingerprints", None)
    if not isinstance(seen, set):
        seen = set()
        runner._kanban_notice_fingerprints = seen
    return seen


class GatewayKanbanWatchersMixin:
    """Kanban watcher / notifier / dispatcher loops for GatewayRunner."""

    def _owns_kanban_dispatcher_lock(self) -> bool:
        return getattr(self, "_kanban_dispatcher_lock_handle", None) is not None

    def _release_kanban_dispatcher_lock(self) -> None:
        """Clear notifier-visible ownership before releasing the OS lock."""
        handle = getattr(self, "_kanban_dispatcher_lock_handle", None)
        self._kanban_dispatcher_lock_handle = None
        _release_singleton_lock(handle)

    async def _sleep_between_ticks(self, interval: float) -> None:
        """Sleep *interval* (floored to 1s) in 1s slices so stop() never waits a full interval."""
        interval = max(interval, 1.0)
        slept = 0.0
        while slept < interval and self._running:
            await asyncio.sleep(min(1.0, interval - slept))
            slept += 1.0

    async def _kanban_notifier_watcher(self, interval: float = 5.0) -> None:
        """Poll ``kanban_notify_subs`` and deliver terminal events to users.

        Per subscription, claims ``task_events`` newer than the stored cursor
        (kinds in TERMINAL_KINDS), sends one message per event, then advances
        the cursor. The subscription is removed only when the task is
        ``archived``: ``done`` is reversible, so the cursor — not unsubscribing
        — is the dedup mechanism (unsub-on-terminal dropped users when the
        dispatcher respawned a crashed task). All SQLite work runs in a thread;
        one tick's failure never stops the next.
        """
        try:
            from hermes_cli.config import load_config as _load_config

            cfg = _load_config()
            kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
        except Exception as exc:
            logger.warning("kanban notifier: cannot load config (%s); continuing enabled", exc)
            kanban_cfg = {}
        if not kanban_cfg.get("notify_in_gateway", True):
            logger.info("kanban notifier: disabled via config kanban.notify_in_gateway=false")
            return

        from gateway.config import Platform as _Platform
        try:
            from hermes_cli import kanban_db as _kb
        except Exception:
            logger.warning("kanban notifier: kanban_db not importable; notifier disabled")
            return

        sub_fail_counts: dict[tuple, int] = getattr(self, "_kanban_sub_fail_counts", {})
        self._kanban_sub_fail_counts = sub_fail_counts
        notifier_profile = getattr(self, "_kanban_notifier_profile", None) or self._active_profile_name()
        self._kanban_notifier_profile = notifier_profile

        # Initial delay so the gateway can finish wiring adapters.
        await asyncio.sleep(5)

        # Stale done-sub GC: subs survive ``done``, so boards that never
        # archive would accumulate rows scanned every tick. One DELETE per
        # board, at startup (0 → first tick) and at most hourly.
        _gc_next_at = 0.0

        # Burst control state. The controller aggregates a tick's card events
        # into a bounded number of notices, so one provider incident or one
        # fifty-card sweep produces ONE message per chat, not fifty.
        # ``seen_fingerprints`` survives across ticks so a retried tick
        # cannot deliver the same notice twice.
        _burst = BurstController(
            max_per_chat=_burst_max_notices_per_chat(),
            seen_fingerprints=_burst_seen_fingerprints(self),
        )

        while self._running:
            try:
                _gc_due = time.monotonic() >= _gc_next_at
                _retention = 30
                if _gc_due:
                    _gc_next_at = time.monotonic() + _GC_INTERVAL_SECONDS
                    _retention = _gc_retention_days()

                deliveries = await asyncio.to_thread(
                    _notifier_collect, self, _kb,
                    notifier_profile=notifier_profile, gc_due=_gc_due, gc_retention_days=_retention,
                )
                if deliveries:
                    await self._deliver_tick(_Platform, deliveries, sub_fail_counts, _burst)
            except Exception as exc:
                logger.warning("kanban notifier tick failed: %s", exc)
            await self._sleep_between_ticks(interval)

    async def _deliver_tick(self, platform_cls, deliveries, sub_fail_counts, burst) -> None:
        """Shape one tick's events into notices and deliver them.

        The shaping happens HERE, across every subscription claimed in the
        tick, because aggregation is only possible when all the cards are
        visible at once. Each notice is then delivered on its anchor
        subscription; the other cards it covers have their ping checkpoints
        advanced so nothing is re-claimed.
        """
        notices = burst.build(deliveries)
        notices = await self._drop_stale_failures(notices, deliveries, burst, platform_cls, sub_fail_counts)
        notices = burst.apply_cap(notices)
        notices = burst.dedupe(notices)
        if not notices:
            # There is no failure notice to send. That does NOT mean there is
            # nothing to deliver: the tick may hold only NON-failure events
            # (``blocked``, ``completed``, ``review_requested``, ...), and those
            # are per-card decisions with per-card content — they keep the
            # ordinary per-subscription delivery path. The notice path only
            # ever carries FAILURE events, so an empty notice list says
            # nothing about the non-failure events in this tick.
            #
            # Advancing the cursors without delivering would silently DROP
            # them: the checkpoint moves past the event and it is never
            # re-claimed, so the operator never hears about the card at all.
            for d in deliveries:
                await _KanbanNotification(
                    self, d, platform_cls=platform_cls, sub_fail_counts=sub_fail_counts,
                ).deliver()
            return

        # Map each notice to the subscriptions it covers. A notice is sent
        # ONCE, on the anchor (its first member's subscription); the other
        # members only need their checkpoints advanced.
        by_sub: dict[int, list] = {}
        for notice in notices:
            anchor_delivery, _anchor_ev = notice.members[0]
            anchor_id = id(anchor_delivery)
            by_sub.setdefault(anchor_id, []).append(notice)

        # For each delivery, the events already delivered inside somebody's
        # notice. A delivery whose events are ALL covered needs no message of
        # its own — only its checkpoint advanced.
        covered_events: dict[int, set[int]] = {}
        covered_notices: dict[int, list] = {}
        for notice in notices:
            for delivery, ev in notice.members:
                key = id(delivery)
                covered_events.setdefault(key, set()).add(id(ev))
                covered_notices.setdefault(key, []).append(notice)

        for d in deliveries:
            notif = _KanbanNotification(
                self, d, platform_cls=platform_cls, sub_fail_counts=sub_fail_counts,
            )
            my_notices = by_sub.get(id(d), [])
            if my_notices:
                # This subscription is the anchor for at least one notice:
                # send them, then deliver the rest of the tick for it.
                ok = await notif.deliver_notices(my_notices)
                if not ok:
                    continue
                burst.mark_delivered(my_notices)
                burst.trim_fingerprints(_BURST_FINGERPRINT_MEMORY)
                await notif.deliver()
                continue

            # This subscription is covered by somebody else's notice: some or
            # all of its failure events were delivered in that message. Record
            # the checkpoints for those events, then handle whatever is left.
            covered = covered_events.get(id(d))
            if covered:
                await notif.record_covered_pings(covered_notices.get(id(d), []), only_ids=covered)
            remaining = [ev for ev in (d.get("events") or []) if id(ev) not in (covered or set())]
            if not remaining:
                # Everything this subscription claimed was already delivered
                # in another card's notice. Advance the cursor; send nothing.
                await notif.advance()
                continue
            await notif.deliver()

    async def _drop_stale_failures(self, notices, deliveries, burst, platform_cls, sub_fail_counts) -> list:
        """Remove cards whose failure event landed after the card closed.

        A worker that was still running when its card closed can emit a
        ``timed_out`` / ``crashed`` / ``gave_up`` event AFTER the card
        reached ``done``. Reporting it costs the recipient a turn to discover
        there is nothing to do — and in the aggregate case it would put a
        dead card in the list of live casualties.

        The gate is PER CARD here (the notice path spans many cards), and it
        FAILS OPEN: an unreadable status row is not evidence of terminality,
        so the notice is delivered.

        A card dropped this way is still SETTLED — its event's cursor is
        advanced, so it is not re-claimed on every tick. That happens in the
        delivery loop below, where a delivery with no remaining events is
        advanced rather than delivered.
        """
        if not notices:
            return notices
        # One status read per distinct card, not per notice member.
        card_ids = sorted({
            str((m[0].get("sub") or {}).get("task_id") or "")
            for n in notices for m in n.members
        })
        card_ids = [c for c in card_ids if c]
        if not card_ids:
            return notices
        stale: set[str] = set()
        probe = _KanbanNotification(
            self, deliveries[0] if deliveries else {}, platform_cls=platform_cls,
            sub_fail_counts=sub_fail_counts,
        )
        for card_id in card_ids:
            try:
                if await probe._stale_failure_for_card(card_id):
                    stale.add(card_id)
            except Exception as exc:
                logger.debug(
                    "kanban notifier: staleness probe failed for %s on board %s; failing OPEN: %s",
                    card_id, getattr(probe, "board_slug", "?"), exc,
                )
        if not stale:
            return notices
        out = []
        for notice in notices:
            keep = {
                id(m[1]) for m in notice.members
                if str((m[0].get("sub") or {}).get("task_id") or "") not in stale
            }
            if len(keep) == len(notice.members):
                out.append(notice)
                continue
            if not keep:
                # Every card in this notice is stale: drop the notice entirely.
                continue
            notice.keep_members(keep)
            out.append(notice)
        # Re-render so the counts and the listed cards match the survivors.
        for notice in out:
            burst.rebuild(notice)
        return out

    def _kanban_sub_op(self, board: Optional[str], op: str, sub: dict, **extra: Any) -> None:
        """Sync helper (runs in to_thread): call ``kanban_db_notify.<op>`` for one subscription on its board."""
        from hermes_cli import kanban_db as _kb
        from hermes_cli import kanban_db_connect as _kbc
        from hermes_cli import kanban_db_notify as _kbn
        # Cursor writes are machine flow: the sub's board slug must resolve
        # through the env pin on a dispatcher-pinned box (same as the notifier
        # tick), or advance/rewind land on a per-slug DB the notifier never
        # reads and cursors silently reset.
        with _kb.pin_first_board_resolution():
            conn = _kbc.connect(board=board)
            try:
                getattr(_kbn, op)(
                    conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
                    thread_id=sub.get("thread_id") or "", **extra,
                )
            finally:
                conn.close()

    def _kanban_advance(self, sub: dict, cursor: int, board: Optional[str] = None) -> None:
        self._kanban_sub_op(board, "advance_notify_cursor", sub, new_cursor=cursor)

    def _kanban_unsub(self, sub: dict, board: Optional[str] = None) -> None:
        self._kanban_sub_op(board, "remove_notify_sub", sub)

    def _kanban_rewind(self, sub: dict, claimed_cursor: int, old_cursor: int, board: Optional[str] = None) -> None:
        """Undo a claimed notification cursor after send failure."""
        self._kanban_sub_op(board, "rewind_notify_cursor", sub, claimed_cursor=claimed_cursor, old_cursor=old_cursor)

    async def _deliver_kanban_artifacts(self, *, adapter, chat_id: str, metadata: dict, event_payload: Optional[dict], task) -> None:
        """Upload artifact files referenced by a completed kanban task.

        Sources, in priority order: ``event_payload['artifacts']``,
        ``event_payload['summary']``, then ``task.result`` (legacy). Paths are
        deduplicated, missing files are skipped (may be mentioned for
        reference only), and upload errors are logged, never raised.
        """
        raw_paths: list[str] = []
        prose_paths: list[str] = []
        if isinstance(event_payload, dict):
            raw = event_payload.get("artifacts")
            if isinstance(raw, (list, tuple)):
                raw_paths += [item for item in raw if isinstance(item, str)]
            summary = event_payload.get("summary")
            if isinstance(summary, str) and summary:
                prose_paths += adapter.extract_local_files(summary)[0]
        if task is not None and getattr(task, "result", None):
            prose_paths += adapter.extract_local_files(str(task.result))[0]
        # A staged copy and the scratch original it was copied from are the
        # same deliverable; on a review handoff the original still exists, so
        # prose mentions of it must not upload the file a second time.
        staged_names = {os.path.basename(p) for p in raw_paths}
        raw_paths += [p for p in prose_paths if os.path.basename(p) not in staged_names]
        candidates: list[str] = []
        for path in raw_paths:
            expanded = os.path.expanduser(path) if path else ""
            if expanded and expanded not in candidates and os.path.isfile(expanded):
                candidates.append(expanded)
        if not candidates:
            return

        from gateway.platforms.base import BasePlatformAdapter
        candidates = BasePlatformAdapter.filter_local_delivery_paths(candidates)
        if not candidates:
            return

        from urllib.parse import quote as _quote

        # Images ride one send_multiple_images call (batch uploads on Signal/Slack).
        image_paths = [p for p in candidates if Path(p).suffix.lower() in _IMAGE_EXTS]
        other_paths = [p for p in candidates if Path(p).suffix.lower() not in _IMAGE_EXTS]
        if image_paths:
            try:
                batch = [(f"file://{_quote(p)}", "") for p in image_paths]
                await adapter.send_multiple_images(chat_id=chat_id, images=batch, metadata=metadata)
            except Exception as exc:
                logger.warning("kanban notifier: image batch upload failed: %s", exc)
        for path in other_paths:
            try:
                if Path(path).suffix.lower() in _VIDEO_EXTS:
                    await adapter.send_video(chat_id=chat_id, video_path=path, metadata=metadata)
                else:
                    await adapter.send_document(chat_id=chat_id, file_path=path, metadata=metadata)
            except Exception as exc:
                logger.warning("kanban notifier: artifact upload (%s) failed: %s", path, exc)

    def _kanban_dispatcher_boot(self) -> Optional[tuple]:
        """Resolve config, kanban_db and the singleton lock; None when the dispatcher must not run.

        Config is read once at boot (restart to apply), except the auto-decompose
        toggle which is re-read every tick. The env var is an escape hatch to
        disable without editing YAML.
        """
        try:
            from hermes_cli.config import load_config as _load_config
        except Exception:
            logger.warning("kanban dispatcher: config loader unavailable; disabled")
            return None
        env_override = os.environ.get("HERMES_KANBAN_DISPATCH_IN_GATEWAY", "").strip().lower()
        if env_override in {"0", "false", "no", "off"}:
            logger.info("kanban dispatcher: disabled via HERMES_KANBAN_DISPATCH_IN_GATEWAY env")
            return None
        try:
            cfg = _load_config()
        except Exception as exc:
            logger.warning("kanban dispatcher: cannot load config (%s); disabled", exc)
            return None
        kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
        if not kanban_cfg.get("dispatch_in_gateway", True):
            logger.info("kanban dispatcher: disabled via config kanban.dispatch_in_gateway=false")
            return None
        try:
            from hermes_cli import kanban_db as _kb
        except Exception:
            logger.warning("kanban dispatcher: kanban_db not importable; dispatcher disabled")
            return None

        # Single-dispatcher backstop (see _acquire_singleton_lock). The lock
        # lives at the machine-global kanban root, so it serialises ALL gateways.
        self._kanban_dispatcher_lock_handle = None
        _lock_path = _kb.kanban_home() / "kanban" / ".dispatcher.lock"
        _lock_handle, _lock_state = _acquire_singleton_lock(_lock_path)
        if _lock_state == "contended":
            logger.info("kanban dispatcher: another gateway already holds the dispatcher "
                        "lock (%s); this gateway will NOT dispatch.", _lock_path)
            return None
        if _lock_state == "held":
            self._kanban_dispatcher_lock_handle = _lock_handle  # hold for process lifetime
            logger.info("kanban dispatcher: holding singleton dispatcher lock (%s)", _lock_path)
        else:
            logger.warning("kanban dispatcher: advisory lock unavailable at %s; proceeding "
                           "on config control alone.", _lock_path)
        return _load_config, _kb, kanban_cfg

    async def _kanban_dispatcher_watcher(self) -> None:
        """Embedded kanban dispatcher — one tick every `dispatch_interval_seconds`.

        Gated by `kanban.dispatch_in_gateway` (default True); when false the
        loop exits and an external `hermes kanban daemon` is expected. Each
        tick runs :func:`kanban_db_dispatch.dispatch_once` in a thread; one tick's
        failure never stops the next. Shutdown: ``self._running`` is checked
        between ticks and the in-flight ``to_thread`` returns on its own.
        """
        boot = self._kanban_dispatcher_boot()
        if boot is None:
            return
        _load_config, _kb, kanban_cfg = boot
        settings = _resolve_dispatcher_settings(kanban_cfg, _kb)
        interval = settings.interval

        # Initial delay so adapters are wired before workers spawn (matches the notifier).
        await asyncio.sleep(5)

        # Health telemetry (mirrors `_cmd_daemon`): warn when the ready queue
        # is non-empty but spawns are 0 for N consecutive ticks — usually a
        # broken PATH, missing venv, or credential loss.
        bad_ticks = 0
        last_warn_at = 0
        results: Optional[list] = None
        ready_boards: list[str] = []
        dispatcher = _KanbanDispatcher(_kb, settings)

        logger.info("kanban dispatcher: embedded in gateway (interval=%.1fs)", interval)
        while self._running:
            # Imported once per tick so an import failure skips the tick
            # instead of leaving _kbd unbound for the rest of the loop.
            try:
                from hermes_cli import kanban_db_dispatch as _kbd
            except Exception:
                logger.exception("kanban dispatcher: kanban_db_dispatch import failed")
                await self._sleep_between_ticks(interval)
                continue
            try:
                # Reap zombies before per-board work so a board DB failure
                # cannot block cleanup of unrelated workers.
                pids = await _to_thread_process_service(_kbd.reap_worker_zombies)
                if pids:
                    logger.info("kanban dispatcher: reaped %d zombie worker(s), pids=%s", len(pids), pids)
            except Exception:
                logger.exception("kanban dispatcher: zombie reaper failed")

            try:
                # Emergency stop (`hermes pause`): no auto-decompose or
                # dispatch while paused; running workers finish naturally.
                if not _kanban_dispatch_allowed():
                    bad_ticks = 0
                else:
                    # Re-read the auto-decompose toggle live so disabling it
                    # takes effect on the next tick, not on restart.
                    _ad_enabled, _ad_per_tick = _resolve_auto_decompose_settings(_load_config)
                    # See #49638.
                    if _ad_enabled:
                        await _to_thread_process_service(dispatcher.auto_decompose_tick, _ad_per_tick)
                    results = await _to_thread_process_service(dispatcher.tick_once)
                    any_spawned = _log_spawn_results(results)
                    ready_boards = await _to_thread_process_service(dispatcher.ready_boards)
                    ready_pending = bool(ready_boards)
                    # A board at its concurrency cap (max_spawn / max_in_progress)
                    # holds its ready work back BY DESIGN. Counting that as a
                    # bad tick raised a "dispatcher stuck" alarm whose advice
                    # (check profile health, venv, PATH, credentials) cannot
                    # help, because nothing was broken (#t_076e0b7e). Only
                    # count a tick as bad when the hold-back had an
                    # actionable cause.
                    if ready_pending and not any_spawned and not _kbd.cap_only_suppression(
                        res for _slug, res in (results or [])
                    ):
                        bad_ticks = bad_ticks + 1
                    else:
                        bad_ticks = 0
                now = int(time.time())
                if bad_ticks >= _HEALTH_WINDOW and now - last_warn_at >= 300:
                    held = _kbd.describe_suppression(res for _slug, res in (results or []))
                    # Name the boards that have pending work, so "stuck" is
                    # actionable: the reader knows WHICH board to look at
                    # instead of inferring it from a multi-board log stream
                    # where another board's spawns appear in the same window.
                    boards = ", ".join(ready_boards) if ready_boards else "unknown"
                    logger.warning(
                        "kanban dispatcher stuck: ready queue non-empty for "
                        "%d consecutive ticks but 0 workers spawned.%s Board(s) with "
                        "pending work: %s. Check profile health (venv, PATH, "
                        "credentials) and `hermes kanban list --status ready`.",
                        bad_ticks,
                        f" Last tick held back: {held}." if held else "",
                        boards,
                    )
                    last_warn_at = now
            except asyncio.CancelledError:
                logger.debug("kanban dispatcher: cancelled")
                self._release_kanban_dispatcher_lock()
                raise
            except Exception:
                logger.exception("kanban dispatcher: unexpected watcher error")

            await self._sleep_between_ticks(interval)

        self._release_kanban_dispatcher_lock()
