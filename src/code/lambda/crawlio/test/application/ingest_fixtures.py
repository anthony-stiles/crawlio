import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timedelta
from typing import Literal

import pyarrow as pa
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.ingest import DEFAULT_LEASE, IngestService
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.application.schema_committer import SchemaCommitter, change_id
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EventOrigin,
    EventType,
    PartitionAvailable,
    RegisteredObject,
    SchemaChanged,
)
from crawlio.domain.identity import (
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    Claim,
    ObjectReceipts,
    PartitionState,
    PartitionStatus,
    Receipt,
    ReceiptStatus,
)
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.event_sink import EventSink, PublishResult
from crawlio.ports.receipt_store import ReceiptStore

from .application_fixtures import (
    ADDITIVE,
    BUCKET,
    CORRELATION_ID,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
    STRICT,
    Lake,
    parquet_bytes,
    table_contract,
    table_ref_of,
)

VALUES = ("2026", "10", "28", "15")
OTHER_VALUES = ("2026", "10", "28", "16")
THIRD_VALUES = ("2026", "10", "28", "17")
TABLE_REF = TableRef(DATABASE, "inventory")
RATES_REF = TableRef(DATABASE, "rates")
DIRECTORY = S3Location(
    BUCKET,
    "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=28/arrivalHour=15/",
)
PROBE_LEASE = timedelta(minutes=1)
LATER = timedelta(minutes=5)

CONTRACT = table_contract(evolution=ADDITIVE)
MANUAL_CONTRACT = table_contract(evolution=MANUAL)
STRICT_CONTRACT = table_contract(evolution=STRICT)
RATES_CONTRACT = table_contract("rates", evolution=ADDITIVE)

INVENTORY_ARROW = pa.schema([("id", pa.int64()), ("name", pa.string())])
QUANTITY_ARROW = pa.schema(
    [("id", pa.int64()), ("name", pa.string()), ("quantity", pa.int32())]
)
TEXT_ID_ARROW = pa.schema([("id", pa.string()), ("name", pa.string())])
QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]}, QUANTITY_ARROW
)
TEXT_ID_FILE = parquet_bytes({"id": ["1", "2"], "name": ["a", "b"]}, TEXT_ID_ARROW)
NOT_PARQUET = b"x" * 64

Operation = Literal["claim", "stage", "complete", "release"]


def do_nothing() -> None:
    return None


class CountingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[Envelope, ...]] = []
        self.thread_ids: list[int] = []

    @property
    def name(self) -> str:
        return "counting"

    @property
    def published(self) -> tuple[Envelope, ...]:
        return tuple(envelope for call in self.calls for envelope in call)

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.calls.append(tuple(envelopes))
        self.thread_ids.append(threading.get_ident())

        return PublishResult()


class ScriptedSink:
    def __init__(self, on_publish: Callable[[], None] = do_nothing) -> None:
        self.rejected_ids: set[str] = set()
        self.rejected_types: set[EventType] = set()
        self.rejected_pairs: set[tuple[EventType, str]] = set()
        self.raising = False
        self.attempts: list[tuple[Envelope, ...]] = []
        self.accepted: list[Envelope] = []
        self._on_publish = on_publish

    @property
    def name(self) -> str:
        return "scripted"

    def recover(self) -> None:
        self.rejected_ids.clear()
        self.rejected_types.clear()
        self.rejected_pairs.clear()
        self.raising = False

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self._on_publish()
        self.attempts.append(tuple(envelopes))
        if self.raising:
            raise RuntimeError("sink is down")
        failed = frozenset(
            envelope.id for envelope in envelopes if self._rejects(envelope)
        )
        self.accepted.extend(e for e in envelopes if e.id not in failed)

        return PublishResult(failed)

    def _rejects(self, envelope: Envelope) -> bool:
        return (
            envelope.id in self.rejected_ids
            or envelope.type in self.rejected_types
            or (envelope.type, envelope.table) in self.rejected_pairs
        )


class CountingCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.creations: list[tuple[TableRef, tuple[CatalogPartition, ...]]] = []
        self.lookups: list[TableRef] = []
        self.thread_ids: list[int] = []

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> dict[PartitionValues, CatalogPartition]:
        self.lookups.append(table.ref)

        return dict(super().get_partitions(table, values))

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self.creations.append((table.ref, tuple(partitions)))
        self.thread_ids.append(threading.get_ident())
        super().create_partitions(table, partitions)

    def created_values(self) -> list[tuple[str, set[tuple[str, ...]]]]:
        return [
            (ref.name, {partition.values for partition in partitions})
            for ref, partitions in self.creations
        ]


