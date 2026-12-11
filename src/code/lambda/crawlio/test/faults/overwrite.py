import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum, auto
from threading import Event

import pytest
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import CrashPlan, FailurePoint, PortCall
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.memory.object_store import (
    InMemoryObjectStore,
    etag_of,
    sha256_checksum_of,
)
from crawlio.application.ingest import IngestService
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.application.partition_repair import PartitionRepair, RepairOutcome
from crawlio.application.reconcile import ReconcilePlanner, ReconcileScope
from crawlio.application.schema_committer import SchemaCommitter
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.file_format import PARQUET_TRAILER_BYTES, InspectionLimits
from crawlio.domain.identity import ObjectChecksum, ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.reconcile_plan import ReconcileItem
from crawlio.domain.state import ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.byte_source import (
    ByteSource,
    ObjectGenerationChanged,
    ObjectRemoved,
)

from ..application.application_fixtures import (
    CORRELATION_ID,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    Lake,
    partition_key,
)
from ..application.ingest_fixtures import (
    CONTRACT,
    QUANTITY_FILE,
    VALUES,
    ingest_service,
    inventory_rows,
    probe_claim,
)
from ..application.integrity_fixtures import notified
from .convergence import (
    Convergence,
    ConvergenceInputs,
    envelopes_by_key,
    final_receipts,
)
from .fault_matrix import OBSERVABLE_SCHEMAS

FILE_NAME = "part-0.parquet"
OLD_ROWS = 3
OLD_GENERATION = inventory_rows(OLD_ROWS)
NEW_GENERATION = QUANTITY_FILE
OVERWRITE_CONTRACT = replace(
    CONTRACT,
    inspection=InspectionLimits(parquet_tail_bytes=PARQUET_TRAILER_BYTES),
)
SEQUENCERS = {
    OLD_GENERATION: "0000000000000001",
    NEW_GENERATION: "0000000000000002",
}
GATE_SECONDS = 10.0
CATALOG_WRITES = tuple(
    call for call in PortCall if call.is_write and call.startswith("catalog.")
)


class Change(Enum):
    OVERWRITTEN = auto()
    DELETED = auto()


def checksum_of(data: bytes, mode: IntegrityMode) -> ObjectChecksum | None:
    return sha256_checksum_of(data) if mode is IntegrityMode.SHA256 else None


def sequenced(
    version: ObjectVersion, data: bytes, mode: IntegrityMode
) -> ObjectVersion:
    if mode is not IntegrityMode.SHA256:
        return version

    return replace(version, sequencer=SEQUENCERS[data])


def version_of(key: ObjectKey, data: bytes, mode: IntegrityMode) -> ObjectVersion:
    return sequenced(
        ObjectVersion(
            key, len(data), etag_of(data), None, None, checksum_of(data, mode)
        ),
        data,
        mode,
    )


class OverwritableObjectStore(InMemoryObjectStore):
    def __init__(self, mode: IntegrityMode = IntegrityMode.ETAG) -> None:
        super().__init__()
        self._mode = mode
        self._replacements: dict[ObjectVersion, bytes] = {}
        self._held: set[ObjectVersion] = set()
        self._overwritten = Event()
        self.opened: list[ObjectVersion] = []
        self.range_reads: Counter[ObjectVersion] = Counter()
        self.replaced_by: dict[ObjectVersion, ObjectVersion] = {}

    def overwrite_after_first_range_read(
        self, version: ObjectVersion, replacement: bytes
    ) -> None:
        self._replacements[version] = replacement

    def hold_until_overwritten(self, version: ObjectVersion) -> None:
        self._held.add(version)

    def overwrite(self, version: ObjectVersion, replacement: bytes) -> ObjectVersion:
        written = sequenced(
            self.put(version.key, replacement, checksum_of(replacement, self._mode)),
            replacement,
            self._mode,
        )
        self.replaced_by[version] = written
        self._overwritten.set()

        return written

    def open(self, version: ObjectVersion) -> ByteSource:
        self.opened.append(version)
        if version in self._held:
            self._overwritten.wait(GATE_SECONDS)

        return OverwritingSource(super().open(version), self, version)

    def after_range_read(self, version: ObjectVersion) -> None:
        self.range_reads[version] += 1
        replacement = self._replacements.pop(version, None)
        if replacement is not None:
            self.overwrite(version, replacement)


class OverwritingSource:
    def __init__(
        self,
        inner: ByteSource,
        store: OverwritableObjectStore,
        version: ObjectVersion,
    ) -> None:
        self._inner = inner
        self._store = store
        self._version = version

    @property
    def key(self) -> str:
        return self._inner.key

    @property
    def size(self) -> int:
        return self._inner.size

    @property
    def etag(self) -> str:
        return self._inner.etag

    @property
    def last_modified(self) -> datetime | None:
        return self._inner.last_modified

    def read_range(self, offset: int, length: int) -> bytes:
        data = self._inner.read_range(offset, length)
        self._store.after_range_read(self._version)

        return data


