from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta

from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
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
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef, WriteEvidence
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import Claim, ObjectReceipts, Receipt, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.receipt_store import ReceiptStore

from ..application.application_fixtures import DEPLOYMENT, Lake

PAST_LEASE = DEFAULT_LEASE + timedelta(seconds=1)
MAX_ATTEMPTS = 6


class TracingPlan(CrashPlan):
    def __init__(self, *points: CrashPoint) -> None:
        super().__init__(*points)
        self.trace: list[PortCall] = []

    def run[T](self, call: PortCall, operation: Callable[[], T]) -> T:
        self.trace.append(call)

        return super().run(call, operation)


def forwarded(intended_receipt: Receipt | None) -> tuple[Receipt, ...]:
    return () if intended_receipt is None else (intended_receipt,)


class ClaimTrail:
    def __init__(self, inner: ReceiptStore) -> None:
        self._inner = inner
        self.acquired: list[Claim] = []

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        claim = self._inner.claim(version, lease)
        if claim.is_acquired:
            self.acquired.append(claim)

        return claim

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self._inner.stage(claim, pending, *forwarded(intended_receipt))

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        self._inner.complete(claim, receipt)

    def release(self, claim: Claim) -> None:
        self._inner.release(claim)

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        return self._inner.receipts_for_table(table, status, limit)

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        return self._inner.receipts_for_object(key)

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        return self._inner.reopened_for_table(table)

    def reopen(self, version: ObjectVersion) -> bool:
        return self._inner.reopen(version)

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        return self._inner.reopen_rewritten(version, evidence)


@dataclass(frozen=True, slots=True)
class Worker:
    service: IngestService
    claims: ClaimTrail

    @classmethod
    def over(cls, lake: Lake, contract: TableContract, plan: CrashPlan) -> Worker:
        claims = ClaimTrail(lake.receipts)
        registry = lake.registry(contract)
        objects = FaultInjectingObjectStore(lake.objects, plan)
        catalog = OwnedCatalog(FaultInjectingCatalog(lake.catalog, plan), DEPLOYMENT)
        state = FaultInjectingStateStore(lake.state, plan)
        tables = TableCache(catalog)
        service = IngestService(
            registry=registry,
            receipts=FaultInjectingReceiptStore(claims, plan),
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
            router=SinkRouter([SinkRoute(FaultInjectingEventSink(lake.sink, plan))]),
            envelopes=lake.envelopes,
            clock=lake.clock,
            max_workers=1,
        )

        return cls(service, claims)

    def run(self, events: Sequence[ObjectEvent]) -> tuple[IngestOutcome, ...] | None:
        try:
            outcomes = self.service.handle_batch(events)
        except SimulatedCrash:
            return None

        return tuple(outcomes[event] for event in events)


@dataclass(frozen=True, slots=True)
class Settlement:
    outcomes: tuple[IngestOutcome, ...]
    attempts: int
    stale_claims: tuple[Claim, ...]


def is_terminal(outcomes: Sequence[IngestOutcome]) -> bool:
    return all(outcome.disposition is Disposition.TERMINAL for outcome in outcomes)


def settle(
    lake: Lake,
    contract: TableContract,
    events: Sequence[ObjectEvent],
    plan: CrashPlan,
) -> Settlement:
    crashed = Worker.over(lake, contract, plan)
    outcomes = crashed.run(events)
    attempts = 1
    while outcomes is None or not is_terminal(outcomes):
        assert attempts < MAX_ATTEMPTS, (
            f"replay never became terminal after {attempts} attempts: {outcomes}"
        )
        lake.clock.advance(PAST_LEASE)
        outcomes = Worker.over(lake, contract, CrashPlan()).run(events)
        attempts += 1

    return Settlement(outcomes, attempts, tuple(crashed.claims.acquired))
