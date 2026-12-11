from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.application.schema_committer import SchemaCommitter
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion, PartitionRef
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.catalog import PartitionBatchFailed
from crawlio.ports.event_sink import EventSink, PublishResult

from ..application.application_fixtures import (
    CORRELATION_ID,
    DEPLOYMENT,
    NOW,
    Lake,
    table_ref_of,
)
from ..application.ingest_fixtures import VALUES
from ..application.partition_repair_fixtures import STRAY_DIRECTORY
from .convergence import Convergence, ConvergenceInputs
from .crash_harness import TracingPlan
from .fault_matrix import INVENTORY_FIRST, OBSERVABLE_SCHEMAS
from .repair_fault_matrix import (
    GRACE,
    KNOWN_REPAIR_GAPS,
    REPAIR_FLOWS,
    REPAIR_GAP_INVARIANTS,
    TABLE_MISSING_POINTS_BEFORE_DELIVERY,
    RepairFlow,
)
from .replay_harness import HookedPlan

RETRY_DELAY = timedelta(minutes=5)
MAX_RETRIES = 4
CONFLICT_ATTEMPTS = (1, 2, 3)
INTERRUPTIONS = (SimulatedCrash, RepairPublishFailed, PartitionBatchFailed)
PARTITION_WRITES = (
    PortCall.CATALOG_CREATE_PARTITIONS,
    PortCall.CATALOG_DELETE_PARTITIONS,
)


class RefusingSink:
    def __init__(self, inner: RecordingSink, refused: frozenset[EventType]) -> None:
        self._inner = inner
        self._refused = refused
        self.refusals: list[str] = []

    @property
    def name(self) -> str:
        return "refusing"

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        refused = [envelope for envelope in envelopes if envelope.type in self._refused]
        self._inner.publish([e for e in envelopes if e.type not in self._refused])
        self.refusals += [envelope.id for envelope in refused]

        return PublishResult(frozenset(envelope.id for envelope in refused))


@dataclass(frozen=True, slots=True)
class RepairWorker:
    repair: PartitionRepair

    @classmethod
    def over(
        cls,
        lake: Lake,
        contract: TableContract,
        plan: CrashPlan,
        sink: EventSink | None = None,
    ) -> RepairWorker:
        registry = lake.registry(contract)
        objects = FaultInjectingObjectStore(lake.objects, plan)
        catalog = OwnedCatalog(FaultInjectingCatalog(lake.catalog, plan), DEPLOYMENT)
        state = FaultInjectingStateStore(lake.state, plan)
        route = SinkRoute(
            FaultInjectingEventSink(lake.sink if sink is None else sink, plan)
        )

        return cls(
            PartitionRepair(
                registry,
                objects,
                PartitionContents(objects, registry),
                InspectorFactory(PyArrowFooterDecoder()),
                SchemaCommitter(
                    catalog,
                    TableCache(catalog),
                    state,
                    FaultInjectingArchive(lake.archive, plan),
                    lake.clock,
                ),
                PartitionRegistrar(catalog, state, lake.clock),
                catalog,
                state,
                SinkRouter([route]),
                lake.envelopes,
                lake.clock,
            )
        )

    def apply(self, item: ReconcileItem) -> RepairOutcome | None:
        try:
            return self.repair.apply(item, CORRELATION_ID)
        except INTERRUPTIONS:
            return None


@dataclass(frozen=True, slots=True)
class Settlement:
    outcomes: tuple[RepairOutcome, ...]
    interrupted: bool


@dataclass(frozen=True, slots=True)
class Arrangement:
    lake: Lake
    item: ReconcileItem
    versions: tuple[ObjectVersion, ...]

    def inputs(self, contract: TableContract) -> ConvergenceInputs:
        return ConvergenceInputs((contract,), self.versions, OBSERVABLE_SCHEMAS)


def item_of(flow: RepairFlow) -> ReconcileItem:
    ref = table_ref_of(flow.contract)
    if flow.action is ReconcileAction.REPORT_VIOLATION:
        return ReconcileItem(ref, (), flow.action, STRAY_DIRECTORY, True)
    directory = PartitionContents.directory_of(flow.contract, VALUES)

    return ReconcileItem(ref, VALUES, flow.action, directory, True)


