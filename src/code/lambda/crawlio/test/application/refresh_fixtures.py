from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta

import pyarrow as pa
from crawlio.adapters.memory.object_store import sha256_checksum_of
from crawlio.application.event_delivery import EventDelivery
from crawlio.application.ingest import IngestService
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import (
    SchemaCommit,
    SchemaCommitter,
    TableDecider,
)
from crawlio.application.schema_refresh import (
    RefreshFileOutcome,
    RefreshFrom,
    RefreshPlan,
    RefreshResult,
    RefreshSource,
    SchemaRefresh,
)
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import OWNER_PARAMETER, CatalogTable
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.file_format import CsvFormat, JsonFormat
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef, WriteEvidence
from crawlio.domain.layout import S3Location
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    Claim,
    ObjectReceipts,
    Receipt,
    ReceiptStatus,
)
from crawlio.domain.storage_formats import StorageFormats
from crawlio.ports.archive import Archive
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.catalog import Catalog, NotOwned
from crawlio.ports.clock import Clock
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.receipt_store import ReceiptStore
from crawlio.ports.state_store import StateStore

from .application_fixtures import (
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    Lake,
    csv_bytes,
    json_lines_bytes,
    parquet_bytes,
    partition_key,
    table_contract,
    table_ref_of,
)
from .empty_evidence_fixtures import INSPECTORS
from .ingest_fixtures import (
    INVENTORY_ARROW,
    QUANTITY_ARROW,
    VALUES,
    ScriptedSink,
    do_nothing,
    ingest_service,
)
from .schema_committer_fixtures import PRICE_SCHEMA, DelegatingCatalog

REFRESH_CORRELATION_ID = "refresh-1"
READMIT_CORRELATION_ID = "readmit-1"
SEED_LEASE = timedelta(minutes=1)
RECEIPT_SPACING = timedelta(minutes=1)
FOREIGN_OWNER = "other-prod"
APPROVED_KINDS = (
    ChangeKind.COLUMN_ADDED,
    ChangeKind.FIELD_ADDED,
    ChangeKind.TYPE_WIDENED,
)

INVENTORY_WITH_PRICE = PRICE_SCHEMA
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
INT_ID_SCHEMA = Schema((Column.of("id", "int"), Column.of("name", "string")))
INT_ID_WITH_QUANTITY = INT_ID_SCHEMA.with_columns((Column.of("quantity", "int"),))
INVENTORY_WITH_QUANTITY_TEXT = INVENTORY_SCHEMA.with_columns(
    (Column.of("quantity", "string"),)
)
INVENTORY_WITH_JSON_QUANTITY = INVENTORY_SCHEMA.with_columns(
    (Column.of("quantity", "bigint"),)
)
INVENTORY_WITH_WEIGHT = INVENTORY_SCHEMA.with_columns((Column.of("weight", "double"),))

QUANTITY_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")
)
ID_WIDENED = SchemaChange(
    ChangeKind.TYPE_WIDENED, "id", PrimitiveType("int"), PrimitiveType("bigint")
)
NAME_MISSING = SchemaChange(
    ChangeKind.COLUMN_MISSING, "name", PrimitiveType("string"), None
)

PRICE_ARROW = INVENTORY_ARROW.append(pa.field("price", pa.float64()))
WEIGHT_ARROW = INVENTORY_ARROW.append(pa.field("weight", pa.float64()))
TEXT_WEIGHT_ARROW = INVENTORY_ARROW.append(pa.field("weight", pa.string()))
INT_ID_ARROW = pa.schema([("id", pa.int32()), ("name", pa.string())])
TEXT_ID_QUANTITY_ARROW = pa.schema(
    [("id", pa.string()), ("name", pa.string()), ("quantity", pa.int32())]
)

