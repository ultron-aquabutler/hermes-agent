"""Per-turn cap on delivered interim (mid-turn) assistant messages.

A model that narrates alongside every tool call emits one interim assistant
message per tool round, and the gateway delivers each as its own chat bubble.
A 104-call turn produced 50 bubbles for the user on 2026-11-24 — the user
sees a wall of noise instead of the work happening.

The cap is enforced at the single point every interim delivery passes through
(``agent.stream_delivery.StreamDeliveryMixin._deliver_interim``), so it counts
DELIVERED interims: suppressed ones never consume budget, and the final
response is never affected.

Config: ``display.interim_message_cap`` (int).

* ``0``    — deliver no interim messages at all (only the final response).
* ``> 0``  — at most that many delivered interims per turn.
* ``< 0``  — unlimited (the pre-cap behaviour).

This module is deliberately dependency-free and every public function is
total: it never raises and never imports a module that can fail. A worker
process must not be able to die because a display preference was malformed.
"""

from __future__ import annotations

from typing import Any, Mapping

#: Delivered interims per turn when ``display.interim_message_cap`` is unset.
#: Chosen to keep the mid-turn narration useful (the user still sees progress)
#: while stopping the 50-bubble-per-turn flood. ``-1`` would mean unlimited.
DEFAULT_INTERIM_MESSAGE_CAP = 8

#: Config key under the ``display`` section.
CONFIG_KEY = "interim_message_cap"


def interim_message_cap_from_config(display_cfg: Any) -> int:
    """Return the per-turn interim-message cap declared by *display_cfg*.

    *display_cfg* is the ``display`` section of the agent config (a mapping).
    A missing section, a missing key, a non-integer value, a bool, or any
    other malformed input yields :data:`DEFAULT_INTERIM_MESSAGE_CAP`.

    The function is total by contract: it never raises. The 2026-11-29
    fleet-wide dispatch outage happened because a guarded import of this
    module fell back to re-importing the SAME missing module, turning a soft
    degradation into a hard crash of every worker on the fleet.
    """
    try:
        if not isinstance(display_cfg, Mapping):
            return DEFAULT_INTERIM_MESSAGE_CAP
        raw = display_cfg.get(CONFIG_KEY)
        if raw is None:
            return DEFAULT_INTERIM_MESSAGE_CAP
        # bool is an int subclass; `True` is not a meaningful cap.
        if isinstance(raw, bool):
            return DEFAULT_INTERIM_MESSAGE_CAP
        cap = int(raw)
    except Exception:
        return DEFAULT_INTERIM_MESSAGE_CAP
    # A negative cap means unlimited; every other negative number is
    # meaningless, so clamp the whole negative band to "unlimited".
    return cap
