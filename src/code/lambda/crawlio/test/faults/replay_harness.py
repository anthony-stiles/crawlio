import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from itertools import count

from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.ingest import DEFAULT_LEASE, IngestService
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.application.schema_committer import SchemaCommitter
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.schema import Schema
from crawlio.domain.state import Claim, Receipt, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.event_sink import EventSink
from crawlio.ports.receipt_store import ReceiptStore

from ..application.application_fixtures import DEPLOYMENT, Lake, partition_key
from .convergence import (
    Convergence,
    ConvergenceInputs,
    assert_one_announcement_per_object,
    envelope_content,
    envelope_label,
    final_receipts,
    require_equal,
)
from .fault_matrix import (
    FLOWS,
    OBSERVABLE_SCHEMAS,
    FlowEvent,
    IngestFlow,
    StoredObject,
)

PAST_LEASE = DEFAULT_LEASE + timedelta(seconds=1)
MAX_ATTEMPTS = 6
CREATED = ObjectEventKind.CREATED
FLOW_BY_NAME = {flow.name: flow for flow in FLOWS}


class ClaimTrail(FaultInjectingReceiptStore):
    def __init__(self, inner: ReceiptStore, plan: CrashPlan) -> None:
        super().__init__(inner, plan)
        self.acquired: list[Claim] = []

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        claim = super().claim(version, lease)
        if claim.is_acquired:
            self.acquired.append(claim)

        return claim


class HookedPlan(CrashPlan):
    def __init__(self) -> None:
        super().__init__()
        self._hooks: dict[CrashPoint, Callable[[], None]] = {}
        self.trace: list[PortCall] = []

    def at(self, point: CrashPoint, hook: Callable[[], None]) -> HookedPlan:
        self._hooks[point] = hook

        return self

    def run[T](self, call: PortCall, operation: Callable[[], T]) -> T:
        self.trace.append(call)
        occurrence = self.calls_to(call) + 1
        self._fire(CrashPoint(call, CrashTiming.BEFORE, occurrence))
        result = super().run(call, operation)
        self._fire(CrashPoint(call, CrashTiming.AFTER, occurrence))

        return result

    def _fire(self, point: CrashPoint) -> None:
        hook = self._hooks.get(point)
        if hook is not None:
            hook()


@dataclass(frozen=True, slots=True)
class IngestWorker:
    service: IngestService
    claims: ClaimTrail

    @classmethod
    def over(
        cls,
        lake: Lake,
        contract: TableContract,
        plan: CrashPlan | None = None,
        sink: EventSink | None = None,
    ) -> IngestWorker:
        plan = CrashPlan() if plan is None else plan
        claims = ClaimTrail(lake.receipts, plan)
        registry = lake.registry(contract)
        objects = FaultInjectingObjectStore(lake.objects, plan)
        catalog = OwnedCatalog(FaultInjectingCatalog(lake.catalog, plan), DEPLOYMENT)
        state = FaultInjectingStateStore(lake.state, plan)
        tables = TableCache(catalog)
        route = SinkRoute(
            FaultInjectingEventSink(lake.sink if sink is None else sink, plan)
        )
        service = IngestService(
            registry=registry,
            receipts=claims,
            objects=objects,
            inspectors=InspectorFactory(PyArrowFooterDecoder()),
            tables=tables,
            committer=SchemaCommitter(
                catalog,
                tables,
                state,
                FaultInjectingArchive(lake.archive, plan),
                lake.clock,
            ),
            registrar=PartitionRegistrar(catalog, state, lake.clock),
            removal=PartitionRemoval(
                registry,
                catalog,
                PartitionContents(objects, registry),
                state,
                lake.clock,
            ),
            router=SinkRouter([route]),
            envelopes=lake.envelopes,
            clock=lake.clock,
            max_workers=1,
        )

        return cls(service, claims)

    def handle(self, events: Sequence[ObjectEvent]) -> tuple[IngestOutcome, ...]:
        outcomes = self.service.handle_batch(events)

        return tuple(outcomes[event] for event in events)