INVENTORY_FILE = parquet_bytes({"id": [1, 2], "name": ["a", "b"]}, INVENTORY_ARROW)
PRICE_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "price": [1.5, 2.5]}, PRICE_ARROW
)
WEIGHT_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": [1.5, 2.5]}, WEIGHT_ARROW
)
TEXT_WEIGHT_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": ["1.5", "2.5"]}, TEXT_WEIGHT_ARROW
)
QUANTITY_AND_PRICE_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6], "price": [1.5, 2.5]},
    QUANTITY_ARROW.append(pa.field("price", pa.float64())),
)
ID_ONLY_FILE = parquet_bytes({"id": [1, 2]}, pa.schema([("id", pa.int64())]))
TEXT_ID_FILE = parquet_bytes(
    {"id": ["1", "2"], "name": ["a", "b"]},
    pa.schema([("id", pa.string()), ("name", pa.string())]),
)
TEXT_ID_QUANTITY_FILE = parquet_bytes(
    {"id": ["1", "2"], "name": ["a", "b"], "quantity": [5, 6]}, TEXT_ID_QUANTITY_ARROW
)
INT_ID_FILE = parquet_bytes({"id": [1, 2], "name": ["a", "b"]}, INT_ID_ARROW)
INT_ID_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]},
    INT_ID_ARROW.append(pa.field("quantity", pa.int32())),
)
REGION_ONLY_FILE = parquet_bytes({"region": ["eu", "eu"]})

JSON_QUANTITY_FILE = json_lines_bytes([{"id": 1, "name": "a", "quantity": 5}])
JSON_PRICE_FILE = json_lines_bytes([{"id": 1, "name": "a", "price": 1.5}])
JSON_TEXT_ID_FILE = json_lines_bytes([{"id": "x", "name": "a"}])
JSON_NULLS_ONLY_FILE = json_lines_bytes([{"note": None}])
CSV_QUANTITY_FILE = csv_bytes([["1", "a", "5"]], header=["id", "name", "quantity"])
CSV_RENAMED_FILE = csv_bytes([["a", "1"]], header=["name", "id"])

ATHENA_ONLY = ReaderSet((Reader.ATHENA_V3,))
MANUAL_FOR_ATHENA = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL, readers=ATHENA_ONLY
)
MANUAL_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)


def json_contract(evolution: EvolutionPolicy) -> TableContract:
    return table_contract("customers", file_format=JsonFormat(), evolution=evolution)


def csv_contract(evolution: EvolutionPolicy) -> TableContract:
    return table_contract(
        "customers",
        file_format=CsvFormat(),
        baseline=INVENTORY_SCHEMA,
        evolution=evolution,
    )


def sha256_contract(evolution: EvolutionPolicy) -> TableContract:
    return replace(table_contract(evolution=evolution), integrity=IntegrityMode.SHA256)


def approving_contract_of(contract: TableContract) -> TableContract:
    policy = contract.evolution
    overrides = {
        **policy.overrides,
        **{kind: EvolutionAction.APPLY for kind in APPROVED_KINDS},
    }
    approving = EvolutionPolicy(
        overrides=overrides,
        bootstrap=False,
        preset=policy.preset,
        readers=policy.readers,
    )

    return replace(contract, evolution=approving)


@dataclass(frozen=True, slots=True)
class RefreshCall:
    contract: TableContract
    merged: Schema
    sample: ObjectVersion


class SpyingCommitter(SchemaCommitter):
    def __init__(
        self,
        catalog: OwnedCatalog,
        tables: TableCache,
        state: StateStore,
        archive: Archive,
        clock: Clock,
    ) -> None:
        super().__init__(catalog, tables, state, archive, clock)
        self.refresh_calls: list[RefreshCall] = []
        self.refresh_results: list[SchemaCommit] = []
        self.approvals: list[tuple[TableRef, frozenset[str]]] = []
        self.before_refresh: Callable[[], None] = do_nothing
        self.before_approval: Callable[[], None] = do_nothing

    def refresh(
        self,
        contract: TableContract,
        merged: Schema,
        sample: ObjectVersion,
        decide: TableDecider | None = None,
    ) -> SchemaCommit:
        self.refresh_calls.append(RefreshCall(contract, merged, sample))
        self.before_refresh()
        result = super().refresh(contract, merged, sample, decide)
        self.refresh_results.append(result)

        return result

    def approve_proposals(
        self, contract: TableContract, observed_fingerprints: Collection[str]
    ) -> tuple[str, ...]:
        self.approvals.append(
            (table_ref_of(contract), frozenset(observed_fingerprints))
        )
        self.before_approval()

        return super().approve_proposals(contract, observed_fingerprints)