def empty_candidate(flow: RepairFlow, empty_for: timedelta) -> PartitionState:
    partition = PartitionRef(
        table_ref_of(flow.contract), flow.contract.layout.names, VALUES
    )
    since = NOW - empty_for
    directory = PartitionContents.directory_of(flow.contract, VALUES)

    return PartitionState(
        partition, PartitionStatus.EMPTY_CANDIDATE, directory, since, since
    )


def arrange(flow: RepairFlow) -> Arrangement:
    lake = Lake.create()
    if flow.table is not None:
        lake.create_table(flow.contract, flow.table)
    versions = tuple(
        lake.put_in_partition(
            flow.contract, stored.values, stored.file_name, stored.data
        )
        for stored in flow.stored
    )
    if flow.cataloged:
        lake.add_catalog_partition(flow.contract, VALUES)
    if flow.empty_for is not None:
        lake.state.save_partition(empty_candidate(flow, flow.empty_for))

    return Arrangement(lake, item_of(flow), versions)


def settle(
    lake: Lake,
    flow: RepairFlow,
    item: ReconcileItem,
    plan: CrashPlan,
    sink: EventSink | None = None,
    retry_plans: Sequence[CrashPlan] = (),
) -> Settlement:
    first = RepairWorker.over(lake, flow.contract, plan, sink).apply(item)
    outcomes = [] if first is None else [first]
    interrupted = first is None
    if flow.created_before_retry is not None:
        lake.create_table(flow.contract, flow.created_before_retry)
    pending = (
        first is None
        or first is RepairOutcome.CONFLICTED
        or flow.created_before_retry is not None
    )
    plans = list(retry_plans)
    retries = 0
    while pending:
        assert retries < MAX_RETRIES, f"replay never settled after {retries} retries"
        lake.clock.advance(RETRY_DELAY)
        replay_plan = plans.pop(0) if plans else CrashPlan()
        replayed = RepairWorker.over(lake, flow.contract, replay_plan).apply(item)
        retries += 1
        interrupted = interrupted or replayed is None
        if replayed is not None:
            outcomes.append(replayed)
        pending = replayed is None or replayed is RepairOutcome.CONFLICTED

    return Settlement(tuple(outcomes), interrupted)


def fault_free_run(flow: RepairFlow) -> Arrangement:
    arrangement = arrange(flow)
    settle(arrangement.lake, flow, arrangement.item, CrashPlan())

    return arrangement


def positioned_points(trace: Sequence[PortCall]) -> list[CrashPoint]:
    seen: Counter[PortCall] = Counter()
    points: list[CrashPoint] = []
    for call in trace:
        seen[call] += 1
        points += [CrashPoint(call, timing, seen[call]) for timing in CrashTiming]

    return points


def known_gap_marks(flow: RepairFlow, boundary_key: str) -> list[pytest.MarkDecorator]:
    boundary = KNOWN_REPAIR_GAPS.get((flow.name, boundary_key))
    if boundary is None:
        return []

    return [
        pytest.mark.xfail(
            strict=True, raises=AssertionError, reason=f"A9 gap: {boundary}"
        )
    ]


def gapped_invariants(flow: RepairFlow, boundary_key: str) -> tuple[str, ...]:
    return (
        REPAIR_GAP_INVARIANTS if (flow.name, boundary_key) in KNOWN_REPAIR_GAPS else ()
    )


def published_types(lake: Lake) -> tuple[EventType, ...]:
    return tuple(envelope.type for envelope in lake.sink.published)


def refusal_key(refused: EventType) -> str:
    return f"refused {refused.value}"


COMPLETED_BEFORE_THE_CRASH = {
    ("remove-expired-partition", "after state.save_partition #2"),
    ("remove-uncataloged-partition", "after state.save_partition #1"),
}
FLOW_BY_NAME = {flow.name: flow for flow in REPAIR_FLOWS}
RETRY_POINTS = positioned_points(FLOW_BY_NAME["register-new-partition"].trace)
FLOW_IDS = [flow.name for flow in REPAIR_FLOWS]
CRASH_POINTS = [
    (flow, point) for flow in REPAIR_FLOWS for point in positioned_points(flow.trace)
]
REFUSALS = [
    (flow, refused)
    for flow in REPAIR_FLOWS
    for refused in dict.fromkeys(flow.first_emitted)
]
CRASH_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow, point in CRASH_POINTS
]
GAPPED_CRASHES = [
    pytest.param(
        flow,
        point,
        invariant,
        id=f"{flow.name}::{point}::{invariant}",
        marks=known_gap_marks(flow, str(point)),
    )
    for flow, point in CRASH_POINTS
    for invariant in gapped_invariants(flow, str(point))
]
REFUSAL_CASES = [
    pytest.param(flow, refused, id=f"{flow.name}::{refused.value}")
    for flow, refused in REFUSALS
]
GAPPED_REFUSALS = [
    pytest.param(
        flow,
        refused,
        invariant,
        id=f"{flow.name}::{refused.value}::{invariant}",
        marks=known_gap_marks(flow, refusal_key(refused)),
    )
    for flow, refused in REFUSALS
    for invariant in gapped_invariants(flow, refusal_key(refused))
]
PARTITION_WRITE_FLOWS = [
    flow
    for flow in REPAIR_FLOWS
    if any(call in flow.trace for call in PARTITION_WRITES)
]


