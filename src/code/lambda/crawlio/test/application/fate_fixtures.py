from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import groupby

from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    FailurePoint,
    Point,
    PortCall,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.memory.object_store import sha256_checksum_of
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
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ClaimStatus, Receipt, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.errors import OperatorActionRequired, TransientError

from .application_fixtures import DEPLOYMENT, Lake
from .ingest_fixtures import (
    CountingCatalog,
    RecordingReceipts,
    probe_claim,
)
from .integrity_fixtures import (
    CHECKSUM,
    DATA,
    ETAG,
    OTHER_DATA,
    SHA256,
    ObservedObjects,
    Step,
    integrity_contract,
    notified,
    put_object,
)

TARGET_FILE = "part-0.parquet"
MATE_FILE = "part-0.parquet"
SHARED_PARTITION_MATE_FILE = "part-1.parquet"
TARGET_TABLE = "inventory"
MATE_TABLE = "rates"

LEASE_EXPIRY = DEFAULT_LEASE + timedelta(seconds=1)
RECEIPT_HISTORY_LOOKUP = PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT

type FailurePlanner = Callable[[ObjectVersion], Sequence[Point]]


def by_id(envelope: Envelope) -> str:
    return envelope.id


@dataclass(frozen=True, slots=True)
class Failure:
    label: str
    raised_by: Callable[[str], Exception]
    outcome: IngestOutcome
    disposition: Disposition


TRANSIENT = Failure(
    "transient",
    lambda operation: TransientError(operation, "SlowDown"),
    IngestOutcome.RETRY,
    Disposition.RETRY,
)
OPERATOR = Failure(
    "operator",
    lambda operation: OperatorActionRequired(operation, "AccessDenied"),
    IngestOutcome.POISONED,
    Disposition.POISON,
)
UNCLASSIFIED = Failure(
    "unclassified",
    lambda operation: RuntimeError(operation),
    IngestOutcome.RETRY,
    Disposition.RETRY,
)
FAILURES = (TRANSIENT, OPERATOR)


def no_failures(_target: ObjectVersion) -> Sequence[Point]:
    return ()


def failing(
    call: PortCall,
    error_of: Callable[[ObjectVersion], Exception],
    timing: CrashTiming = CrashTiming.BEFORE,
    occurrence: int = 1,
) -> FailurePlanner:
    def plan(target: ObjectVersion) -> Sequence[Point]:
        return (FailurePoint(call, timing, error_of(target), occurrence),)

    return plan


def crashing(
    call: PortCall, timing: CrashTiming = CrashTiming.BEFORE, occurrence: int = 1
) -> FailurePlanner:
    def plan(_target: ObjectVersion) -> Sequence[Point]:
        return (CrashPoint(call, timing, occurrence),)

    return plan


def failing_at_each(
    call: PortCall,
    error_of: Callable[[ObjectVersion], Exception],
    *occurrences: int,
) -> FailurePlanner:
    def plan(target: ObjectVersion) -> Sequence[Point]:
        return tuple(
            FailurePoint(call, CrashTiming.BEFORE, error_of(target), occurrence)
            for occurrence in occurrences
        )

    return plan


def both(first: FailurePlanner, second: FailurePlanner) -> FailurePlanner:
    def plan(target: ObjectVersion) -> Sequence[Point]:
        return (*first(target), *second(target))

    return plan


class Sequencing:
    def __init__(self) -> None:
        self._assigned: dict[tuple[str, str, str | None], str] = {}

    def of(self, version: ObjectVersion) -> str:
        if version.sequencer is not None:
            return version.sequencer
        identity = (version.key.uri, version.etag, version.version_id)
        if identity not in self._assigned:
            self._assigned[identity] = f"{len(self._assigned) + 1:016X}"

        return self._assigned[identity]

    def assign(self, version: ObjectVersion, sequencer: str) -> None:
        self._assigned[(version.key.uri, version.etag, version.version_id)] = sequencer


@dataclass(frozen=True, slots=True)
class Footprint:
    reads: int
    creations: int
    completions: int
    published: tuple[Envelope, ...]


@dataclass(frozen=True, slots=True)
class TargetTrace:
    claims: int
    stagings: int
    creations: int
    receipts: tuple[Receipt, ...]
    published: tuple[Envelope, ...]


@dataclass(frozen=True, slots=True)
class Fate:
    outcome: IngestOutcome
    status: ReceiptStatus


SUPERSEDED_FATE = Fate(IngestOutcome.SUPERSEDED, ReceiptStatus.SUPERSEDED)
REMOVED_FATE = Fate(IngestOutcome.OBJECT_REMOVED, ReceiptStatus.REMOVED)


