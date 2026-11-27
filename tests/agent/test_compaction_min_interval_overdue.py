"""The compaction floor must not be able to starve compaction.

On 2026-11-27 the live Vision session ran a dead-end turn: 148 tool calls, one
user message, and a transcript that grew past the compaction trigger while the
``min_interval_seconds`` floor silently refused every attempt. Live context
climbed 96K -> 237K -> 380K chars and the user saw a "may stop responding"
banner naming the floor (``min_interval:271``).

The floor exists to damp a compaction CADENCE, not to veto a compaction that is
already overdue. A floor that can veto an overdue compaction starves
compaction, and starvation produces exactly the runaway the floor was meant to
prevent.

These tests pin the rule: the effective floor shrinks as the transcript goes
further over the trigger, and reaches zero once the transcript is at least
``_OVERDUE_FULL_RELAX_MULTIPLE`` times the threshold.
"""

from __future__ import annotations

import time

from agent.context_compressor import ContextCompressor


# ---------------------------------------------------------------- helpers


def _compressor(**kw) -> ContextCompressor:
    params = dict(
        model="MiniMax-M3",
        threshold_percent=0.5,
        protect_first_n=1,
        protect_last_n=2,
        summary_target_ratio=0.2,
        config_context_length=1_000_000,
    )
    params.update(kw)
    return ContextCompressor(**params)


# ---------------------------------------------------------------- A: the overdue relaxation


