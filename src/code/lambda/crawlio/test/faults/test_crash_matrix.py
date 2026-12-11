from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.memory.receipt_store import _Lease
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import (
    ChangeStatus,
    Claim,
    ClaimStatus,
    Receipt,
    ReceiptStatus,
)
from crawlio.ports.receipt_store import ReceiptStore

from ..application.application_fixtures import (
    INVENTORY_WITH_QUANTITY,
    Lake,
    partition_key,
)
from ..application.ingest_fixtures import CONTRACT, TABLE_REF, VALUES, inventory_rows
from .convergence import (
    Convergence,
    ConvergenceInputs,
    final_receipts,
    partition_locations,
    partition_states,
    verify_fenced,
)
from .crash_harness import PAST_LEASE, TracingPlan, Worker, settle
from .fault_matrix import (
    AFTER_FIRST_PUBLISH,
    BROKEN_REPLAYS,
    FLOWS,
    KNOWN_EVENT_GAPS,
    OBSERVABLE_SCHEMAS,
    SPLIT_PARTITION_INVARIANTS,
    STAGED_REPLAY_POINTS,
    BrokenReplay,
    FlowEvent,
    IngestFlow,
    completes_receipts_as_ignored,
)

FLOW_BY_NAME = {flow.name: flow for flow in FLOWS}


@dataclass(frozen=True, slots=True)
class Arrangement:
    lake: Lake
    events: tuple[ObjectEvent, ...]
    versions: tuple[ObjectVersion, ...]

    def inputs(self, contract: TableContract) -> ConvergenceInputs:
        return ConvergenceInputs((contract,), self.versions, OBSERVABLE_SCHEMAS)


def event_of(lake: Lake, contract: TableContract, flow_event: FlowEvent) -> ObjectEvent:
    stored = flow_event.stored
    key = partition_key(contract, stored.values, stored.file_name)
    match flow_event.kind:
        case ObjectEventKind.CREATED:
            return lake.created(lake.put(key, stored.data))
        case ObjectEventKind.REMOVED:
            lake.objects.delete(key)

            return lake.removed(key)
        case ObjectEventKind.LIFECYCLE_EXPIRED:
            lake.objects.delete(key)

            return lake.expired(key)


def arrange(flow: IngestFlow) -> Arrangement:
    lake = Lake.create()
    if flow.table is not None:
        lake.create_table(flow.contract, flow.table)
    settled = [
        event_of(lake, flow.contract, FlowEvent(ObjectEventKind.CREATED, stored))
        for stored in flow.settled
    ]
    settle(lake, flow.contract, settled, CrashPlan())
    earlier = [event_of(lake, flow.contract, event) for event in flow.earlier]
    settle(lake, flow.contract, earlier, CrashPlan())
    events = tuple(event_of(lake, flow.contract, event) for event in flow.events)
    versions = tuple(
        event.version for event in (*settled, *events) if event.version is not None
    )

    return Arrangement(lake, events, versions)


def fault_free_run(flow: IngestFlow) -> Arrangement:
    arrangement = arrange(flow)
    settlement = settle(
        arrangement.lake, flow.contract, arrangement.events, CrashPlan()
    )
    assert settlement.attempts == 1
    assert settlement.outcomes == flow.outcomes

    return arrangement


def positioned_points(trace: Sequence[PortCall]) -> list[tuple[int, CrashPoint]]:
    seen: Counter[PortCall] = Counter()
    points: list[tuple[int, CrashPoint]] = []
    for position, call in enumerate(trace):
        seen[call] += 1
        points += [
            (position, CrashPoint(call, timing, seen[call])) for timing in CrashTiming
        ]

    return points


def holds_claim(trace: Sequence[PortCall], position: int, point: CrashPoint) -> bool:
    performed = position + (1 if point.timing is CrashTiming.AFTER else 0)

    return PortCall.RECEIPTS_CLAIM in trace[:performed]


def known_gap_marks(flow: IngestFlow, point: CrashPoint) -> list[pytest.MarkDecorator]:
    boundary = KNOWN_EVENT_GAPS.get((flow.name, str(point)))
    if boundary is None:
        return []

    return [
        pytest.mark.xfail(
            strict=True, raises=AssertionError, reason=f"A9 gap: {boundary}"
        )
    ]


