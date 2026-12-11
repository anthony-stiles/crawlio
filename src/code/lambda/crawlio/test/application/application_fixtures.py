import csv
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.object_store import InMemoryObjectStore
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.adapters.memory.table_versions import InMemoryTableVersions
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.config.registry import ContractRegistry
from crawlio.domain.catalog import (
    OWNER_PARAMETER,
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
    StorageFormat,
)
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import EnvelopeFactory
from crawlio.domain.evolution import (
    EvolutionPolicy,
    EvolutionPreset,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.file_format import FileFormat, InspectionLimits, ParquetFormat
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.layout import PartitionKey, PartitionLayout, S3Location
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.schema import Column, Schema

DEPLOYMENT = "example-prod"
BUCKET = "example-lake"
DATABASE = "example_db"
SHADOW_DATABASE = "example_db_shadow"
CRAWLIO_VERSION = "0.1.0"
NOW = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)
CORRELATION_ID = "message-1"
PARTITION_INDEX_NAME = "crawler_partition_index"

ARCHIVE_LOCATION = S3Location(BUCKET, "crawlio-archive/")
LAKE_PREFIX = "lake/"
PARQUET_FILE_FORMAT = ParquetFormat()
DEFAULT_REMOVAL_GRACE = timedelta(seconds=1800)
DEFAULT_RECONCILE_LOOKBACK = timedelta(hours=72)
PARQUET_STORAGE_FORMAT = StorageFormat(
    "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
    "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
    "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
    {"serialization.format": "1"},
)

HOURLY_LAYOUT = PartitionLayout(
    (
        PartitionKey.hive("arrivalyear", "arrivalYear", r"\d{4}"),
        PartitionKey.hive("arrivalmonth", "arrivalMonth", r"\d{2}"),
        PartitionKey.hive("arrivalday", "arrivalDay", r"\d{2}"),
        PartitionKey.hive("arrivalhour", "arrivalHour", r"\d{2}"),
    )
)
DAILY_LAYOUT = PartitionLayout(HOURLY_LAYOUT.keys[:3])
REGION_LAYOUT = PartitionLayout((PartitionKey.hive("region"),))
UNPARTITIONED_LAYOUT = PartitionLayout(())

INVENTORY_SCHEMA = Schema((Column.of("id", "bigint"), Column.of("name", "string")))
INVENTORY_WITH_QUANTITY = INVENTORY_SCHEMA.with_columns((Column.of("quantity", "int"),))

MANUAL = EvolutionPolicy.from_preset(EvolutionPreset.MANUAL)
ADDITIVE = EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE)
STRICT = EvolutionPolicy.from_preset(EvolutionPreset.STRICT)
ADDITIVE_BOOTSTRAP = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, bootstrap=True
)


def table_contract(
    name: str = "inventory",
    *,
    file_format: FileFormat = PARQUET_FILE_FORMAT,
    layout: PartitionLayout = HOURLY_LAYOUT,
    baseline: Schema | None = None,
    evolution: EvolutionPolicy | None = None,
    mode: TableMode = TableMode.ACTIVE,
    database: str = DATABASE,
    timezone: str = "UTC",
    removal_grace: timedelta = DEFAULT_REMOVAL_GRACE,
    reconcile_lookback: timedelta = DEFAULT_RECONCILE_LOOKBACK,
    exclude: tuple[str, ...] = (),
    partition_index_name: str | None = PARTITION_INDEX_NAME,
) -> TableContract:
    return TableContract(
        deployment=DEPLOYMENT,
        database=database,
        name=name,
        location=S3Location(BUCKET, f"{LAKE_PREFIX}{name}/"),
        layout=layout,
        file_format=file_format,
        baseline=baseline,
        evolution=EvolutionPolicy() if evolution is None else evolution,
        mode=mode,
        timezone=timezone,
        inspection=InspectionLimits(),
        removal_grace=removal_grace,
        reconcile_lookback=reconcile_lookback,
        exclude=exclude,
        partition_index_name=partition_index_name,
    )


def resolved_changes(
    contract: TableContract, changes: Iterable[SchemaChange]
) -> tuple[ResolvedChange, ...]:
    return tuple(
        contract.evolution.resolve(change, contract.file_format) for change in changes
    )


def parquet_bytes(
    columns: Mapping[str, Sequence[object]], schema: pa.Schema | None = None
) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(pa.table(dict(columns), schema=schema), buffer)

    return buffer.getvalue()


def json_lines_bytes(documents: Sequence[Mapping[str, object]]) -> bytes:
    return "".join(json.dumps(document) + "\n" for document in documents).encode()