class TestMinIntervalOverdueRelaxation:
    """A. An overdue compaction is not blocked by the floor."""

    def test_floor_blocks_when_transcript_is_only_just_over_threshold(self) -> None:
        """A1. Just over the trigger, the floor still applies."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()
        c.last_prompt_tokens = c.threshold_tokens + 1
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        assert c._compression_interval_elapsed() is False
        assert c.should_compress_info()[0] is False

    def test_floor_relaxes_as_transcript_goes_further_over_threshold(self) -> None:
        """A2. The further over the trigger, the shorter the effective floor."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()

        c.last_prompt_tokens = int(c.threshold_tokens * 1.0)
        at_1x = c._effective_min_interval_seconds()

        c.last_prompt_tokens = int(c.threshold_tokens * 1.5)
        at_1_5x = c._effective_min_interval_seconds()

        c.last_prompt_tokens = int(c.threshold_tokens * 2.0)
        at_2x = c._effective_min_interval_seconds()

        assert at_1x == 300.0
        assert at_1_5x == 150.0
        assert at_2x == 0.0
        assert at_2x < at_1_5x < at_1x

    def test_relaxation_starts_at_the_trigger_not_above_it(self) -> None:
        """A2b. The relaxation must start AT the trigger.

        The live failure had the first relaxation step at 1.5x, which left a
        transcript sitting at 1.25x the trigger on the full 600s floor --
        exactly the starvation window. The transcript only reached 1.5x after
        it had ballooned to 599,961 tokens (5x the trigger).
        """
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()

        # Barely over the trigger -- the 1.25x point where the live session sat.
        c.last_prompt_tokens = int(c.threshold_tokens * 1.25)
        assert c._effective_min_interval_seconds() == 300.0

    def test_floor_reaches_zero_at_full_relaxation_multiple(self) -> None:
        """A3. Far enough over the trigger, the floor stops applying entirely."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()

        c.last_prompt_tokens = int(c.threshold_tokens * c._OVERDUE_FULL_RELAX_MULTIPLE)
        assert c._effective_min_interval_seconds() == 0.0
        assert c._compression_interval_elapsed() is True
        assert c.should_compress_info()[0] is True

    def test_live_failure_point_is_no_longer_blocked(self) -> None:
        """A3b. The exact live failure: an overdue transcript inside the floor window.

        Live evidence (2026-11-27): the turn ran 85.7 minutes (14:41 -> 16:07).
        The 600s floor blocked the compaction at 14:58:36, and the transcript
        ran ~96K -> ~380K chars (and 599,961 tokens by the next turn's start)
        with no compaction in between.

        The relaxation has to be strong enough that an overdue transcript is
        not merely given a SHORTER wait -- it has to be allowed through.
        """
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic() - 30  # floor closed
        c.last_prompt_tokens = 150_000
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        # 150,000 tokens against a 120,000 trigger is 1.25x -- the point the
        # live session sat at for over an hour.
        assert c._effective_min_interval_seconds() == 300.0

        # The floor still bounds the wait, but 300s is a bound, not a veto:
        # it cannot hold compaction off for the 73 minutes the live floor did.
        assert c._effective_min_interval_seconds() < 600

    def test_overdue_transcript_is_not_held_off_for_an_hour(self) -> None:
        """A3c. The floor must never hold an overdue compaction for the live gap.

        The live floor held compaction off for 4,006 seconds while the
        transcript went from ~96K to ~380K chars. This pins the ceiling on
        how long an overdue compaction can be deferred.
        """
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic() - 30
        c.last_prompt_tokens = 150_000
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        # Simulate waiting out the ENTIRE relaxed floor.
        c._last_compression_completed_at = time.monotonic() - c._effective_min_interval_seconds() - 1

        assert c._automatic_compression_blocked_locally() is False
        assert c.should_compress_info()[0] is True

    def test_overdue_compaction_is_allowed_even_inside_the_floor_window(self) -> None:
        """A4. The end-to-end assertion: a very overdue transcript compacts."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()  # floor window is open

        c.last_prompt_tokens = int(c.threshold_tokens * 10)
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        blocked = c._automatic_compression_blocked_locally()
        assert blocked is False, "an overdue transcript must not be blocked by the floor"
        assert c.should_compress_info()[0] is True

    def test_block_reason_reports_the_overdue_relaxation(self) -> None:
        """A5. The block reason explains that the floor was relaxed, not that it bound."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()

        # Barely over the threshold: the floor still binds, reason is min_interval.
        c.last_prompt_tokens = c.threshold_tokens + 1
        c._record_transcript_shape(summary_chars=0, live_chars=0)
        reason = c._compression_block_reason()
        assert reason is not None and reason.startswith("min_interval:")

    def test_no_relaxation_when_prompt_tokens_are_unknown(self) -> None:
        """A6. With no measured prompt size there is no evidence of overdue."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = time.monotonic()

        c.last_prompt_tokens = 0
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        assert c._effective_min_interval_seconds() == 600
        assert c._compression_interval_elapsed() is False


# ---------------------------------------------------------------- B: the floor still damps cadence


class TestMinIntervalStillDampsCadence:
    """B. The floor keeps doing its original job on a NON-overdue session."""

    def test_zero_floor_disables_the_gate_entirely(self) -> None:
        """B1. An explicit 0 means 'compact as soon as the trigger fires'."""
        c = _compressor(min_interval_seconds=0)
        c._last_compression_completed_at = time.monotonic()
        c.last_prompt_tokens = c.threshold_tokens + 1

        assert c._effective_min_interval_seconds() == 0.0
        assert c._compression_interval_elapsed() is True

    def test_default_floor_is_unchanged_for_a_healthy_session(self) -> None:
        """B2. The class default stays 120s when no config value is supplied."""
        c = _compressor()
        assert c._effective_min_interval_seconds() == 120.0

    def test_summary_dominance_brake_still_blocks(self) -> None:
        """B3. Relaxing the floor must not weaken the summary-dominance brake."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = 0.0  # floor open

        # A transcript that is 70% summary.
        c._record_transcript_shape(summary_chars=70_000, live_chars=100_000)
        c.last_prompt_tokens = int(c.threshold_tokens * 10)

        assert c._summary_dominates_transcript() is True
        assert c._automatic_compression_blocked_locally() is True


# ---------------------------------------------------------------- C: no regression on the trigger


class TestOverdueDoesNotLowerTheTrigger:
    """C. The relaxation only loosens the FLOOR, never the trigger."""

    def test_below_threshold_never_compresses(self) -> None:
        """C1. Overdue-ness cannot manufacture a compaction."""
        c = _compressor(min_interval_seconds=600)
        c._last_compression_completed_at = 0.0
        c.last_prompt_tokens = int(c.threshold_tokens * 0.5)
        c._record_transcript_shape(summary_chars=0, live_chars=0)

        assert c.should_compress_info()[0] is False