class TestRepairFlowTraces:
    @pytest.mark.parametrize("flow", REPAIR_FLOWS, ids=FLOW_IDS)
    def test_a_fault_free_run_makes_the_pinned_port_calls(
        self, flow: RepairFlow
    ) -> None:
        arrangement = arrange(flow)
        plan = TracingPlan()

        settlement = settle(arrangement.lake, flow, arrangement.item, plan)

        assert [call.value for call in plan.trace] == [
            call.value for call in flow.trace
        ]
        assert settlement.outcomes == flow.outcomes
        assert not settlement.interrupted
        assert published_types(arrangement.lake) == flow.emitted


def expected_final_outcome(flow: RepairFlow, point: CrashPoint) -> RepairOutcome:
    if (flow.name, str(point)) in COMPLETED_BEFORE_THE_CRASH:
        return RepairOutcome.SKIPPED

    return flow.outcomes[-1]


class TestRepairCrashReplay:
    @pytest.mark.parametrize(("flow", "point"), CRASH_CASES)
    def test_replay_converges_with_the_fault_free_run(
        self, flow: RepairFlow, point: CrashPoint
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)
        plan = CrashPlan(point)

        settlement = settle(actual.lake, flow, actual.item, plan)

        assert plan.fired == (point,)
        assert settlement.interrupted
        assert settlement.outcomes[-1] is expected_final_outcome(flow, point)
        Convergence(reference.lake, actual.lake).verify_without(
            actual.inputs(flow.contract), *gapped_invariants(flow, str(point))
        )

    @pytest.mark.parametrize(("flow", "point", "invariant"), GAPPED_CRASHES)
    def test_the_known_gap_invariant_converges_with_the_fault_free_run(
        self, flow: RepairFlow, point: CrashPoint, invariant: str
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)

        settle(actual.lake, flow, actual.item, CrashPlan(point))

        Convergence(reference.lake, actual.lake).verify_only(
            actual.inputs(flow.contract), invariant
        )

    @pytest.mark.parametrize("point", RETRY_POINTS, ids=str)
    def test_a_crash_in_the_retry_replays_to_the_fault_free_run(
        self, point: CrashPoint
    ) -> None:
        flow = FLOW_BY_NAME["register-table-missing"]
        reference = fault_free_run(flow)
        actual = arrange(flow)
        retry = CrashPlan(point)

        settlement = settle(
            actual.lake, flow, actual.item, CrashPlan(), retry_plans=(retry,)
        )

        assert retry.fired == (point,)
        assert settlement.interrupted
        assert settlement.outcomes[0] is RepairOutcome.QUARANTINED
        assert settlement.outcomes[-1] is RepairOutcome.REGISTERED
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))


class TestRepairSinkRejection:
    @pytest.mark.parametrize(("flow", "refused"), REFUSAL_CASES)
    def test_an_event_the_sink_refused_is_delivered_after_it_recovers(
        self, flow: RepairFlow, refused: EventType
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)
        sink = RefusingSink(actual.lake.sink, frozenset({refused}))

        settlement = settle(actual.lake, flow, actual.item, CrashPlan(), sink)

        assert settlement.interrupted
        assert sink.refusals
        Convergence(reference.lake, actual.lake).verify_without(
            actual.inputs(flow.contract),
            *gapped_invariants(flow, refusal_key(refused)),
        )

    @pytest.mark.parametrize(("flow", "refused", "invariant"), GAPPED_REFUSALS)
    def test_the_known_gap_invariant_converges_after_a_refusal(
        self, flow: RepairFlow, refused: EventType, invariant: str
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)
        sink = RefusingSink(actual.lake.sink, frozenset({refused}))

        settle(actual.lake, flow, actual.item, CrashPlan(), sink)

        Convergence(reference.lake, actual.lake).verify_only(
            actual.inputs(flow.contract), invariant
        )