CRASH_CASES = [
    pytest.param(
        flow, point, id=f"{flow.name}::{point}", marks=known_gap_marks(flow, point)
    )
    for flow in FLOWS
    for _, point in positioned_points(flow.trace)
]
POSITIONED_CASES = [
    pytest.param(flow, position, point, id=f"{flow.name}::{point}")
    for flow in FLOWS
    for position, point in positioned_points(flow.trace)
]
FENCING_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in FLOWS
    for position, point in positioned_points(flow.trace)
    if holds_claim(flow.trace, position, point)
]
EVENT_GAP_POINTS = [
    (flow, point)
    for flow in FLOWS
    for _, point in positioned_points(flow.trace)
    if (flow.name, str(point)) in KNOWN_EVENT_GAPS
]
EVENT_GAP_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow, point in EVENT_GAP_POINTS
]
EVENT_GAP_DIVERGENCES = [
    pytest.param(
        flow,
        point,
        invariant,
        id=f"{flow.name}::{point}::{invariant}",
        marks=pytest.mark.xfail(
            strict=True,
            raises=AssertionError,
            reason=f"A9 gap: {KNOWN_EVENT_GAPS[(flow.name, str(point))]}",
        ),
    )
    for flow, point in EVENT_GAP_POINTS
    for invariant in SPLIT_PARTITION_INVARIANTS
]
PUBLISHING_FLOWS = [flow for flow in FLOWS if PortCall.SINK_PUBLISH in flow.trace]
EFFECTS: dict[PortCall, Callable[[Lake, TableContract], int]] = {
    PortCall.SINK_PUBLISH: lambda lake, _: len(lake.sink.published),
    PortCall.CATALOG_CREATE_PARTITIONS: lambda lake, contract: len(
        partition_locations(lake, contract)
    ),
    PortCall.STATE_SAVE_PARTITION: lambda lake, contract: len(
        partition_states(lake, contract)
    ),
    PortCall.RECEIPTS_COMPLETE: lambda lake, contract: len(
        final_receipts(lake, (contract,))
    ),
}


@dataclass(frozen=True, slots=True)
class Takeover:
    receipts: ReceiptStore
    stale_claims: tuple[Claim, ...]
    successors: tuple[Claim, ...]

    @property
    def live_successors(self) -> list[Claim]:
        return [claim for claim in self.successors if claim.is_acquired]


def take_over_after_crash(flow: IngestFlow, point: CrashPoint) -> Takeover:
    actual = arrange(flow)
    crashed = Worker.over(actual.lake, flow.contract, CrashPlan(point))
    crashed.run(actual.events)
    actual.lake.clock.advance(PAST_LEASE)
    stale_claims = tuple(crashed.claims.acquired)
    successors = tuple(
        actual.lake.receipts.claim(claim.version, DEFAULT_LEASE)
        for claim in stale_claims
    )

    return Takeover(actual.lake.receipts, stale_claims, successors)


@dataclass(frozen=True, slots=True)
class Comparison:
    flow: IngestFlow
    reference: Arrangement
    actual: Arrangement

    def verify(self) -> None:
        Convergence(self.reference.lake, self.actual.lake).verify(
            self.actual.inputs(self.flow.contract)
        )


def replay_broken(replay: BrokenReplay, patch: pytest.MonkeyPatch) -> Comparison:
    flow = FLOW_BY_NAME[replay.flow]
    reference = fault_free_run(flow)
    replay.breaks(patch)
    actual = arrange(flow)
    settle(actual.lake, flow.contract, actual.events, CrashPlan(replay.point))

    return Comparison(flow, reference, actual)


class TestFlowTraces:
    @pytest.mark.parametrize("flow", FLOWS, ids=[flow.name for flow in FLOWS])
    def test_a_fault_free_run_makes_the_pinned_port_calls(
        self, flow: IngestFlow
    ) -> None:
        arrangement = arrange(flow)
        plan = TracingPlan()

        settlement = settle(arrangement.lake, flow.contract, arrangement.events, plan)

        assert [call.value for call in plan.trace] == [
            call.value for call in flow.trace
        ]
        assert settlement.outcomes == flow.outcomes
        assert settlement.attempts == 1


