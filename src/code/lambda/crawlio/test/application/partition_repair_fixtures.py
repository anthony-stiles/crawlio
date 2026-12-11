from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import pyarrow as pa
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_repair import PartitionRepair, RepairOutcome
from crawlio.application.schema_committer import SchemaCommitter, change_id
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EventOrigin,
    EventType,
    PartitionAvailable,
    RegisteredObject,
    SchemaChangeCause,
    SchemaChanged,
)
from crawlio.domain.evolution import ChangeKind, SchemaChange
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectVersion, PartitionRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    PartitionState,
    PartitionStatus,
)
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.event_sink import EventSink, PublishResult

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    BUCKET,
    CORRELATION_ID,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    Lake,
    parquet_bytes,
    table_contract,
    table_ref_of,
)

CONTRACT = table_contract(evolution=MANUAL)
ADDITIVE_CONTRACT = table_contract(evolution=ADDITIVE)
BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)

VALUES = ("2026", "10", "28", "14")
OTHER_VALUES = ("2026", "10", "28", "15")
GRACE = CONTRACT.removal_grace
TICK = timedelta(seconds=1)
LATER = timedelta(minutes=10)
RUN_ID = "reconcile-run-7"
STRAY_DIRECTORY = S3Location(BUCKET, "lake/inventory/tmp/")
REMOVAL_REASON = "empty_beyond_grace"

QUANTITY_PARQUET_SCHEMA = pa.schema(
    [("id", pa.int64()), ("name", pa.string()), ("quantity", pa.int32())]
)
QUANTITY_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")
)


def inventory_file(rows: int) -> bytes:
    return parquet_bytes(
        {
            "id": list(range(rows)),
            "name": [f"item-{row}" for row in range(rows)],
        }
    )


def quantity_file(rows: int) -> bytes:
    return parquet_bytes(
        {
            "id": list(range(rows)),
            "name": [f"item-{row}" for row in range(rows)],
            "quantity": list(range(rows)),
        },
        QUANTITY_PARQUET_SCHEMA,
    )


def counted(version: ObjectVersion, rows: int) -> RegisteredObject:
    return RegisteredObject(version, RecordCount.exact(rows))


def uncounted(version: ObjectVersion) -> RegisteredObject:
    return RegisteredObject(version, RecordCount.unknown())


def envelope_ids(envelopes: Sequence[Envelope]) -> list[str]:
    return [envelope.id for envelope in envelopes]


class BatchSink:
    def __init__(self) -> None:
        self.batches: list[tuple[Envelope, ...]] = []

    @property
    def name(self) -> str:
        return "batches"

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.batches.append(tuple(envelopes))

        return PublishResult()


class OutageSink:
    def __init__(self, refused_types: frozenset[EventType]) -> None:
        self._refused_types = refused_types
        self.offered: list[tuple[Envelope, ...]] = []

    @property
    def name(self) -> str:
        return "outage"

    def recover(self) -> None:
        self._refused_types = frozenset()

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.offered.append(tuple(envelopes))
        refused = (
            envelope.id
            for envelope in envelopes
            if envelope.type in self._refused_types
        )

        return PublishResult(frozenset(refused))


@dataclass(frozen=True, slots=True)
class Footprint:
    table: CatalogTable | None
    partitions: Mapping[PartitionValues, S3Location]
    state: PartitionState | None
    changes: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]


