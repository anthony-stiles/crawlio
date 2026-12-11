from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    CatalogPartition,
    CatalogTable,
    StorageFormat,
)
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ObjectReceipts, RunRecord
from crawlio.ports.catalog import Catalog
from crawlio.ports.receipt_store import ReceiptStore
from crawlio.ports.state_store import StateStore

from .e2e_observation import PublishedEnvelope

TextPairs = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class StorageSnapshot:
    input_format: str
    output_format: str
    serde_library: str
    serde_parameters: TextPairs


@dataclass(frozen=True, slots=True)
class PartitionSnapshot:
    values: tuple[str, ...]
    location: str
    schema: Schema
    storage: StorageSnapshot


@dataclass(frozen=True, slots=True)
class TableSnapshot:
    table: str
    schema: Schema
    partition_keys: tuple[str, ...]
    location: str
    storage: StorageSnapshot
    parameters: TextPairs
    partitions: tuple[PartitionSnapshot, ...]


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    tables: tuple[TableSnapshot, ...]

    def table(self, name: str) -> TableSnapshot:
        [matching] = [table for table in self.tables if table.table == name]

        return matching

    def partition_values(self, name: str) -> tuple[tuple[str, ...], ...]:
        return tuple(partition.values for partition in self.table(name).partitions)


def text_pairs(mapping: Mapping[str, str]) -> TextPairs:
    return tuple(sorted(mapping.items()))


def content_parameters(table: CatalogTable) -> TextPairs:
    return text_pairs(
        {
            key: value
            for key, value in table.parameters.items()
            if key != CHANGE_ID_PARAMETER
        }
    )


def storage_snapshot(storage: StorageFormat) -> StorageSnapshot:
    return StorageSnapshot(
        input_format=storage.input_format,
        output_format=storage.output_format,
        serde_library=storage.serde_library,
        serde_parameters=text_pairs(storage.serde_parameters),
    )


def partition_snapshot(
    catalog: InMemoryCatalog, table: CatalogTable, partition: CatalogPartition
) -> PartitionSnapshot:
    descriptor = catalog.partition_descriptor(table.ref, partition.values)

    return PartitionSnapshot(
        values=tuple(partition.values),
        location=partition.location.uri,
        schema=descriptor.schema,
        storage=storage_snapshot(descriptor.storage_format),
    )


def table_snapshot(catalog: InMemoryCatalog, table: CatalogTable) -> TableSnapshot:
    partitions = sorted(
        (
            partition_snapshot(catalog, table, item)
            for item in catalog.list_partitions(table)
        ),
        key=lambda partition: partition.values,
    )

    return TableSnapshot(
        table=table.ref.qualified_name,
        schema=table.schema,
        partition_keys=table.partition_keys,
        location=table.location.uri,
        storage=storage_snapshot(table.storage_format),
        parameters=content_parameters(table),
        partitions=tuple(partitions),
    )


def catalog_snapshot(
    catalog: InMemoryCatalog, refs: Iterable[TableRef]
) -> CatalogSnapshot:
    described = (catalog.get_table(ref) for ref in refs)

    return CatalogSnapshot(
        tuple(
            table_snapshot(catalog, table) for table in described if table is not None
        )
    )


def table_version_count(catalog: Catalog, ref: TableRef) -> int:
    table = catalog.get_table(ref)

    return 0 if table is None or table.version_id is None else int(table.version_id)


def announces(envelope: Envelope, key: ObjectKey) -> bool:
    if envelope.type is not EventType.PARTITION_AVAILABLE:
        return False
    objects = envelope.detail["objects"]
    assert isinstance(objects, list)

    return any(item["key"] == key.key for item in objects)


def partition_available_ids_for(
    published: Iterable[PublishedEnvelope], key: ObjectKey
) -> tuple[str, ...]:
    return tuple(dict.fromkeys(partition_available_publications_for(published, key)))


def partition_available_publications_for(
    published: Iterable[PublishedEnvelope], key: ObjectKey
) -> tuple[str, ...]:
    return tuple(
        entry.envelope.id for entry in published if announces(entry.envelope, key)
    )


def receipts_for(receipts: ReceiptStore, key: ObjectKey) -> ObjectReceipts:
    return receipts.receipts_for_object(key)


def change_records(state: StateStore, ref: TableRef) -> tuple[ChangeRecord, ...]:
    return tuple(state.changes(ref))


def run_record(state: StateStore, run_id: str) -> RunRecord | None:
    return state.find_run(run_id)