@dataclass(frozen=True, slots=True)
class Effects:
    catalog_writes: int
    published: int


class Bench:
    def __init__(
        self,
        lake: Lake,
        contract: TableContract,
        max_workers: int = 2,
        failures: Sequence[FailurePoint] = (),
    ) -> None:
        self.plan = CrashPlan(*failures)
        registry = lake.registry(contract)
        self._catalog = OwnedCatalog(
            FaultInjectingCatalog(lake.catalog, self.plan), DEPLOYMENT
        )
        self._contents = PartitionContents(lake.objects, registry)
        self._router = SinkRouter(
            [SinkRoute(FaultInjectingEventSink(lake.sink, self.plan))]
        )
        self.ingest = self._ingest_service(lake, contract, max_workers)
        self.repair = self._repair_service(lake, contract)
        self.planner = ReconcilePlanner(
            self._catalog, lake.objects, self._contents, lake.state, lake.clock
        )

    def catalog_writes(self) -> int:
        return sum(self.plan.calls_to(call) for call in CATALOG_WRITES)

    def _committer(self, lake: Lake, tables: TableCache) -> SchemaCommitter:
        return SchemaCommitter(
            self._catalog, tables, lake.state, lake.archive, lake.clock
        )

    def _ingest_service(
        self, lake: Lake, contract: TableContract, max_workers: int
    ) -> IngestService:
        registry = lake.registry(contract)
        tables = TableCache(self._catalog)

        return IngestService(
            registry=registry,
            receipts=lake.receipts,
            objects=lake.objects,
            inspectors=InspectorFactory(PyArrowFooterDecoder()),
            tables=tables,
            committer=self._committer(lake, tables),
            registrar=PartitionRegistrar(self._catalog, lake.state, lake.clock),
            removal=PartitionRemoval(
                registry, self._catalog, self._contents, lake.state, lake.clock
            ),
            router=self._router,
            envelopes=lake.envelopes,
            clock=lake.clock,
            max_workers=max_workers,
        )

    def _repair_service(self, lake: Lake, contract: TableContract) -> PartitionRepair:
        return PartitionRepair(
            lake.registry(contract),
            lake.objects,
            self._contents,
            InspectorFactory(PyArrowFooterDecoder()),
            self._committer(lake, TableCache(self._catalog)),
            PartitionRegistrar(self._catalog, lake.state, lake.clock),
            self._catalog,
            lake.state,
            self._router,
            lake.envelopes,
            lake.clock,
        )


def lists_generation(envelope: Envelope, version: ObjectVersion) -> bool:
    text = json.dumps(envelope.to_dict(), sort_keys=True)
    marker = version.version_id or version.etag

    return version.key.key in text and marker in text


def processed_alone(contract: TableContract, data: bytes) -> Lake:
    lake = Lake.create()
    lake.create_table(contract, INVENTORY_SCHEMA)
    key = partition_key(contract, VALUES, FILE_NAME)
    written = sequenced(
        lake.objects.put(key, data, checksum_of(data, contract.integrity)),
        data,
        contract.integrity,
    )
    arrival = lake.created(notified(written))
    service = ingest_service(lake, contract, max_workers=1)
    assert service.handle_batch([arrival])[arrival] is IngestOutcome.REGISTERED

    return lake


