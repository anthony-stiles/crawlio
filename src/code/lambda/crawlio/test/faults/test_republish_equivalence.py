from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.memory.event_sink import FailingSink
from crawlio.application.ingest_work import IngestOutcome, RepublishOutcome
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.ports.event_sink import EventSink

from .convergence import Convergence, final_receipts
from .fault_matrix import FLOWS, IngestFlow
from .replay_harness import (
    FLOW_BY_NAME,
    PAST_LEASE,
    Arrangement,
    HookedPlan,
    IngestWorker,
    arrange,
    is_terminal,
    merged_sink_view,
    positioned_points,
    scenario_of,
    settle,
    versions_of,
)

REPUBLISHED = RepublishOutcome.REPUBLISHED
ALREADY_FINAL = RepublishOutcome.ALREADY_FINAL
NOT_STAGED = RepublishOutcome.NOT_STAGED
FAILED = RepublishOutcome.FAILED
AVAILABLE = EventType.PARTITION_AVAILABLE
CHANGED = EventType.SCHEMA_CHANGED
PROPOSED = EventType.SCHEMA_CHANGE_PROPOSED
QUARANTINED = EventType.SCHEMA_QUARANTINED
REJECTED = EventType.OBJECT_REJECTED
REPUBLISH_CALLS = frozenset(
    {
        PortCall.RECEIPTS_CLAIM,
        PortCall.RECEIPTS_COMPLETE,
        PortCall.RECEIPTS_RELEASE,
        PortCall.SINK_PUBLISH,
        PortCall.STATE_CHANGES,
        PortCall.STATE_RECORD_CHANGE,
    }
)
EMITTED_TYPES: dict[str, frozenset[EventType]] = {
    "register-new-partition": frozenset({AVAILABLE}),
    "register-existing-partition": frozenset({AVAILABLE}),
    "register-batch": frozenset({AVAILABLE}),
    "register-batch-same-partition": frozenset({AVAILABLE}),
    "bootstrap-first-object": frozenset({CHANGED, AVAILABLE}),
    "evolve-adds-column": frozenset({CHANGED, AVAILABLE}),
    "propose-change": frozenset({PROPOSED, AVAILABLE}),
    "quarantine-change": frozenset({QUARANTINED}),
    "quarantine-missing-table": frozenset({QUARANTINED}),
    "reject-corrupt-object": frozenset({REJECTED}),
}
STAGING_FLOWS = [flow for flow in FLOWS if PortCall.RECEIPTS_STAGE in flow.trace]
SINGLE_EVENT_FLOWS = [flow for flow in STAGING_FLOWS if len(flow.events) == 1]


def calls_performed(position: int, point: CrashPoint) -> int:
    return position + (1 if point.timing is CrashTiming.AFTER else 0)


def last_stage_of(flow: IngestFlow) -> int:
    return max(
        index
        for index, call in enumerate(flow.trace)
        if call is PortCall.RECEIPTS_STAGE
    )


STAGED_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in STAGING_FLOWS
    for position, point in positioned_points(flow.trace)
    if calls_performed(position, point) > last_stage_of(flow)
]
UNSTAGED_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in SINGLE_EVENT_FLOWS
    for position, point in positioned_points(flow.trace)
    if calls_performed(position, point) <= last_stage_of(flow)
]


def by_id(envelope: Envelope) -> str:
    return envelope.id


def crashed(flow: IngestFlow, point: CrashPoint) -> Arrangement:
    arrangement = arrange(flow)
    worker = IngestWorker.over(arrangement.lake, arrangement.contract, CrashPlan(point))
    with pytest.raises(SimulatedCrash):
        worker.handle(arrangement.events)
    arrangement.lake.clock.advance(PAST_LEASE)

    return arrangement


@dataclass(frozen=True, slots=True)
class Republished:
    outcomes: Mapping[ObjectVersion, RepublishOutcome]
    trace: tuple[PortCall, ...]


def republish(arrangement: Arrangement, sink: EventSink | None = None) -> Republished:
    plan = HookedPlan()
    worker = IngestWorker.over(arrangement.lake, arrangement.contract, plan, sink)
    outcomes = worker.service.republish(versions_of(arrangement.events))

    return Republished(outcomes, tuple(plan.trace))


