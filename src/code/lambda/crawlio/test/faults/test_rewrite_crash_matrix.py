from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import CrashPlan, CrashPoint
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.domain.identity import WriteEvidence
from crawlio.domain.state import Claim, ClaimStatus, Receipt, ReceiptStatus

from .convergence import final_receipts, verify_fenced
from .crash_harness import PAST_LEASE, TracingPlan, Worker, settle
from .replay_harness import positioned_points
from .rewrite_breaks import BROKEN_REWRITES, BrokenRewrite, ignores_claim_tokens
from .rewrite_fault_matrix import (
    CLAIM,
    REOPEN_REWRITTEN,
    REWRITE_FLOWS,
    REWRITE_ORDINAL,
    RewriteFlow,
    RewrittenLake,
    arrange_rewrite,
)
from .rewrite_verification import (
    ACQUIRING_CLAIM_NUMBER,
    CRASH_BEFORE_COMPLETE,
    FLOW_IDS,
    POSITIONED_CASES,
    crashed_rewrite,
    fault_free_rewrite,
    holds_rewrite_claim,
    is_reopened_and_unfinished,
    replay_outcome,
    verify_rewrite_outcome,
    verify_rewrite_replay,
)

CRASH_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in REWRITE_FLOWS
    for _, point in positioned_points(flow.trace)
]
BREAK_CASES = [
    pytest.param(
        flow,
        broken,
        id=f"{flow.name}::{broken.breaks.__name__}::{'+'.join(broken.caught_by)}",
    )
    for flow in REWRITE_FLOWS
    for broken in BROKEN_REWRITES
    if broken.applies_to(flow)
]


@dataclass(frozen=True, slots=True)
class RewriteTakeover:
    run: RewrittenLake
    stale_claims: tuple[Claim, ...]
    successor: Claim

    @property
    def every_old_claim(self) -> tuple[Claim, ...]:
        return (*self.stale_claims, *self.run.spent_claims)


def take_over_rewrite_after_crash(
    flow: RewriteFlow, point: CrashPoint
) -> RewriteTakeover:
    run = arrange_rewrite(flow)
    crashed = Worker.over(run.lake, run.contract, CrashPlan(point))
    crashed.run(run.events)
    run.lake.clock.advance(PAST_LEASE)
    successor = run.lake.receipts.claim(run.first, DEFAULT_LEASE)

    return RewriteTakeover(run, tuple(crashed.claims.acquired), successor)


class TestRewriteFlowTraces:
    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_a_fault_free_rewrite_makes_the_pinned_port_calls(
        self, flow: RewriteFlow
    ) -> None:
        arranged = arrange_rewrite(flow)
        plan = TracingPlan()

        settlement = settle(arranged.lake, arranged.contract, arranged.events, plan)

        assert [call.value for call in plan.trace] == [
            call.value for call in flow.trace
        ]
        assert settlement.outcomes == (flow.variant.first_outcome,)
        assert settlement.attempts == 1

    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_the_fault_free_rewrite_finalizes_the_second_write_of_the_generation(
        self, flow: RewriteFlow
    ) -> None:
        verify_rewrite_outcome(fault_free_rewrite(flow))

    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_the_rewrite_repeats_the_generation_with_only_the_flows_evidence(
        self, flow: RewriteFlow
    ) -> None:
        arranged = arrange_rewrite(flow)
        notified_version = arranged.events[0].version

        assert notified_version is not None
        assert notified_version.key == arranged.first.key
        assert notified_version.etag == arranged.first.etag
        assert notified_version.version_id is None
        assert notified_version.checksum is None
        assert (notified_version.sequencer is not None) == flow.sequenced
        assert notified_version.last_modified is None

    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_the_reference_and_the_crash_run_start_from_the_same_inputs(
        self, flow: RewriteFlow
    ) -> None:
        reference = arrange_rewrite(flow)
        actual = arrange_rewrite(flow)

        assert reference.events == actual.events
        assert reference.stale == actual.stale
        assert (reference.first, reference.second) == (actual.first, actual.second)
        assert reference.lake.clock.now() == actual.lake.clock.now()
        assert reference.lake.sink.published == actual.lake.sink.published