@dataclass(frozen=True, slots=True)
class Scene:
    lake: Lake
    catalog: CountingCatalog
    objects: ObservedObjects
    receipts: RecordingReceipts
    plan: CrashPlan
    service: IngestService
    target_contract: TableContract
    mate_contract: TableContract
    target: ObjectVersion
    mate: ObjectVersion
    sequencing: Sequencing

    @classmethod
    def create(
        cls,
        mode: IntegrityMode = ETAG,
        failures: FailurePlanner = no_failures,
        *,
        shared_partition: bool = False,
        mate_data: bytes = OTHER_DATA,
        routes: Sequence[SinkRoute] = (),
        versioned: bool = False,
    ) -> Scene:
        target_contract = integrity_contract(TARGET_TABLE, mode)
        mate_contract = (
            target_contract
            if shared_partition
            else integrity_contract(MATE_TABLE, mode)
        )
        tables = (
            (target_contract,) if shared_partition else (target_contract, mate_contract)
        )
        lake = Lake.create()
        catalog = CountingCatalog()
        objects = ObservedObjects(versioned)
        lake.objects = objects
        lake.catalog = catalog
        for table in tables:
            lake.create_table(table)
        sha256 = mode is SHA256
        target = put_object(
            lake, target_contract, TARGET_FILE, DATA, CHECKSUM if sha256 else None
        )
        mate = put_object(
            lake,
            mate_contract,
            SHARED_PARTITION_MATE_FILE if shared_partition else MATE_FILE,
            mate_data,
            sha256_checksum_of(mate_data) if sha256 else None,
        )
        plan = CrashPlan(*failures(target))
        receipts = RecordingReceipts(lake.receipts)

        return cls(
            lake=lake,
            catalog=catalog,
            objects=objects,
            receipts=receipts,
            plan=plan,
            service=cls._serve(lake, plan, receipts, routes, *tables),
            target_contract=target_contract,
            mate_contract=mate_contract,
            target=target,
            mate=mate,
            sequencing=Sequencing(),
        )

    @staticmethod
    def _serve(
        lake: Lake,
        plan: CrashPlan,
        receipts: RecordingReceipts,
        routes: Sequence[SinkRoute],
        *contracts: TableContract,
    ) -> IngestService:
        registry = lake.registry(*contracts)
        objects = FaultInjectingObjectStore(lake.objects, plan)
        owned = OwnedCatalog(FaultInjectingCatalog(lake.catalog, plan), DEPLOYMENT)
        tables = TableCache(owned)

        return IngestService(
            registry=registry,
            receipts=FaultInjectingReceiptStore(receipts, plan),
            objects=objects,
            inspectors=InspectorFactory(PyArrowFooterDecoder()),
            tables=tables,
            committer=SchemaCommitter(
                owned, tables, lake.state, lake.archive, lake.clock
            ),
            registrar=PartitionRegistrar(owned, lake.state, lake.clock),
            removal=PartitionRemoval(
                registry,
                owned,
                PartitionContents(objects, registry),
                lake.state,
                lake.clock,
            ),
            router=SinkRouter(
                [SinkRoute(FaultInjectingEventSink(lake.sink, plan)), *routes]
            ),
            envelopes=lake.envelopes,
            clock=lake.clock,
            max_workers=1,
            lease=DEFAULT_LEASE,
        )

    @property
    def batch(self) -> tuple[ObjectVersion, ObjectVersion]:
        return (self.target, self.mate)

    def notify(
        self, *versions: ObjectVersion, correlation_id: str = "message-1"
    ) -> list[IngestOutcome]:
        return self.notify_verbatim(
            *(self.announced(version) for version in versions),
            correlation_id=correlation_id,
        )

    def notify_verbatim(
        self, *versions: ObjectVersion, correlation_id: str = "message-1"
    ) -> list[IngestOutcome]:
        events = [self.lake.created(version, correlation_id) for version in versions]
        outcomes = self.service.handle_batch(events)

        return [outcomes[event] for event in events]

    def sequenced(self, version: ObjectVersion) -> ObjectVersion:
        return replace(version, sequencer=self.sequencing.of(version))

    def announced(self, version: ObjectVersion) -> ObjectVersion:
        return notified(self.sequenced(version))

    def expire_leases(self) -> None:
        self.lake.clock.advance(LEASE_EXPIRY)

    def heads(self) -> int:
        return self.plan.calls_to(PortCall.OBJECTS_HEAD)

    def lookups(self) -> int:
        return self.plan.calls_to(RECEIPT_HISTORY_LOOKUP)

    def claim_status(self, version: ObjectVersion) -> ClaimStatus:
        return probe_claim(self.lake, version).status

    def final_receipts(self, version: ObjectVersion) -> list[Receipt]:
        return [
            receipt for receipt in self.receipts.completed if receipt.version == version
        ]

    def timeless_receipts(self, version: ObjectVersion) -> list[Receipt]:
        return [
            replace(receipt, completed_at=None)
            for receipt in self.final_receipts(version)
        ]

    def footprint(self) -> Footprint:
        return Footprint(
            reads=self.plan.calls_to(PortCall.OBJECTS_OPEN),
            creations=len(self.catalog.creations),
            completions=len(self.receipts.completed),
            published=self.lake.sink.published,
        )

    def target_creations(self) -> list[tuple[str, set[tuple[str, ...]]]]:
        return [
            creation
            for creation in self.catalog.created_values()
            if creation[0] == TARGET_TABLE
        ]

    def published_for_target(self) -> list[Envelope]:
        return [
            envelope
            for envelope in self.lake.sink.published
            if envelope.table == TARGET_TABLE
        ]

    def staged_for_target(self) -> list[tuple[Envelope, ...]]:
        return self.receipts.staged.get(self.target, [])

    def target_trace(self) -> TargetTrace:
        return TargetTrace(
            claims=self.receipts.claimed.count(self.target),
            stagings=len(self.staged_for_target()),
            creations=len(self.target_creations()),
            receipts=tuple(self.final_receipts(self.target)),
            published=tuple(self.published_for_target()),
        )

    def object_steps_since(self, call_count: int) -> list[Step]:
        return [step for step, _ in groupby(self.objects.steps_since(call_count))]


def uninterrupted_receipts(
    mode: IntegrityMode, versioned: bool = False
) -> list[Receipt]:
    scene = Scene.create(mode, versioned=versioned)
    scene.notify(scene.target)

    return scene.timeless_receipts(scene.target)