@dataclass(frozen=True, slots=True)
class Settlement:
    first: tuple[IngestOutcome, ...]
    outcomes: tuple[IngestOutcome, ...]
    attempts: int


def is_terminal(outcomes: Sequence[IngestOutcome]) -> bool:
    return all(outcome.disposition is Disposition.TERMINAL for outcome in outcomes)


def settle(
    lake: Lake,
    contract: TableContract,
    events: Sequence[ObjectEvent],
    first: IngestWorker | None = None,
    between_attempts: Callable[[], object] | None = None,
) -> Settlement:
    worker = IngestWorker.over(lake, contract) if first is None else first
    first_outcomes = worker.handle(events)
    outcomes = first_outcomes
    attempts = 1
    while not is_terminal(outcomes):
        assert attempts < MAX_ATTEMPTS, (
            f"replay never became terminal after {attempts} attempts: {outcomes}"
        )
        lake.clock.advance(PAST_LEASE)
        if between_attempts is not None:
            between_attempts()
        outcomes = IngestWorker.over(lake, contract).handle(events)
        attempts += 1

    return Settlement(first_outcomes, outcomes, attempts)


def versions_of(events: Iterable[ObjectEvent]) -> tuple[ObjectVersion, ...]:
    return tuple(event.version for event in events if event.version is not None)


@dataclass(frozen=True, slots=True)
class Arrangement:
    lake: Lake
    contract: TableContract
    events: tuple[ObjectEvent, ...]
    versions: tuple[ObjectVersion, ...]
    baseline: int = 0

    def emitted(self) -> tuple[Envelope, ...]:
        return self.lake.sink.published[self.baseline :]

    def inputs(self) -> ConvergenceInputs:
        return ConvergenceInputs((self.contract,), self.versions, OBSERVABLE_SCHEMAS)

    def deliver(self, batches: Sequence[Sequence[int]]) -> list[Settlement]:
        return [
            settle(self.lake, self.contract, [self.events[index] for index in batch])
            for batch in batches
        ]

    def splits_a_partition(self, batches: Sequence[Sequence[int]]) -> bool:
        first_batch: dict[ObjectVersion, int] = {}
        for number, batch in enumerate(batches):
            for index in batch:
                version = self.events[index].version
                if version is not None:
                    first_batch.setdefault(version, number)
        batches_of_directory: defaultdict[str, set[int]] = defaultdict(set)
        for version, number in first_batch.items():
            batches_of_directory[version.key.key.rpartition("/")[0]].add(number)

        return any(len(numbers) > 1 for numbers in batches_of_directory.values())

    def assert_every_version_final(self) -> None:
        final = final_receipts(self.lake, (self.contract,))
        missing = [version.key.uri for version in self.versions if version not in final]
        assert not missing, f"no final receipt for {missing}"

    def final_status_of(self, index: int) -> ReceiptStatus | None:
        version = self.events[index].version
        assert version is not None, f"event {index} carries no object version"
        receipt = final_receipts(self.lake, (self.contract,)).get(version)

        return None if receipt is None else receipt.status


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


def settled_lake(
    contract: TableContract,
    table: Schema | None,
    settled: Sequence[StoredObject] = (),
    earlier: Sequence[FlowEvent] = (),
) -> tuple[Lake, tuple[ObjectEvent, ...]]:
    lake = Lake.create()
    if table is not None:
        lake.create_table(contract, table)
    settled_events = tuple(
        event_of(lake, contract, FlowEvent(CREATED, stored)) for stored in settled
    )
    settle(lake, contract, settled_events)
    settle(lake, contract, [event_of(lake, contract, event) for event in earlier])

    return lake, settled_events