class TestRewriteCrashReplay:
    @pytest.mark.parametrize(("flow", "point"), CRASH_CASES)
    def test_replay_converges_with_the_fault_free_rewrite(
        self, flow: RewriteFlow, point: CrashPoint
    ) -> None:
        reference = fault_free_rewrite(flow)
        plan = CrashPlan(point)

        actual, _ = crashed_rewrite(flow, plan)

        assert plan.fired == (point,)
        verify_rewrite_replay(reference, actual)

    @pytest.mark.parametrize(("flow", "point"), CRASH_CASES)
    def test_a_later_listing_of_the_rewrite_does_not_reopen_it_again(
        self, flow: RewriteFlow, point: CrashPoint
    ) -> None:
        reference = fault_free_rewrite(flow)
        rewrite_time = final_receipts(reference.lake, (reference.contract,))[
            reference.first
        ].last_modified
        actual, _ = crashed_rewrite(flow, CrashPlan(point))

        assert rewrite_time is not None
        assert (
            final_receipts(actual.lake, (actual.contract,))[actual.first].last_modified
            == rewrite_time
        )
        assert not actual.lake.receipts.reopen_rewritten(
            actual.first, WriteEvidence(None, rewrite_time)
        )

    @pytest.mark.parametrize(("flow", "position", "point"), POSITIONED_CASES)
    def test_the_crash_fires_at_the_pinned_call_and_one_replay_settles(
        self, flow: RewriteFlow, position: int, point: CrashPoint
    ) -> None:
        plan = TracingPlan(point)

        _, settlement = crashed_rewrite(flow, plan)

        assert plan.fired == (point,)
        assert plan.trace[: position + 1] == list(flow.trace[: position + 1])
        assert settlement.attempts == 2
        assert settlement.outcomes == (replay_outcome(flow, point),)


class TestRewriteFencing:
    @pytest.mark.parametrize(("flow", "position", "point"), POSITIONED_CASES)
    def test_every_old_claim_is_fenced_after_the_replay(
        self, flow: RewriteFlow, position: int, point: CrashPoint
    ) -> None:
        run, settlement = crashed_rewrite(flow, CrashPlan(point))
        before = final_receipts(run.lake, (run.contract,))

        verify_fenced(run.lake.receipts, (*settlement.stale_claims, *run.spent_claims))

        assert bool(settlement.stale_claims) == holds_rewrite_claim(
            flow, position, point
        )
        assert final_receipts(run.lake, (run.contract,)) == before

    @pytest.mark.parametrize(("flow", "position", "point"), POSITIONED_CASES)
    def test_every_old_claim_is_fenced_while_the_successor_holds_the_lease(
        self, flow: RewriteFlow, position: int, point: CrashPoint
    ) -> None:
        takeover = take_over_rewrite_after_crash(flow, point)
        successor = takeover.successor
        receipts = takeover.run.lake.receipts

        verify_fenced(receipts, takeover.every_old_claim)

        assert successor.is_acquired == is_reopened_and_unfinished(
            flow, position, point
        )
        if successor.is_acquired:
            assert successor.write_ordinal == REWRITE_ORDINAL
            receipts.complete(
                successor, Receipt(successor.version, ReceiptStatus.IGNORED)
            )
            assert receipts.claim(successor.version, DEFAULT_LEASE).status is (
                ClaimStatus.FINALIZED
            )
        verify_fenced(receipts, takeover.every_old_claim)


class TestRewriteChecksDetectBreaks:
    @pytest.mark.parametrize(("flow", "broken"), BREAK_CASES)
    def test_a_rewrite_broken_in_the_real_run_is_reported_by_each_check(
        self,
        flow: RewriteFlow,
        broken: BrokenRewrite,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reference = fault_free_rewrite(flow)
        actual = arrange_rewrite(flow)
        broken.breaks(monkeypatch)

        settle(actual.lake, actual.contract, actual.events, CrashPlan(broken.crash_at))

        for check in broken.caught_by:
            with pytest.raises(AssertionError, match=f"{check} diverged"):
                verify_rewrite_replay(reference, actual, check)

    @pytest.mark.parametrize("flow", REWRITE_FLOWS, ids=FLOW_IDS)
    def test_a_store_that_ignores_claim_tokens_fails_the_fencing_check(
        self, flow: RewriteFlow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ignores_claim_tokens(monkeypatch)
        takeover = take_over_rewrite_after_crash(flow, CRASH_BEFORE_COMPLETE)

        with pytest.raises(AssertionError, match="fencing failed"):
            verify_fenced(takeover.run.lake.receipts, takeover.every_old_claim)


class TestRewriteMatrix:
    def test_every_pinned_port_call_is_a_crash_case(self) -> None:
        assert len(CRASH_CASES) == 2 * sum(len(flow.trace) for flow in REWRITE_FLOWS)

    def test_the_matrix_covers_both_integrity_modes_and_both_kinds_of_evidence(
        self,
    ) -> None:
        assert {(flow.mode, flow.sequenced) for flow in REWRITE_FLOWS} == {
            (mode, sequenced)
            for mode in {flow.mode for flow in REWRITE_FLOWS}
            for sequenced in (True, False)
        }
        assert len(REWRITE_FLOWS) == 12
        assert len({flow.name for flow in REWRITE_FLOWS}) == 12

    def test_every_flow_reopens_once_and_claims_twice(self) -> None:
        for flow in REWRITE_FLOWS:
            assert flow.trace.count(REOPEN_REWRITTEN) == 1
            assert flow.trace.count(CLAIM) == ACQUIRING_CLAIM_NUMBER