def csv_bytes(
    rows: Sequence[Sequence[str]],
    header: Sequence[str] | None = None,
    delimiter: str = ",",
) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator="\n")
    if header is not None:
        writer.writerow(header)
    writer.writerows(rows)

    return buffer.getvalue().encode()


def partition_key(
    contract: TableContract, values: tuple[str, ...], file_name: str
) -> ObjectKey:
    relative = contract.layout.render(values) + file_name

    return ObjectKey(contract.location.bucket, contract.location.key_for(relative))


def table_ref_of(contract: TableContract) -> TableRef:
    return TableRef(contract.database, contract.name)


@dataclass(slots=True, eq=False)
class Lake:
    clock: ManualClock
    objects: InMemoryObjectStore
    catalog: InMemoryCatalog
    owned: OwnedCatalog
    state: InMemoryStateStore
    receipts: InMemoryReceiptStore
    archive: InMemoryArchive
    table_versions: InMemoryTableVersions
    sink: RecordingSink
    envelopes: EnvelopeFactory

    @classmethod
    def create(cls, start: datetime = NOW) -> Lake:
        clock = ManualClock(start)
        catalog = InMemoryCatalog()

        return cls(
            clock=clock,
            objects=InMemoryObjectStore(),
            catalog=catalog,
            owned=OwnedCatalog(catalog, DEPLOYMENT),
            state=InMemoryStateStore(),
            receipts=InMemoryReceiptStore(clock),
            archive=InMemoryArchive(ARCHIVE_LOCATION),
            table_versions=InMemoryTableVersions(clock),
            sink=RecordingSink(),
            envelopes=EnvelopeFactory(DEPLOYMENT, CRAWLIO_VERSION),
        )

    def put(self, key: ObjectKey, data: bytes) -> ObjectVersion:
        return self.objects.put(key, data)

    def put_in_partition(
        self,
        contract: TableContract,
        values: tuple[str, ...],
        file_name: str,
        data: bytes,
    ) -> ObjectVersion:
        return self.put(partition_key(contract, values, file_name), data)

    def created(
        self, version: ObjectVersion, correlation_id: str = CORRELATION_ID
    ) -> ObjectEvent:
        return ObjectEvent(
            ObjectEventKind.CREATED,
            version.key,
            version,
            self.clock.now(),
            correlation_id,
        )

    def removed(
        self, key: ObjectKey, correlation_id: str = CORRELATION_ID
    ) -> ObjectEvent:
        return self._without_version(ObjectEventKind.REMOVED, key, correlation_id)

    def expired(
        self, key: ObjectKey, correlation_id: str = CORRELATION_ID
    ) -> ObjectEvent:
        return self._without_version(
            ObjectEventKind.LIFECYCLE_EXPIRED, key, correlation_id
        )

    def create_table(
        self,
        contract: TableContract,
        schema: Schema = INVENTORY_SCHEMA,
        *,
        owner: str | None = DEPLOYMENT,
        parameters: Mapping[str, str] | None = None,
    ) -> CatalogTable:
        self.catalog.create_table(
            NewTable(
                ref=table_ref_of(contract),
                schema=schema,
                partition_keys=contract.layout.names,
                location=contract.location,
                storage_format=PARQUET_STORAGE_FORMAT,
                parameters=self._table_parameters(owner, parameters),
            )
        )

        return self._existing_table(contract)

    def table(self, contract: TableContract) -> CatalogTable | None:
        return self.catalog.get_table(table_ref_of(contract))

    def add_catalog_partition(
        self, contract: TableContract, values: PartitionValues
    ) -> None:
        location = S3Location(
            contract.location.bucket,
            contract.location.key_for(contract.layout.render(values)),
        )
        self.catalog.create_partitions(
            self._existing_table(contract), [CatalogPartition(values, location)]
        )

    def catalog_partition_values(self, contract: TableContract) -> set[PartitionValues]:
        partitions = self.catalog.list_partitions(self._existing_table(contract))

        return {partition.values for partition in partitions}

    def registry(self, *contracts: TableContract) -> ContractRegistry:
        return ContractRegistry(contracts)

    def _without_version(
        self, kind: ObjectEventKind, key: ObjectKey, correlation_id: str
    ) -> ObjectEvent:
        return ObjectEvent(kind, key, None, self.clock.now(), correlation_id)

    def _existing_table(self, contract: TableContract) -> CatalogTable:
        table = self.table(contract)
        assert table is not None, f"no catalog table for {contract.qualified_name}"

        return table

    @staticmethod
    def _table_parameters(
        owner: str | None, parameters: Mapping[str, str] | None
    ) -> dict[str, str]:
        owner_parameters = {} if owner is None else {OWNER_PARAMETER: owner}

        return {"classification": "parquet", **owner_parameters, **(parameters or {})}