class Scene:
    def __init__(self, contract: TableContract, lake: Lake | None = None) -> None:
        self.contract = contract
        self.lake = Lake.create() if lake is None else lake
        self.ref = table_ref_of(contract)
        self._registry = self.lake.registry(contract)
        self.repair = self.repair_publishing_to(self.lake.sink)

    @classmethod
    def over_catalog(cls, contract: TableContract, catalog: InMemoryCatalog) -> Scene:
        lake = replace(
            Lake.create(), catalog=catalog, owned=OwnedCatalog(catalog, DEPLOYMENT)
        )

        return cls(contract, lake)

    def repair_publishing_to(self, sink: EventSink) -> PartitionRepair:
        lake = self.lake

        return PartitionRepair(
            self._registry,
            lake.objects,
            PartitionContents(lake.objects, self._registry),
            InspectorFactory(PyArrowFooterDecoder()),
            SchemaCommitter(
                lake.owned, TableCache(lake.owned), lake.state, lake.archive, lake.clock
            ),
            PartitionRegistrar(lake.owned, lake.state, lake.clock),
            lake.owned,
            lake.state,
            SinkRouter([SinkRoute(sink)]),
            lake.envelopes,
            lake.clock,
        )

    def apply(
        self, item: ReconcileItem, correlation_id: str = CORRELATION_ID
    ) -> RepairOutcome:
        return self.repair.apply(item, correlation_id)

    def create_table(
        self, schema: Schema = INVENTORY_SCHEMA, *, owner: str | None = DEPLOYMENT
    ) -> CatalogTable:
        return self.lake.create_table(self.contract, schema, owner=owner)

    def table(self) -> CatalogTable:
        table = self.lake.table(self.contract)
        assert table is not None

        return table

    def put_data(
        self, file_name: str, data: bytes, values: PartitionValues = VALUES
    ) -> ObjectVersion:
        return self.lake.put_in_partition(self.contract, values, file_name, data)

    def register_in_catalog(self, values: PartitionValues = VALUES) -> None:
        self.lake.add_catalog_partition(self.contract, values)

    def save_registered_state(self) -> None:
        state = PartitionState.registered(self.partition_ref(), self.directory(), NOW)
        self.lake.state.save_partition(state)

    def save_removed_state(self, at: datetime) -> None:
        registered = PartitionState.registered(
            self.partition_ref(), self.directory(), at
        )
        self.lake.state.save_partition(registered.mark_removed(at))

    def mark_empty_since(self, at: datetime) -> None:
        state = PartitionState(
            self.partition_ref(),
            PartitionStatus.EMPTY_CANDIDATE,
            self.directory(),
            at,
            at,
        )
        self.lake.state.save_partition(state)

    def directory(self, values: PartitionValues = VALUES) -> S3Location:
        return PartitionContents.directory_of(self.contract, values)

    def partition_ref(self, values: PartitionValues = VALUES) -> PartitionRef:
        return PartitionRef(self.ref, self.contract.layout.names, values)

    def item(
        self,
        action: ReconcileAction,
        values: PartitionValues = VALUES,
        *,
        apply: bool = True,
    ) -> ReconcileItem:
        return ReconcileItem(self.ref, values, action, self.directory(values), apply)

    def violation_item(self, *, apply: bool = True) -> ReconcileItem:
        return ReconcileItem(
            self.ref, (), ReconcileAction.REPORT_VIOLATION, STRAY_DIRECTORY, apply
        )

    def stage(
        self,
        action: ReconcileAction,
        *,
        apply: bool = True,
        owner: str | None = DEPLOYMENT,
    ) -> ReconcileItem:
        if action is ReconcileAction.REPORT_VIOLATION:
            return self.violation_item(apply=apply)
        self.create_table(owner=owner)
        if action is ReconcileAction.REGISTER:
            self.put_data("part-0.parquet", inventory_file(2))

            return self.item(action, apply=apply)
        self.register_in_catalog()
        if action is ReconcileAction.REMOVE:
            self.mark_empty_since(NOW - GRACE)

        return self.item(action, apply=apply)

    def quantity_added(self, before: CatalogTable) -> SchemaChanged:
        identity = change_id(
            self.ref, INVENTORY_WITH_QUANTITY.fingerprint(), before.version_id
        )

        return SchemaChanged(
            self.ref,
            identity,
            (QUANTITY_ADDED,),
            INVENTORY_SCHEMA.fingerprint(),
            INVENTORY_WITH_QUANTITY.fingerprint(),
            NOW,
            SchemaChangeCause.INGEST,
        )

    def bootstrap_event(self, schema: Schema = INVENTORY_SCHEMA) -> SchemaChanged:
        return SchemaChanged.bootstrap(
            self.ref,
            change_id(self.ref, schema.fingerprint(), None),
            schema,
            schema.fingerprint(),
            NOW,
        )

    def available(
        self, *objects: RegisteredObject, values: PartitionValues = VALUES
    ) -> PartitionAvailable:
        return PartitionAvailable(
            self.partition_ref(values), self.directory(values), objects, NOW
        )

    def envelope(
        self, event: DomainEvent, correlation_id: str = CORRELATION_ID
    ) -> Envelope:
        return self.lake.envelopes.wrap(
            event, self.contract.mode, EventOrigin.RECONCILE, correlation_id
        )

    def published(self) -> tuple[Envelope, ...]:
        return self.lake.sink.published

    def partition_state(self) -> PartitionState | None:
        return self.lake.state.find_partition(self.ref, VALUES)

    def change_statuses(self) -> dict[str, ChangeStatus]:
        return {
            change.id: change.status for change in self.lake.state.changes(self.ref)
        }

    def catalog_locations(self) -> dict[PartitionValues, S3Location]:
        table = self.lake.table(self.contract)
        if table is None:
            return {}

        return {
            partition.values: partition.location
            for partition in self.lake.catalog.list_partitions(table)
        }

    def footprint(self) -> Footprint:
        return Footprint(
            self.lake.table(self.contract),
            self.catalog_locations(),
            self.partition_state(),
            tuple(self.lake.state.changes(self.ref)),
            self.published(),
        )