def arrange(flow: IngestFlow) -> Arrangement:
    lake, settled = settled_lake(flow.contract, flow.table, flow.settled, flow.earlier)
    events = tuple(event_of(lake, flow.contract, event) for event in flow.events)

    return Arrangement(
        lake,
        flow.contract,
        events,
        versions_of((*settled, *events)),
        len(lake.sink.published),
    )


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    build: Callable[[], Arrangement]
    outcomes: tuple[IngestOutcome, ...]
    regroups_announcements: bool = False

    def reference(self) -> Arrangement:
        arrangement = self.build()
        settlement = settle(arrangement.lake, arrangement.contract, arrangement.events)
        assert settlement.attempts == 1
        assert settlement.outcomes == self.outcomes
        arrangement.assert_every_version_final()

        return arrangement


def scenario_of(flow: IngestFlow, regroups_announcements: bool = False) -> Scenario:
    return Scenario(
        flow.name, lambda: arrange(flow), flow.outcomes, regroups_announcements
    )


def sequenced(arrangement: Arrangement) -> Arrangement:
    sequencers = (f"{number:016X}" for number in count(1))
    events = tuple(
        event
        if event.version is None
        else replace(event, version=replace(event.version, sequencer=next(sequencers)))
        for event in arrangement.events
    )

    return replace(arrangement, events=events)


def sequenced_scenario(scenario: Scenario) -> Scenario:
    return replace(scenario, build=lambda: sequenced(scenario.build()))


def announcements_by_id(lake: Lake) -> dict[str, Envelope]:
    first_publication: dict[str, Envelope] = {}
    for envelope in lake.sink.published:
        if envelope.type is not EventType.PARTITION_AVAILABLE:
            continue
        seen = first_publication.setdefault(envelope.id, envelope)
        require_equal(
            "announcements",
            f"every publication of {envelope_label(envelope)}",
            envelope_content(seen),
            envelope_content(envelope),
        )

    return first_publication


def listed_objects(envelope: Envelope) -> list[str]:
    listed = envelope.detail["objects"]
    assert isinstance(listed, list)

    return [json.dumps(item, sort_keys=True) for item in listed]


def announced_partitions(lake: Lake) -> dict[str, tuple[list[str], list[str]]]:
    objects: defaultdict[str, list[str]] = defaultdict(list)
    envelope_shapes: defaultdict[str, set[str]] = defaultdict(set)
    for envelope in announcements_by_id(lake).values():
        partition = json.dumps(envelope.detail["partition"], sort_keys=True)
        objects[partition] += listed_objects(envelope)
        detail = {name: v for name, v in envelope.detail.items() if name != "objects"}
        shape = {**envelope_content(envelope), "id": None, "detail": detail}
        envelope_shapes[partition].add(json.dumps(shape, sort_keys=True))

    return {
        partition: (sorted(items), sorted(envelope_shapes[partition]))
        for partition, items in objects.items()
    }


def announcement_ids_by_objects(lake: Lake) -> dict[str, str]:
    return {
        json.dumps(sorted(listed_objects(envelope))): identity
        for identity, envelope in announcements_by_id(lake).items()
    }


def require_same_id_for_same_objects(reference: Lake, actual: Lake) -> None:
    expected = announcement_ids_by_objects(reference)
    observed = announcement_ids_by_objects(actual)
    shared = expected.keys() & observed.keys()
    require_equal(
        "regrouped announcements",
        "the ids of announcements listing the same objects",
        {objects: expected[objects] for objects in shared},
        {objects: observed[objects] for objects in shared},
    )


def without_announcements(lake: Lake) -> Lake:
    kept = RecordingSink()
    kept.publish(
        [
            envelope
            for envelope in lake.sink.published
            if envelope.type is not EventType.PARTITION_AVAILABLE
        ]
    )

    return replace(lake, sink=kept)