class ScriptedState(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.reads_after_publish: list[TableRef] = []
        self._counting = False
        self._change_failures: dict[tuple[ChangeStatus, str], Exception] = {}
        self._partition_failures: dict[PartitionStatus, Exception] = {}

    def start_counting_reads(self) -> None:
        self._counting = True

    def fail_recording(
        self, status: ChangeStatus, table_name: str, error: Exception
    ) -> None:
        self._change_failures[(status, table_name)] = error

    def fail_saving(self, status: PartitionStatus, error: Exception) -> None:
        self._partition_failures[status] = error

    def recover(self) -> None:
        self._change_failures.clear()
        self._partition_failures.clear()

    def change_records(self, ref: TableRef) -> list[ChangeRecord]:
        return list(super().changes(ref))

    def change_statuses(self, ref: TableRef) -> list[ChangeStatus]:
        return [change.status for change in self.change_records(ref)]

    def partition_status(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionStatus | None:
        stored = self.find_partition(ref, values)

        return None if stored is None else stored.status

    def record_change(self, change: ChangeRecord) -> None:
        error = self._change_failures.get((change.status, change.table.name))
        if error is not None:
            raise error
        super().record_change(change)

    def save_partition(self, state: PartitionState) -> None:
        error = self._partition_failures.get(state.status)
        if error is not None:
            raise error
        super().save_partition(state)

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        if self._counting and status is ChangeStatus.APPLYING:
            self.reads_after_publish.append(ref)

        return super().changes(ref, status)


class RecordingReceipts:
    def __init__(self, wrapped: InMemoryReceiptStore) -> None:
        self._wrapped = wrapped
        self.claimed: list[ObjectVersion] = []
        self.staged: dict[ObjectVersion, list[tuple[Envelope, ...]]] = {}
        self.completed: list[Receipt] = []
        self.looked_up: list[ObjectKey] = []

    @property
    def statuses(self) -> dict[ObjectVersion, ReceiptStatus]:
        return {receipt.version: receipt.status for receipt in self.completed}

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        self.claimed.append(version)

        return self._wrapped.claim(version, lease)

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self.staged.setdefault(claim.version, []).append(tuple(pending))
        self._wrapped.stage(claim, pending, *_intended(intended_receipt))

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        self._wrapped.complete(claim, receipt)
        self.completed.append(receipt)

    def release(self, claim: Claim) -> None:
        self._wrapped.release(claim)

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        return self._wrapped.receipts_for_table(table, status, limit)

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        self.looked_up.append(key)

        return self._wrapped.receipts_for_object(key)

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        return self._wrapped.reopened_for_table(table)

    def reopen(self, version: ObjectVersion) -> bool:
        return self._wrapped.reopen(version)

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        return self._wrapped.reopen_rewritten(version, evidence)


class FlakyReceipts:
    def __init__(self, wrapped: InMemoryReceiptStore) -> None:
        self._wrapped = wrapped
        self._failures: dict[tuple[Operation, ObjectVersion], Exception] = {}
        self.claimed: list[ObjectVersion] = []
        self.leases: list[timedelta] = []
        self.completed: list[Receipt] = []

    def fail(
        self, operation: Operation, version: ObjectVersion, error: Exception
    ) -> None:
        self._failures[(operation, version)] = error

    def recover(self) -> None:
        self._failures.clear()

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        self.claimed.append(version)
        self.leases.append(lease)
        self._raise_if_failing("claim", version)

        return self._wrapped.claim(version, lease)

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self._raise_if_failing("stage", claim.version)
        self._wrapped.stage(claim, pending, *_intended(intended_receipt))

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        self._raise_if_failing("complete", claim.version)
        self._wrapped.complete(claim, receipt)
        self.completed.append(receipt)

    def release(self, claim: Claim) -> None:
        self._raise_if_failing("release", claim.version)
        self._wrapped.release(claim)

    def receipts_for_table(
        self, table: TableRef, status: ReceiptStatus, limit: int | None = None
    ) -> Iterator[Receipt]:
        return self._wrapped.receipts_for_table(table, status, limit)

    def receipts_for_object(self, key: ObjectKey) -> ObjectReceipts:
        return self._wrapped.receipts_for_object(key)

    def reopened_for_table(self, table: TableRef) -> tuple[ObjectVersion, ...]:
        return self._wrapped.reopened_for_table(table)

    def reopen(self, version: ObjectVersion) -> bool:
        return self._wrapped.reopen(version)

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        return self._wrapped.reopen_rewritten(version, evidence)

    def _raise_if_failing(self, operation: Operation, version: ObjectVersion) -> None:
        error = self._failures.get((operation, version))
        if error is not None:
            raise error


def _intended(intended_receipt: Receipt | None) -> tuple[Receipt, ...]:
    return () if intended_receipt is None else (intended_receipt,)


def ingest_service(
    lake: Lake,
    *contracts: TableContract,
    sink: EventSink | None = None,
    receipts: ReceiptStore | None = None,
    inspectors: InspectorFactory | None = None,
    max_workers: int = 2,
    lease: timedelta = DEFAULT_LEASE,
) -> IngestService:
    registry = lake.registry(*contracts)
    tables = TableCache(lake.owned)
    contents = PartitionContents(lake.objects, registry)

    return IngestService(
        registry=registry,
        receipts=lake.receipts if receipts is None else receipts,
        objects=lake.objects,
        inspectors=InspectorFactory(PyArrowFooterDecoder())
        if inspectors is None
        else inspectors,
        tables=tables,
        committer=SchemaCommitter(
            lake.owned, tables, lake.state, lake.archive, lake.clock
        ),
        registrar=PartitionRegistrar(lake.owned, lake.state, lake.clock),
        removal=PartitionRemoval(
            registry, lake.owned, contents, lake.state, lake.clock
        ),
        router=SinkRouter([SinkRoute(lake.sink if sink is None else sink)]),
        envelopes=lake.envelopes,
        clock=lake.clock,
        max_workers=max_workers,
        lease=lease,
    )


def active_lake(*contracts: TableContract) -> Lake:
    lake = Lake.create()
    for contract in contracts:
        lake.create_table(contract)

    return lake


def counting_lake(*contracts: TableContract) -> tuple[Lake, CountingCatalog]:
    lake = Lake.create()
    catalog = CountingCatalog()
    lake.catalog = catalog
    lake.owned = OwnedCatalog(catalog, DEPLOYMENT)
    for contract in contracts:
        lake.create_table(contract)

    return lake, catalog


def state_lake(*contracts: TableContract) -> tuple[Lake, ScriptedState]:
    lake = Lake.create()
    state = ScriptedState()
    lake.state = state
    for contract in contracts:
        lake.create_table(contract)

    return lake, state


def inventory_rows(count: int) -> bytes:
    ids = list(range(count))

    return parquet_bytes(
        {"id": ids, "name": [f"item-{number}" for number in ids]}, INVENTORY_ARROW
    )


def put_rows(
    lake: Lake,
    contract: TableContract,
    values: tuple[str, ...],
    file_name: str,
    rows: int = 3,
) -> ObjectVersion:
    return lake.put_in_partition(contract, values, file_name, inventory_rows(rows))


def untouched_version(key: ObjectKey) -> ObjectVersion:
    return ObjectVersion(key, 10, "etag-untouched")


def partition_ref(contract: TableContract, values: tuple[str, ...]) -> PartitionRef:
    return PartitionRef(table_ref_of(contract), contract.layout.names, values)


def wrapped(
    lake: Lake,
    event: DomainEvent,
    contract: TableContract = CONTRACT,
    correlation_id: str = CORRELATION_ID,
) -> Envelope:
    return lake.envelopes.wrap(
        event, contract.mode, EventOrigin.NOTIFICATION, correlation_id
    )


def partition_available(
    contract: TableContract,
    values: tuple[str, ...],
    *objects: tuple[ObjectVersion, int],
    at: datetime = NOW,
) -> PartitionAvailable:
    return PartitionAvailable(
        partition=partition_ref(contract, values),
        location=PartitionContents.directory_of(contract, values),
        objects=tuple(
            RegisteredObject(version, RecordCount.exact(rows))
            for version, rows in objects
        ),
        occurred_at=at,
    )


def bootstrap_schema_changed(
    contract: TableContract, schema: Schema = INVENTORY_SCHEMA, at: datetime = NOW
) -> SchemaChanged:
    ref = table_ref_of(contract)

    return SchemaChanged.bootstrap(
        ref,
        change_id(ref, schema.fingerprint(), None),
        schema,
        schema.fingerprint(),
        at,
    )


def type_counts(envelopes: Iterable[Envelope]) -> Counter[EventType]:
    return Counter(envelope.type for envelope in envelopes)


def probe_claim(lake: Lake, version: ObjectVersion) -> Claim:
    claim = lake.receipts.claim(version, PROBE_LEASE)
    if claim.is_acquired:
        lake.receipts.release(claim)

    return claim


def schema_of(lake: Lake, contract: TableContract) -> Schema:
    table = lake.table(contract)
    assert table is not None

    return table.schema