class TestRepairKnownGaps:
    def test_every_known_gap_names_a_real_crash_or_refusal_case(self) -> None:
        cases = {(flow.name, str(point)) for flow, point in CRASH_POINTS} | {
            (flow.name, refusal_key(refused)) for flow, refused in REFUSALS
        }

        assert set(KNOWN_REPAIR_GAPS) <= cases
        assert cases >= COMPLETED_BEFORE_THE_CRASH

    def test_the_gapped_points_are_those_before_the_first_delivery(
        self,
    ) -> None:
        flow = FLOW_BY_NAME["register-table-missing"]
        points = positioned_points(flow.trace)
        delivery = points.index(CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE))

        before_delivery = {str(point) for point in points[: delivery + 1]}

        assert before_delivery == set(TABLE_MISSING_POINTS_BEFORE_DELIVERY)


class TestRepairPartitionWriteFailure:
    @pytest.mark.parametrize(
        "flow", PARTITION_WRITE_FLOWS, ids=[flow.name for flow in PARTITION_WRITE_FLOWS]
    )
    def test_a_failed_partition_write_is_repaired_by_the_next_run(
        self, flow: RepairFlow
    ) -> None:
        reference = fault_free_run(flow)
        actual = arrange(flow)
        actual.lake.catalog.fail_next_partition_write(VALUES)

        settlement = settle(actual.lake, flow, actual.item, CrashPlan())

        assert settlement.interrupted
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))


class TestRepairCatalogConflict:
    def test_a_single_conflict_is_retried_within_the_apply(self) -> None:
        flow = FLOW_BY_NAME["register-evolve"]
        reference = fault_free_run(flow)
        actual = arrange(flow)
        plan = CrashPlan()
        actual.lake.catalog.fail_next_update_with_conflict()

        settlement = settle(actual.lake, flow, actual.item, plan)

        assert plan.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == 2
        assert settlement.outcomes == flow.outcomes
        assert not settlement.interrupted
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))

    def test_exhausted_conflicts_publish_nothing_and_the_next_run_converges(
        self,
    ) -> None:
        flow = FLOW_BY_NAME["register-evolve"]
        reference = fault_free_run(flow)
        actual = arrange(flow)
        plan = HookedPlan()
        for attempt in CONFLICT_ATTEMPTS:
            plan.at(
                CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE, attempt),
                actual.lake.catalog.fail_next_update_with_conflict,
            )

        settlement = settle(actual.lake, flow, actual.item, plan)

        assert plan.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == len(CONFLICT_ATTEMPTS)
        assert settlement.outcomes == (
            RepairOutcome.CONFLICTED,
            RepairOutcome.REGISTERED,
        )
        assert not settlement.interrupted
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))


REMOVE_EXPIRED = FLOW_BY_NAME["remove-expired-partition"]
SKIPPED_FLOWS = [
    pytest.param(
        replace(FLOW_BY_NAME["register-new-partition"], stored=()),
        id="register-without-objects",
    ),
    pytest.param(
        replace(FLOW_BY_NAME["mark-empty"], stored=(INVENTORY_FIRST,)),
        id="mark-empty-with-objects",
    ),
    pytest.param(
        replace(REMOVE_EXPIRED, empty_for=GRACE / 2), id="remove-before-the-grace"
    ),
    pytest.param(
        replace(REMOVE_EXPIRED, empty_for=None), id="remove-an-unmarked-partition"
    ),
    pytest.param(
        replace(REMOVE_EXPIRED, stored=(INVENTORY_FIRST,)),
        id="remove-a-partition-with-objects",
    ),
]


class TestRepairSkips:
    @pytest.mark.parametrize("flow", SKIPPED_FLOWS)
    def test_a_repair_that_no_longer_applies_changes_and_publishes_nothing(
        self, flow: RepairFlow
    ) -> None:
        reference = arrange(flow)
        actual = arrange(flow)
        plan = TracingPlan()

        settlement = settle(actual.lake, flow, actual.item, plan)

        assert settlement.outcomes == (RepairOutcome.SKIPPED,)
        assert not any(call.is_write for call in plan.trace)
        assert not actual.lake.sink.published
        Convergence(reference.lake, actual.lake).verify(actual.inputs(flow.contract))