def verify_converged(
    reference: Arrangement, actual: Arrangement, regrouped: bool = False
) -> None:
    if not regrouped:
        Convergence(reference.lake, actual.lake).verify(actual.inputs())
        return
    Convergence(
        without_announcements(reference.lake), without_announcements(actual.lake)
    ).verify(actual.inputs())
    require_equal(
        "regrouped announcements",
        "the objects and envelope fields announced per partition",
        announced_partitions(reference.lake),
        announced_partitions(actual.lake),
    )
    require_same_id_for_same_objects(reference.lake, actual.lake)
    assert_one_announcement_per_object(actual.lake)


def merged_sink_view(lake: Lake, *rejecting: FailingSink) -> Lake:
    merged = RecordingSink()
    merged.publish(lake.sink.published)
    for sink in rejecting:
        merged.publish(sink.published)

    return replace(lake, sink=merged)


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


def holds_unfinished_claim(
    trace: Sequence[PortCall], position: int, point: CrashPoint
) -> bool:
    performed = position + (1 if point.timing is CrashTiming.AFTER else 0)
    completions = [
        index for index, call in enumerate(trace) if call is PortCall.RECEIPTS_COMPLETE
    ]

    return holds_claim(trace, position, point) and performed <= max(
        completions, default=-1
    )


@dataclass(slots=True)
class SecondWorker:
    lake: Lake
    contract: TableContract
    events: Sequence[ObjectEvent]
    outcomes: tuple[IngestOutcome, ...] | None = None

    def __call__(self) -> None:
        self.lake.clock.advance(PAST_LEASE)
        self.outcomes = IngestWorker.over(self.lake, self.contract).handle(self.events)


@dataclass(frozen=True, slots=True)
class Takeover:
    actual: Arrangement
    second: tuple[IngestOutcome, ...]
    stale_claims: tuple[Claim, ...]


def take_over_mid_flight(flow: IngestFlow, point: CrashPoint) -> Takeover:
    actual = arrange(flow)
    second = SecondWorker(actual.lake, actual.contract, actual.events)
    paused = IngestWorker.over(
        actual.lake, actual.contract, HookedPlan().at(point, second)
    )
    paused.handle(actual.events)
    assert second.outcomes is not None
    settle(actual.lake, actual.contract, actual.events)

    return Takeover(actual, second.outcomes, tuple(paused.claims.acquired))


@dataclass(slots=True)
class LiveSuccessor:
    lake: Lake
    contract: TableContract
    events: Sequence[ObjectEvent]
    held: list[Claim] = field(default_factory=list)
    finalized_on_takeover: dict[ObjectVersion, Receipt] = field(default_factory=dict)

    def __call__(self) -> None:
        self.lake.clock.advance(PAST_LEASE)
        for version in versions_of(self.events):
            claim = self.lake.receipts.claim(version, DEFAULT_LEASE)
            if claim.is_acquired:
                self.held.append(claim)
        self.finalized_on_takeover = final_receipts(self.lake, (self.contract,))


@dataclass(frozen=True, slots=True)
class LiveTakeover:
    actual: Arrangement
    held: tuple[Claim, ...]
    resumed: tuple[IngestOutcome, ...]
    finalized_on_takeover: Mapping[ObjectVersion, Receipt]
    finalized_on_return: Mapping[ObjectVersion, Receipt]

    def require_nothing_finalized(self) -> None:
        finalized = sorted(
            version.key.uri
            for version in self.finalized_on_return.keys()
            - self.finalized_on_takeover.keys()
        )
        assert not finalized, (
            f"fencing failed: the resumed worker finalized {finalized} "
            f"while the successor held the lease"
        )


def resume_against_live_successor(flow: IngestFlow, point: CrashPoint) -> LiveTakeover:
    actual = arrange(flow)
    successor = LiveSuccessor(actual.lake, actual.contract, actual.events)
    paused = IngestWorker.over(
        actual.lake, actual.contract, HookedPlan().at(point, successor)
    )
    resumed = paused.handle(actual.events)

    return LiveTakeover(
        actual,
        tuple(successor.held),
        resumed,
        successor.finalized_on_takeover,
        final_receipts(actual.lake, (actual.contract,)),
    )