class Race:
    def __init__(
        self,
        mode: IntegrityMode = IntegrityMode.ETAG,
        failures: Sequence[FailurePoint] = (),
    ) -> None:
        self.contract = replace(OVERWRITE_CONTRACT, integrity=mode)
        self.store = OverwritableObjectStore(mode)
        self.lake = replace(Lake.create(), objects=self.store)
        self.lake.create_table(self.contract, INVENTORY_SCHEMA)
        self.bench = Bench(self.lake, self.contract, failures=failures)
        key = partition_key(self.contract, VALUES, FILE_NAME)
        self.first = sequenced(
            self.store.put(key, OLD_GENERATION, checksum_of(OLD_GENERATION, mode)),
            OLD_GENERATION,
            mode,
        )
        self.second = version_of(key, NEW_GENERATION, mode)
        self.first_arrival = self.lake.created(notified(self.first), "message-old")
        self.second_arrival = self.lake.created(notified(self.second), "message-new")
        self.staged: tuple[Envelope, ...] = ()

    def overwrite_during_first_inspection(self) -> None:
        self.store.overwrite_after_first_range_read(self.first, NEW_GENERATION)
        self.store.hold_until_overwritten(self.second)

    def overwrite_before_any_read(self) -> None:
        self.store.overwrite(self.first, NEW_GENERATION)

    def fail_publish_after_staging(self) -> None:
        assert self.deliver(self.first_arrival) == (IngestOutcome.RETRY,)
        assert self.published() == ()
        self.staged = probe_claim(self.lake, self.first).pending
        assert self.staged, "nothing was staged before the publish failed"

    def change_object(self, change: Change) -> None:
        if change is Change.DELETED:
            self.store.delete(self.first.key)
        else:
            self.store.overwrite(self.first, NEW_GENERATION)
        self.require_old_generation_gone(change)

    def require_old_generation_gone(self, change: Change) -> None:
        gone = ObjectRemoved if change is Change.DELETED else ObjectGenerationChanged
        with pytest.raises(gone):
            self.store.head(self.first)

    def batch(self, new_arrives_first: bool) -> tuple[ObjectEvent, ObjectEvent]:
        if new_arrives_first:
            return (self.second_arrival, self.first_arrival)

        return (self.first_arrival, self.second_arrival)

    def deliver(self, *arrivals: ObjectEvent) -> tuple[IngestOutcome, ...]:
        outcomes = self.bench.ingest.handle_batch(arrivals)

        return tuple(outcomes[arrival] for arrival in arrivals)

    def deliver_without_effects(
        self, *arrivals: ObjectEvent
    ) -> tuple[IngestOutcome, ...]:
        before = self.effects()
        outcomes = self.deliver(*arrivals)
        assert self.effects() == before, "a repeated arrival changed the lake"

        return outcomes

    def reconcile_plan(self) -> list[ReconcileItem]:
        scope = ReconcileScope.recent(self.contract.reconcile_lookback)

        return list(self.bench.planner.plan(self.contract, scope, apply=True))

    def apply_plan(self, plan: list[ReconcileItem]) -> tuple[RepairOutcome, ...]:
        return tuple(self.bench.repair.apply(item, CORRELATION_ID) for item in plan)

    def effects(self) -> Effects:
        return Effects(self.bench.catalog_writes(), len(self.lake.sink.published))

    def published(self) -> tuple[Envelope, ...]:
        return self.lake.sink.published

    def announcement_ids(self) -> set[str]:
        return {
            envelope.id
            for envelope in self.published()
            if envelope.type is EventType.PARTITION_AVAILABLE
        }

    def listing(self, version: ObjectVersion) -> list[Envelope]:
        return [
            envelope
            for envelope in self.published()
            if lists_generation(envelope, version)
        ]

    def final_statuses(self) -> dict[ObjectVersion, ReceiptStatus]:
        receipts = final_receipts(self.lake, (self.contract,))

        return {version: receipt.status for version, receipt in receipts.items()}

    def require_overwrite_during_inspection(self) -> None:
        assert self.first in self.store.opened, "the old generation was never opened"
        assert self.store.range_reads[self.first] == 1, (
            "the overwrite did not land between the old generation's range reads"
        )
        assert self.store.replaced_by.get(self.first) == self.second, (
            "the new generation never replaced the old one"
        )

    def require_old_generation_unreadable(self) -> None:
        assert self.first in self.store.opened, "the old generation was never opened"
        assert self.store.range_reads[self.first] == 0, "old bytes were still read"
        assert self.store.replaced_by.get(self.first) == self.second, (
            "the new generation never replaced the old one"
        )

    def assert_matches_processing_only_the_new_generation(self) -> None:
        inputs = ConvergenceInputs((self.contract,), (self.second,), OBSERVABLE_SCHEMAS)
        Convergence(processed_alone(self.contract, NEW_GENERATION), self.lake).verify(
            inputs
        )
        self._require_aborted_generation_unannounced()

    def assert_reconciled_matches_processing_only_the_new_generation(self) -> None:
        reference = processed_alone(self.contract, NEW_GENERATION)
        inputs = ConvergenceInputs((self.contract,), (self.second,), OBSERVABLE_SCHEMAS)
        convergence = Convergence(reference, self.lake)
        convergence.verify_catalog(inputs.contracts)
        convergence.verify_change_records(inputs.contracts)
        convergence.verify_remembered_schemas(inputs)
        assert envelopes_by_key(self.lake).keys() == envelopes_by_key(reference).keys()
        self._require_aborted_generation_unannounced()

    def assert_catalog_matches_processing_only(self, data: bytes) -> None:
        reference = processed_alone(self.contract, data)
        Convergence(reference, self.lake).verify_catalog((self.contract,))

    def assert_receipt_matches_processing_the_old_generation_directly(self) -> None:
        reference = processed_alone(self.contract, OLD_GENERATION)
        inputs = ConvergenceInputs((self.contract,), (self.first,), OBSERVABLE_SCHEMAS)
        Convergence(reference, self.lake).verify_receipts(inputs)

    def _require_aborted_generation_unannounced(self) -> None:
        assert self.listing(self.first) == [], (
            "an aborted inspection emitted an event for the old generation"
        )
        assert len(self.announcement_ids()) == 1, "the partition was announced twice"
        assert self.listing(self.second), "no event lists the new generation"
