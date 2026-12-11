import pytest
from crawlio.adapters.faults.crash_plan import CrashPlan, CrashPoint, PortCall
from crawlio.application.ingest_work import IngestOutcome

from ..application.integrity_fixtures import SHA256
from .convergence import final_receipts
from .crash_harness import TracingPlan, settle
from .replay_harness import positioned_points
from .rewrite_breaks import BROKEN_STALE_REDELIVERIES, BrokenRewrite
from .rewrite_fault_matrix import (
    RECEIPTS_FOR_OBJECT,
    REOPEN_REWRITTEN,
    REWRITE_FLOWS,
    RewriteFlow,
    arrange_rewrite,
)
from .rewrite_redelivery import (
    REDELIVERIES,
    REWRITE_THEN_STALE,
    Redelivery,
    redeliver_after_crash,
)
from .rewrite_verification import (
    FLOW_IDS,
    SEQUENCED_FLOWS,
    crashed_rewrite,
    fault_free_rewrite,
    is_reopened_and_unstaged,
    verify_rewrite_replay,
    verify_rewrite_replay_except_last_modified,
)

STALE_NOTIFICATION_RESUMING_A_REWRITE_LEAVES_ITS_LAST_MODIFIED_EMPTY = (
    "deferred f1d-r12 (Claim.evidence): a stale notification that resumes an etag rewrite reopened but not yet staged "
    "finalizes the receipt with last_modified=None, because its older sequencer "
    "discards the object's last_modified, and the later rewrite notification "
    "is a duplicate that never fills it in"
)

CRASH_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in REWRITE_FLOWS
    for _, point in positioned_points(flow.trace)
]


def stale_redelivery_trace(flow: RewriteFlow) -> list[PortCall]:
    if flow.mode is SHA256 and flow.sequenced:
        return [RECEIPTS_FOR_OBJECT]

    return list(flow.trace[: flow.trace.index(REOPEN_REWRITTEN)])


def is_stale_resume_gap(
    flow: RewriteFlow, position: int, point: CrashPoint, redelivery: Redelivery
) -> bool:
    return (
        flow.mode is not SHA256
        and redelivery.stale_notification_settles_first
        and is_reopened_and_unstaged(flow, position, point)
    )


def redelivery_marks(
    flow: RewriteFlow, position: int, point: CrashPoint, redelivery: Redelivery
) -> list[pytest.MarkDecorator]:
    if not is_stale_resume_gap(flow, position, point, redelivery):
        return []

    return [
        pytest.mark.xfail(
            strict=True,
            raises=AssertionError,
            reason=STALE_NOTIFICATION_RESUMING_A_REWRITE_LEAVES_ITS_LAST_MODIFIED_EMPTY,
        )
    ]


REDELIVERY_CASES = [
    pytest.param(
        flow,
        point,
        redelivery,
        id=f"{flow.name}::{point}::{redelivery.name}",
        marks=redelivery_marks(flow, position, point, redelivery),
    )
    for flow in SEQUENCED_FLOWS
    for position, point in positioned_points(flow.trace)
    for redelivery in REDELIVERIES
]
GAP_REDELIVERY_CASES = [
    pytest.param(flow, point, redelivery, id=f"{flow.name}::{point}::{redelivery.name}")
    for flow in SEQUENCED_FLOWS
    for position, point in positioned_points(flow.trace)
    for redelivery in REDELIVERIES
    if is_stale_resume_gap(flow, position, point, redelivery)
]
BREAK_CASES = [
    pytest.param(
        flow,
        broken,
        id=f"{flow.name}::{broken.breaks.__name__}::{'+'.join(broken.caught_by)}",
    )
    for flow in SEQUENCED_FLOWS
    for broken in BROKEN_STALE_REDELIVERIES
    if broken.applies_to(flow)
]


class TestAStaleRedeliveryNeverRewritesAgain:
    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_a_stale_redelivery_after_the_rewrite_is_a_duplicate_that_only_gathers_evidence(
        self, flow: RewriteFlow
    ) -> None:
        run = fault_free_rewrite(flow)
        receipts = final_receipts(run.lake, (run.contract,))
        published = tuple(run.lake.sink.published)
        plan = TracingPlan()

        settlement = settle(run.lake, run.contract, [run.stale], plan)

        assert settlement.outcomes == (IngestOutcome.DUPLICATE,)
        assert settlement.attempts == 1
        assert plan.trace == stale_redelivery_trace(flow)
        assert final_receipts(run.lake, (run.contract,)) == receipts
        assert tuple(run.lake.sink.published) == published

    @pytest.mark.parametrize(("flow", "point"), CRASH_CASES)
    def test_every_notification_redelivered_after_a_crash_and_replay_changes_nothing(
        self, flow: RewriteFlow, point: CrashPoint
    ) -> None:
        run, _ = crashed_rewrite(flow, CrashPlan(point))
        receipts = final_receipts(run.lake, (run.contract,))
        published = tuple(run.lake.sink.published)

        settlement = settle(
            run.lake, run.contract, [run.stale, *run.events], CrashPlan()
        )

        assert settlement.outcomes == (IngestOutcome.DUPLICATE,) * 2
        assert final_receipts(run.lake, (run.contract,)) == receipts
        assert tuple(run.lake.sink.published) == published

    @pytest.mark.parametrize(("flow", "point", "redelivery"), REDELIVERY_CASES)
    def test_a_stale_notification_redelivered_around_a_crashed_rewrite_converges(
        self, flow: RewriteFlow, point: CrashPoint, redelivery: Redelivery
    ) -> None:
        reference = fault_free_rewrite(flow)
        actual = arrange_rewrite(flow)
        plan = CrashPlan(point)

        redeliver_after_crash(actual, plan, redelivery)

        assert plan.fired == (point,)
        verify_rewrite_replay(reference, actual)

    @pytest.mark.parametrize(("flow", "point", "redelivery"), GAP_REDELIVERY_CASES)
    def test_a_stale_notification_resuming_a_rewrite_converges_except_for_the_receipts_last_modified(
        self, flow: RewriteFlow, point: CrashPoint, redelivery: Redelivery
    ) -> None:
        reference = fault_free_rewrite(flow)
        actual = arrange_rewrite(flow)
        plan = CrashPlan(point)

        redeliver_after_crash(actual, plan, redelivery)

        assert plan.fired == (point,)
        verify_rewrite_replay_except_last_modified(reference, actual)


class TestStaleRedeliveryChecksDetectBreaks:
    @pytest.mark.parametrize(("flow", "broken"), BREAK_CASES)
    def test_a_stale_redelivery_that_rewrites_again_is_reported_by_each_check(
        self,
        flow: RewriteFlow,
        broken: BrokenRewrite,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reference = fault_free_rewrite(flow)
        actual = arrange_rewrite(flow)
        broken.breaks(monkeypatch)

        redeliver_after_crash(actual, CrashPlan(broken.crash_at), REWRITE_THEN_STALE)

        for check in broken.caught_by:
            with pytest.raises(AssertionError, match=f"{check} diverged"):
                verify_rewrite_replay(reference, actual, check)