class OrderedReceipts:
    def __init__(
        self, wrapped: ReceiptStore, refused: Collection[ObjectVersion] = ()
    ) -> None:
        self._wrapped = wrapped
        self._refused = frozenset(refused)
        self.log: list[tuple[str, ObjectVersion]] = []

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        self.log.append(("claim", version))

        return self._wrapped.claim(version, lease)

    def stage(
        self,
        claim: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        self._wrapped.stage(claim, pending, intended_receipt)

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        self._wrapped.complete(claim, receipt)

    def release(self, claim: Claim) -> None:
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
        self.log.append(("reopen", version))
        if version in self._refused:
            return False

        return self._wrapped.reopen(version)

    def reopen_rewritten(self, version: ObjectVersion, evidence: WriteEvidence) -> bool:
        return self._wrapped.reopen_rewritten(version, evidence)

    def runs(self) -> list[tuple[str, list[ObjectVersion]]]:
        runs: list[tuple[str, list[ObjectVersion]]] = []
        for kind, version in self.log:
            if runs and runs[-1][0] == kind:
                runs[-1][1].append(version)
            else:
                runs.append((kind, [version]))

        return runs

    def versions_logged(self, kind: str) -> list[ObjectVersion]:
        return [version for logged, version in self.log if logged == kind]


class VanishingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self._is_vanished = False

    def vanish(self) -> None:
        self._is_vanished = True

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if self._is_vanished:
            return None

        return super().get_table(ref)


class OwnershipTakenCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self._is_taken = False

    def take_over(self) -> None:
        self._is_taken = True

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        table = super().get_table(ref)
        if table is None or not self._is_taken:
            return table

        return replace(
            table, parameters={**table.parameters, OWNER_PARAMETER: FOREIGN_OWNER}
        )


class OwnershipLostCatalog(DelegatingCatalog):
    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        raise NotOwned(table.ref, FOREIGN_OWNER, DEPLOYMENT)


class CountingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.reads = 0

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self.reads += 1

        return super().get_table(ref)


class TriggeredObjects:
    def __init__(self, wrapped: ObjectStore) -> None:
        self._wrapped = wrapped
        self._trigger: Callable[[], None] = do_nothing

    def arm(self, trigger: Callable[[], None]) -> None:
        self._trigger = trigger

    def open(self, version: ObjectVersion) -> ByteSource:
        self._fire()

        return self._wrapped.open(version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        self._fire()

        return self._wrapped.head(version, with_checksum)

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        self._fire()

        return self._wrapped.list_prefixes(location)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        self._fire()

        return self._wrapped.list_objects(location)

    def _fire(self) -> None:
        trigger = self._trigger
        self._trigger = do_nothing
        trigger()


class RefreshScene:
    def __init__(
        self,
        contract: TableContract,
        *,
        schema: Schema | None = INVENTORY_SCHEMA,
        owner: str | None = DEPLOYMENT,
        others: Sequence[TableContract] = (),
    ) -> None:
        self.contract = contract
        self.ref = table_ref_of(contract)
        self.lake = Lake.create()
        self.sink = ScriptedSink()
        self.objects = TriggeredObjects(self.lake.objects)
        self.registry = self.lake.registry(contract, *others)
        self.catalog = DelegatingCatalog(self.lake.catalog)
        self.use_catalog(self.catalog)
        if schema is not None:
            self.create_table(schema, owner)

    def use_catalog(self, catalog: Catalog) -> None:
        self.owned = OwnedCatalog(catalog, DEPLOYMENT)
        self.lake.owned = self.owned
        self.start_new_invocation()

    def start_new_invocation(self) -> None:
        self.committer = SpyingCommitter(
            self.owned,
            TableCache(self.owned),
            self.lake.state,
            self.lake.archive,
            self.lake.clock,
        )
        self.refresh = SchemaRefresh(
            registry=self.registry,
            catalog=self.owned,
            objects=self.objects,
            receipts=self.lake.receipts,
            integrity=ObjectIntegrity(self.objects, INSPECTORS),
            committer=self.committer,
            delivery=EventDelivery(
                SinkRouter([SinkRoute(self.sink)]), self.lake.envelopes
            ),
        )

    def create_table(self, schema: Schema, owner: str | None = DEPLOYMENT) -> None:
        new_table = StorageFormats().new_table(self.contract, schema)
        parameters = {
            name: value
            for name, value in new_table.parameters.items()
            if name != OWNER_PARAMETER
        }
        if owner is not None:
            parameters[OWNER_PARAMETER] = owner
        self.lake.catalog.create_table(replace(new_table, parameters=parameters))

    def table(self) -> CatalogTable:
        table = self.lake.table(self.contract)
        assert table is not None

        return table

    def during_selection(self, action: Callable[[], None]) -> None:
        self.objects.arm(action)

    def key_of(self, file_name: str, values: tuple[str, ...] = VALUES) -> ObjectKey:
        return partition_key(self.contract, values, file_name)

    def put(
        self, file_name: str, data: bytes, values: tuple[str, ...] = VALUES
    ) -> ObjectVersion:
        return self.lake.put_in_partition(self.contract, values, file_name, data)

    def put_with_checksum(
        self, file_name: str, data: bytes, values: tuple[str, ...] = VALUES
    ) -> ObjectVersion:
        return self.lake.objects.put(
            self.key_of(file_name, values), data, sha256_checksum_of(data)
        )

    def seed_receipt(
        self,
        version: ObjectVersion,
        status: ReceiptStatus,
        table: TableRef | None = None,
    ) -> None:
        claim = self.lake.receipts.claim(version, SEED_LEASE)
        receipt = Receipt(version, status, table=self.ref if table is None else table)
        self.lake.receipts.complete(claim, receipt)
        self.lake.clock.advance(RECEIPT_SPACING)

    def seed_change(
        self,
        change_id: str,
        status: ChangeStatus,
        observed_fingerprint: str,
        sample: ObjectVersion,
    ) -> ChangeRecord:
        record = ChangeRecord(
            change_id,
            self.ref,
            status,
            (),
            observed_fingerprint,
            sample,
            None,
            self.lake.clock.now(),
        )
        self.lake.state.record_change(record)

        return record

    def ingest_service(self) -> IngestService:
        return ingest_service(self.lake, self.contract)

    def ingest(self, *versions: ObjectVersion) -> None:
        service = self.ingest_service()
        service.handle_batch([self.lake.created(version) for version in versions])
        self.lake.clock.advance(RECEIPT_SPACING)

    def from_files(self, *versions: ObjectVersion) -> RefreshFrom:
        return RefreshFrom(tuple(version.key for version in versions))

    def plan(self, source: RefreshSource) -> RefreshPlan:
        return self.refresh.plan(self.ref, source)

    def apply(
        self, source: RefreshSource, correlation_id: str = REFRESH_CORRELATION_ID
    ) -> RefreshResult:
        return self.refresh.apply(self.ref, source, correlation_id)

    def changes(self, status: ChangeStatus | None = None) -> list[ChangeRecord]:
        return list(self.lake.state.changes(self.ref, status))

    def change_statuses(self) -> dict[str, ChangeStatus]:
        return {change.id: change.status for change in self.changes()}

    def delivered(self, event_type: EventType) -> list[Envelope]:
        return [
            envelope for envelope in self.sink.accepted if envelope.type is event_type
        ]

    def delivered_change_ids(self) -> list[str]:
        return [
            str(envelope.detail["changeId"])
            for envelope in self.delivered(EventType.SCHEMA_CHANGED)
        ]

    def attempted_ids(self, event_type: EventType) -> list[str]:
        return [
            envelope.id
            for attempt in self.sink.attempts
            for envelope in attempt
            if envelope.type is event_type
        ]


def outcomes_of(plan: RefreshPlan) -> list[RefreshFileOutcome]:
    return [file.outcome for file in plan.files]


def keys_of(plan: RefreshPlan) -> list[ObjectKey]:
    return [file.version.key for file in plan.files]