class TestRepublishAfterACrashOnceEverythingIsStaged:
    @pytest.mark.parametrize(("flow", "point"), STAGED_CASES)
    def test_leaves_the_lake_as_a_redelivery_of_the_batch_does(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        republishing = crashed(flow, point)
        redelivering = crashed(flow, point)
        finished = final_receipts(republishing.lake, (flow.contract,))

        republished = republish(republishing)
        settle(redelivering.lake, redelivering.contract, redelivering.events)

        Convergence(redelivering.lake, republishing.lake).verify(republishing.inputs())
        assert dict(republished.outcomes) == {
            version: ALREADY_FINAL if version in finished else REPUBLISHED
            for version in versions_of(republishing.events)
        }

    @pytest.mark.parametrize(("flow", "point"), STAGED_CASES)
    def test_publishes_the_same_envelopes_a_redelivery_publishes(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        republishing = crashed(flow, point)
        redelivering = crashed(flow, point)

        republish(republishing)
        settle(redelivering.lake, redelivering.contract, redelivering.events)

        assert sorted(republishing.lake.sink.published, key=by_id) == sorted(
            redelivering.lake.sink.published, key=by_id
        )

    @pytest.mark.parametrize(("flow", "point"), STAGED_CASES)
    def test_claims_each_version_and_publishes_once_without_touching_the_lake(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        arrangement = crashed(flow, point)

        republished = republish(arrangement)

        calls = Counter(republished.trace)
        publishes = 1 if REPUBLISHED in republished.outcomes.values() else 0
        assert set(calls) <= REPUBLISH_CALLS
        assert calls[PortCall.RECEIPTS_CLAIM] == len(republished.outcomes)
        assert calls[PortCall.SINK_PUBLISH] == publishes


class TestRepublishBeforeAnythingIsStaged:
    @pytest.mark.parametrize(("flow", "point"), UNSTAGED_CASES)
    def test_reports_not_staged_and_leaves_the_redelivery_unobstructed(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        reference = scenario_of(flow).reference()
        arrangement = crashed(flow, point)

        republished = republish(arrangement)
        settlement = settle(arrangement.lake, arrangement.contract, arrangement.events)

        (version,) = versions_of(arrangement.events)
        assert dict(republished.outcomes) == {version: NOT_STAGED}
        assert Counter(republished.trace) == {
            PortCall.RECEIPTS_CLAIM: 1,
            PortCall.RECEIPTS_RELEASE: 1,
        }
        assert IngestOutcome.BUSY not in settlement.first
        Convergence(reference.lake, arrangement.lake).verify(arrangement.inputs())


@dataclass(frozen=True, slots=True)
class Rejection:
    flow: IngestFlow
    types: frozenset[EventType] | None

    @property
    def label(self) -> str:
        if self.types is None:
            return f"{self.flow.name}::all"
        (only,) = self.types

        return f"{self.flow.name}::{only.value}"

    def sink_over(self, reference: Arrangement) -> FailingSink:
        if self.types is None:
            return FailingSink.failing_all()
        rejected = [
            envelope.id
            for envelope in reference.emitted()
            if envelope.type in self.types
        ]
        assert rejected

        return FailingSink.failing(rejected)


REJECTIONS = [
    *(
        Rejection(flow, frozenset({emitted}))
        for flow in STAGING_FLOWS
        for emitted in sorted(EMITTED_TYPES[flow.name])
    ),
    *(
        Rejection(flow, None)
        for flow in STAGING_FLOWS
        if len(EMITTED_TYPES[flow.name]) > 1
    ),
]


class TestRepublishAgainstARefusingSink:
    @pytest.mark.parametrize("rejection", REJECTIONS, ids=lambda each: each.label)
    def test_fails_every_version_until_the_sink_accepts_then_converges_with_the_reference(
        self, rejection: Rejection
    ) -> None:
        reference = scenario_of(rejection.flow).reference()
        actual = arrange(rejection.flow)
        first_sink = rejection.sink_over(reference)
        second_sink = rejection.sink_over(reference)
        ingested = IngestWorker.over(
            actual.lake, actual.contract, sink=first_sink
        ).handle(actual.events)

        refused = republish(actual, second_sink)
        finalized_while_refused = final_receipts(actual.lake, (actual.contract,))
        recovered = republish(actual)

        assert not is_terminal(ingested)
        assert set(refused.outcomes.values()) == {FAILED}
        assert not set(versions_of(actual.events)) & set(finalized_while_refused)
        assert set(recovered.outcomes.values()) == {REPUBLISHED}
        Convergence(
            reference.lake, merged_sink_view(actual.lake, first_sink, second_sink)
        ).verify(actual.inputs())

    def test_republishes_only_the_version_whose_announcement_is_refused(self) -> None:
        flow = FLOW_BY_NAME["register-batch"]
        reference = scenario_of(flow).reference()
        announcements = [
            envelope.id
            for envelope in reference.emitted()
            if envelope.type is AVAILABLE
        ]
        actual = arrange(flow)
        staging_sink = FailingSink.failing_all()
        IngestWorker.over(actual.lake, actual.contract, sink=staging_sink).handle(
            actual.events
        )
        partial_sink = FailingSink.failing(announcements[:1])

        partial = republish(actual, partial_sink)
        recovered = republish(actual)

        refused = {v for v, outcome in partial.outcomes.items() if outcome is FAILED}
        assert Counter(partial.outcomes.values()) == {FAILED: 1, REPUBLISHED: 1}
        assert Counter(recovered.outcomes.values()) == {
            REPUBLISHED: 1,
            ALREADY_FINAL: 1,
        }
        assert refused == {
            v for v, outcome in recovered.outcomes.items() if outcome is REPUBLISHED
        }
        Convergence(
            reference.lake, merged_sink_view(actual.lake, staging_sink, partial_sink)
        ).verify(actual.inputs())