class TestCrashReplay:
    @pytest.mark.parametrize(("flow", "point"), CRASH_CASES)
    def test_replay_converges_with_the_fault_free_run(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)
        plan = CrashPlan(point)

        settle(actual.lake, flow.contract, actual.events, plan)

        assert plan.fired == (point,)
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))

    @pytest.mark.parametrize(("flow", "point"), FENCING_CASES)
    def test_the_crashed_worker_is_fenced_after_the_takeover(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        actual = arrange(flow)
        settlement = settle(actual.lake, flow.contract, actual.events, CrashPlan(point))
        before = final_receipts(actual.lake, (flow.contract,))

        verify_fenced(actual.lake.receipts, settlement.stale_claims)

        assert settlement.stale_claims
        assert final_receipts(actual.lake, (flow.contract,)) == before

    @pytest.mark.parametrize(("flow", "point"), FENCING_CASES)
    def test_the_crashed_worker_is_fenced_while_the_successor_holds_the_lease(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        takeover = take_over_after_crash(flow, point)
        successor_statuses = {claim.status for claim in takeover.successors}

        verify_fenced(takeover.receipts, takeover.stale_claims)

        assert successor_statuses <= {ClaimStatus.ACQUIRED, ClaimStatus.FINALIZED}
        for successor in takeover.live_successors:
            takeover.receipts.complete(
                successor, Receipt(successor.version, ReceiptStatus.IGNORED)
            )
            reclaimed = takeover.receipts.claim(successor.version, DEFAULT_LEASE)
            assert reclaimed.status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("flow", "position", "point"), POSITIONED_CASES)
    def test_the_crash_fires_at_the_pinned_call_and_one_replay_settles(
        self, flow: IngestFlow, position: int, point: CrashPoint
    ) -> None:
        actual = arrange(flow)
        plan = TracingPlan(point)

        settlement = settle(actual.lake, flow.contract, actual.events, plan)

        assert plan.fired == (point,)
        assert plan.trace[: position + 1] == list(flow.trace[: position + 1])
        assert settlement.attempts == 2

    @pytest.mark.parametrize(("flow", "point"), EVENT_GAP_CASES)
    def test_replay_converges_on_everything_but_the_events(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)

        settle(actual.lake, flow.contract, actual.events, CrashPlan(point))

        Convergence(reference.lake, actual.lake).verify_without(
            actual.inputs(flow.contract), *SPLIT_PARTITION_INVARIANTS
        )

    @pytest.mark.parametrize(("flow", "point", "invariant"), EVENT_GAP_DIVERGENCES)
    def test_replay_keeps_the_fault_free_events_and_announcements(
        self, flow: IngestFlow, point: CrashPoint, invariant: str
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)

        settle(actual.lake, flow.contract, actual.events, CrashPlan(point))

        Convergence(reference.lake, actual.lake).verify_only(
            actual.inputs(flow.contract), invariant
        )

    @pytest.mark.parametrize("call", list(EFFECTS))
    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_a_crash_keeps_the_effect_of_a_call_only_when_it_comes_after(
        self, call: PortCall, timing: CrashTiming
    ) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        actual = arrange(flow)
        crashed = Worker.over(
            actual.lake, flow.contract, CrashPlan(CrashPoint(call, timing))
        )

        crashed.run(actual.events)

        expected = 1 if timing is CrashTiming.AFTER else 0
        assert EFFECTS[call](actual.lake, flow.contract) == expected

    @pytest.mark.parametrize("flow", PUBLISHING_FLOWS, ids=lambda flow: flow.name)
    def test_a_crash_after_the_first_publish_redelivers_the_same_ids(
        self, flow: IngestFlow
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)

        settle(
            actual.lake, flow.contract, actual.events, CrashPlan(AFTER_FIRST_PUBLISH)
        )

        deliveries = Counter(envelope.id for envelope in actual.lake.sink.published)
        assert set(deliveries.values()) <= {1, 2}
        assert 2 in deliveries.values()
        assert len(deliveries) == len(reference.lake.sink.published)


class TestConvergenceChecker:
    @pytest.mark.parametrize("flow", FLOWS, ids=[flow.name for flow in FLOWS])
    def test_two_fault_free_runs_converge(self, flow: IngestFlow) -> None:
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)

        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))

    def test_a_missing_partition_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        table = actual.lake.table(flow.contract)
        assert table is not None
        actual.lake.catalog.delete_partitions(table, [VALUES])

        with pytest.raises(
            AssertionError,
            match=r"catalog diverged for partitions of example_db\.inventory",
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_a_different_table_schema_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        table = actual.lake.table(flow.contract)
        assert table is not None
        actual.lake.catalog.update_schema(table, INVENTORY_WITH_QUANTITY)

        with pytest.raises(
            AssertionError, match=r"catalog diverged for table example_db\.inventory"
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_a_receipt_only_the_crash_run_holds_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        extra = actual.lake.put_in_partition(
            flow.contract, VALUES, "extra.parquet", inventory_rows(1)
        )
        claim = actual.lake.receipts.claim(extra, DEFAULT_LEASE)
        actual.lake.receipts.complete(
            claim, Receipt(extra, ReceiptStatus.REJECTED, table=TABLE_REF)
        )

        with pytest.raises(AssertionError, match="receipts diverged for s3://"):
            Convergence(reference.lake, actual.lake).verify(
                ConvergenceInputs((flow.contract,), (extra,), OBSERVABLE_SCHEMAS)
            )

    def test_a_receipt_without_its_partition_and_counts_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = arrange(flow)
        version = actual.versions[0]
        claim = actual.lake.receipts.claim(version, DEFAULT_LEASE)
        actual.lake.receipts.complete(
            claim, Receipt(version, ReceiptStatus.COMMITTED, table=TABLE_REF)
        )

        with pytest.raises(AssertionError, match="receipts diverged for s3://"):
            Convergence(reference.lake, actual.lake).verify_receipts(
                actual.inputs(flow.contract)
            )

    def test_a_receipt_completed_at_another_instant_is_tolerated(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = arrange(flow)
        actual.lake.clock.advance(PAST_LEASE)
        settle(actual.lake, flow.contract, actual.events, CrashPlan())

        Convergence(reference.lake, actual.lake).verify_receipts(
            actual.inputs(flow.contract)
        )

    def test_a_schema_only_the_crash_run_remembered_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        actual.lake.state.remember_schema(
            TABLE_REF,
            INVENTORY_WITH_QUANTITY,
            actual.versions[0],
            actual.lake.clock.now(),
        )

        with pytest.raises(
            AssertionError,
            match=r"remembered schemas diverged for columns of example_db\.inventory",
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_an_event_the_crash_run_never_published_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        first = reference.lake.sink.published[0]
        reference.lake.sink.publish([replace(first, id="extra-event")])

        with pytest.raises(AssertionError, match="fault-free run published"):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_an_event_only_the_crash_run_published_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        first = actual.lake.sink.published[0]
        actual.lake.sink.publish([replace(first, id="extra-event")])

        with pytest.raises(AssertionError, match="crash run published"):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_an_event_id_published_with_different_content_is_reported(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        first = actual.lake.sink.published[0]
        actual.lake.sink.publish([replace(first, detail={"changed": "yes"})])

        with pytest.raises(AssertionError, match="events diverged for envelope"):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_redelivery_with_another_correlation_id_is_tolerated(self) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        first = actual.lake.sink.published[0]
        actual.lake.sink.publish([replace(first, correlation_id="message-2")])

        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))

    def test_a_removal_published_under_two_ids_is_reported(self) -> None:
        flow = FLOW_BY_NAME["expire-removes-partition"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        removed = next(
            envelope
            for envelope in actual.lake.sink.published
            if envelope.type is EventType.PARTITION_REMOVED
        )
        actual.lake.sink.publish([replace(removed, id="replayed-removal")])

        with pytest.raises(
            AssertionError,
            match=r"published under 2 different ids.*one id per table\+partition",
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_an_extra_change_record_is_reported(self) -> None:
        flow = FLOW_BY_NAME["evolve-adds-column"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        change = next(actual.lake.state.changes(TABLE_REF))
        actual.lake.state.record_change(replace(change, id="extra-change"))

        with pytest.raises(
            AssertionError,
            match=r"change records diverged for ids of example_db\.inventory",
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_a_different_change_status_is_reported(self) -> None:
        flow = FLOW_BY_NAME["evolve-adds-column"]
        reference = fault_free_run(flow)
        actual = fault_free_run(flow)
        change = next(actual.lake.state.changes(TABLE_REF))
        actual.lake.state.record_change(change.with_status(ChangeStatus.PROPOSED))

        with pytest.raises(
            AssertionError,
            match=r"change records diverged for statuses of example_db\.inventory",
        ):
            Convergence(reference.lake, actual.lake).verify(
                actual.inputs(flow.contract)
            )

    def test_a_live_claim_is_reported_as_not_fenced(self) -> None:
        lake = Lake.create()
        version = lake.put_in_partition(
            CONTRACT, VALUES, "live.parquet", inventory_rows(1)
        )
        claim = lake.receipts.claim(version, DEFAULT_LEASE)

        with pytest.raises(AssertionError, match="fencing failed"):
            verify_fenced(lake.receipts, [claim])

    def test_verifying_without_receipts_skips_only_the_receipt_invariant(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        reference = fault_free_run(flow)
        completes_receipts_as_ignored(monkeypatch)
        actual = arrange(flow)
        settle(actual.lake, flow.contract, actual.events, CrashPlan())
        convergence = Convergence(reference.lake, actual.lake)

        convergence.verify_except_receipts(actual.inputs(flow.contract))

        with pytest.raises(AssertionError, match="receipts diverged for s3://"):
            convergence.verify(actual.inputs(flow.contract))


class TestCheckerDetectsBrokenReplays:
    @pytest.mark.parametrize(
        "replay",
        BROKEN_REPLAYS,
        ids=[replay.breaks.__name__ for replay in BROKEN_REPLAYS],
    )
    def test_a_replay_broken_in_the_real_run_is_reported(
        self, replay: BrokenReplay, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comparison = replay_broken(replay, monkeypatch)

        with pytest.raises(AssertionError, match=replay.reported_as):
            comparison.verify()

    def test_a_store_that_ignores_claim_tokens_fails_the_fencing_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        flow = FLOW_BY_NAME["register-new-partition"]
        point = CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE)
        monkeypatch.setattr(
            _Lease, "is_held_by", lambda lease, claim: lease.version == claim.version
        )
        takeover = take_over_after_crash(flow, point)

        with pytest.raises(AssertionError, match="fencing failed"):
            verify_fenced(takeover.receipts, takeover.stale_claims)


class TestFaultFreeReference:
    @pytest.mark.parametrize("flow", FLOWS, ids=[flow.name for flow in FLOWS])
    def test_the_reference_and_the_crash_run_start_from_the_same_inputs(
        self, flow: IngestFlow
    ) -> None:
        reference = arrange(flow)
        actual = arrange(flow)

        assert reference.events == actual.events
        assert reference.versions == actual.versions
        assert reference.lake.clock.now() == actual.lake.clock.now()

    @pytest.mark.parametrize("flow", FLOWS, ids=[flow.name for flow in FLOWS])
    def test_the_reference_receipts_every_object_and_publishes_each_event_once(
        self, flow: IngestFlow
    ) -> None:
        reference = fault_free_run(flow)

        deliveries = Counter(envelope.id for envelope in reference.lake.sink.published)

        assert set(final_receipts(reference.lake, (flow.contract,))) == set(
            reference.versions
        )
        assert set(deliveries.values()) == {1}


class TestCrashMatrix:
    def test_a_repeated_call_is_crashed_before_and_after_each_occurrence(self) -> None:
        trace = [
            PortCall.RECEIPTS_CLAIM,
            PortCall.RECEIPTS_STAGE,
            PortCall.RECEIPTS_CLAIM,
        ]

        points = positioned_points(trace)

        assert [(position, str(point)) for position, point in points] == [
            (0, "before receipts.claim #1"),
            (0, "after receipts.claim #1"),
            (1, "before receipts.stage #1"),
            (1, "after receipts.stage #1"),
            (2, "before receipts.claim #2"),
            (2, "after receipts.claim #2"),
        ]

    def test_every_pinned_port_call_is_a_crash_case(self) -> None:
        assert len(CRASH_CASES) == 2 * sum(len(flow.trace) for flow in FLOWS)

    def test_every_known_gap_names_a_real_crash_case(self) -> None:
        cases = {
            (flow.name, str(point))
            for flow in FLOWS
            for _, point in positioned_points(flow.trace)
        }

        assert STAGED_REPLAY_POINTS | set(KNOWN_EVENT_GAPS) <= cases
