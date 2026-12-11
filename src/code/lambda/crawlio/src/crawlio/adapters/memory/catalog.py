from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TypedDict

from pydantic import TypeAdapter, ValidationError

from crawlio.domain.catalog import (
    CatalogError,
    CatalogPartition,
    CatalogTable,
    CorruptSnapshot,
    NewTable,
    PartitionIndex,
    PartitionValues,
    StorageFormat,
    require_partition_keys_fit,
)
from crawlio.domain.hive_types import HiveTypeError
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location, S3LocationError
from crawlio.domain.schema import Column, Schema, SchemaError
from crawlio.ports.catalog import (
    CatalogConflict,
    PartitionBatchFailed,
    PartitionFailure,
    parameters_with_change_id,
    require_change_id,
)

FIRST_VERSION = 1
DEFAULT_PARTITION_ERROR_CODE = "InternalServiceException"
UNUSABLE_SNAPSHOT_ERRORS = (ValidationError, SchemaError, HiveTypeError, CatalogError)


class ColumnDocument(TypedDict):
    name: str
    type: str
    comment: str | None


class StorageFormatDocument(TypedDict):
    input_format: str
    output_format: str
    serde_library: str
    serde_parameters: dict[str, str]


class SnapshotDocument(TypedDict):
    columns: list[ColumnDocument]
    partition_keys: list[str]
    location: str
    storage_format: StorageFormatDocument
    parameters: dict[str, str]


SNAPSHOT_DOCUMENT = TypeAdapter(SnapshotDocument)


def column_document(column: Column) -> ColumnDocument:
    return {
        "name": column.name,
        "type": column.type.render(),
        "comment": column.comment,
    }


def column_of(document: ColumnDocument) -> Column:
    return Column.of(document["name"], document["type"], document["comment"])


def location_of(uri: str) -> S3Location:
    try:
        return S3Location.parse(uri)
    except S3LocationError as error:
        raise CatalogError("location is not an s3 uri") from error


def storage_format_document(storage_format: StorageFormat) -> StorageFormatDocument:
    return {
        "input_format": storage_format.input_format,
        "output_format": storage_format.output_format,
        "serde_library": storage_format.serde_library,
        "serde_parameters": dict(storage_format.serde_parameters),
    }


def storage_format_of(document: StorageFormatDocument) -> StorageFormat:
    return StorageFormat(
        document["input_format"],
        document["output_format"],
        document["serde_library"],
        document["serde_parameters"],
    )


@dataclass(frozen=True, slots=True)
class TableDefinition:
    schema: Schema
    partition_keys: tuple[str, ...]
    location: S3Location
    storage_format: StorageFormat
    parameters: Mapping[str, str] = field(hash=False)

    @classmethod
    def of(cls, table: NewTable) -> TableDefinition:
        return cls(
            table.schema,
            table.partition_keys,
            table.location,
            table.storage_format,
            table.parameters,
        )

    @classmethod
    def from_snapshot(cls, snapshot: str) -> TableDefinition:
        try:
            document = SNAPSHOT_DOCUMENT.validate_json(snapshot, strict=True)
            return cls._from_document(document)
        except UNUSABLE_SNAPSHOT_ERRORS as error:
            raise CorruptSnapshot(
                "snapshot is not a usable table definition"
            ) from error

    @classmethod
    def _from_document(cls, document: SnapshotDocument) -> TableDefinition:
        schema = Schema(tuple(column_of(column) for column in document["columns"]))
        partition_keys = tuple(document["partition_keys"])
        require_partition_keys_fit(schema, partition_keys)

        return cls(
            schema,
            partition_keys,
            location_of(document["location"]),
            storage_format_of(document["storage_format"]),
            document["parameters"],
        )

    def to_snapshot(self) -> str:
        document: SnapshotDocument = {
            "columns": [column_document(column) for column in self.schema.columns],
            "partition_keys": list(self.partition_keys),
            "location": self.location.uri,
            "storage_format": storage_format_document(self.storage_format),
            "parameters": dict(self.parameters),
        }

        return json.dumps(document, sort_keys=True)

    def stamped(self, change_id: str | None) -> TableDefinition:
        return replace(
            self, parameters=parameters_with_change_id(self.parameters, change_id)
        )


@dataclass(frozen=True, slots=True)
class StoredTable:
    ref: TableRef
    definition: TableDefinition
    version: int

    @property
    def version_id(self) -> str:
        return str(self.version)

    def revised(self, definition: TableDefinition) -> StoredTable:
        return StoredTable(self.ref, definition, self.version + 1)

    def as_catalog_table(self) -> CatalogTable:
        return CatalogTable(
            self.ref,
            self.definition.schema,
            self.definition.partition_keys,
            self.definition.location,
            self.definition.storage_format,
            self.definition.parameters,
            self.version_id,
            self.definition.to_snapshot(),
        )


@dataclass(frozen=True, slots=True)
class PartitionDescriptor:
    schema: Schema
    storage_format: StorageFormat
    location: S3Location

    def as_catalog_partition(self, values: PartitionValues) -> CatalogPartition:
        return CatalogPartition(values, self.location)


DescribedPartitions = dict[PartitionValues, PartitionDescriptor]


class InMemoryCatalog:
    def __init__(self) -> None:
        self._tables: dict[TableRef, StoredTable] = {}
        self._partitions: dict[TableRef, DescribedPartitions] = {}
        self._partition_indexes: dict[TableRef, list[PartitionIndex]] = {}
        self._is_conflict_pending = False
        self._failing_partitions: dict[PartitionValues, PartitionFailure] = {}

    def fail_next_update_with_conflict(self) -> None:
        self._is_conflict_pending = True

    def fail_next_partition_write(
        self,
        values: PartitionValues,
        error_code: str = DEFAULT_PARTITION_ERROR_CODE,
    ) -> None:
        message = f"simulated {error_code} while writing partition {values}"
        self._failing_partitions = {
            values: PartitionFailure(values, error_code, message)
        }

    def partition_indexes(self, ref: TableRef) -> tuple[PartitionIndex, ...]:
        return tuple(self._partition_indexes.get(ref, ()))

    def partition_descriptor(
        self, ref: TableRef, values: PartitionValues
    ) -> PartitionDescriptor:
        return self._partitions[ref][values]

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        stored = self._tables.get(ref)
        if stored is None:
            return None

        return stored.as_catalog_table()

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        require_change_id(change_id)
        if table.ref in self._tables:
            raise CatalogConflict(table.ref)
        self._tables[table.ref] = StoredTable(
            table.ref, TableDefinition.of(table).stamped(change_id), FIRST_VERSION
        )
        self._record_partition_index(table)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        require_change_id(change_id)
        self._raise_requested_conflict(table.ref)
        stored = self._current_stored(table)
        self._tables[table.ref] = stored.revised(
            replace(
                stored.definition,
                schema=schema,
                storage_format=stored.definition.storage_format.for_schema(schema),
            ).stamped(change_id)
        )

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        require_change_id(change_id)
        self._raise_requested_conflict(table.ref)
        stored = self._current_stored(table)
        self._tables[table.ref] = stored.revised(
            TableDefinition.from_snapshot(snapshot).stamped(change_id)
        )

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        stored = self._partitions.get(table.ref, {})

        return {
            partition_values: stored[partition_values].as_catalog_partition(
                partition_values
            )
            for partition_values in values
            if partition_values in stored
        }

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        stored = tuple(self._partitions.get(table.ref, {}).items())
        for partition_values, descriptor in stored:
            yield descriptor.as_catalog_partition(partition_values)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._require_table(table.ref)
        failing = self._take_failing_partitions()
        stored = self._partitions.setdefault(table.ref, {})
        for partition in partitions:
            if partition.values not in failing and partition.values not in stored:
                stored[partition.values] = PartitionDescriptor(
                    table.schema, table.storage_format, partition.location
                )
        self._raise_failures(
            table.ref, [partition.values for partition in partitions], failing
        )

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        failing = self._take_failing_partitions()
        stored = self._partitions.get(table.ref, {})
        for partition_values in values:
            if partition_values not in failing:
                stored.pop(partition_values, None)
        self._raise_failures(table.ref, values, failing)

    def _take_failing_partitions(self) -> dict[PartitionValues, PartitionFailure]:
        failing = self._failing_partitions
        self._failing_partitions = {}

        return failing

    @staticmethod
    def _raise_failures(
        ref: TableRef,
        requested: Sequence[PartitionValues],
        failing: dict[PartitionValues, PartitionFailure],
    ) -> None:
        failures = tuple(failing[values] for values in requested if values in failing)
        if failures:
            raise PartitionBatchFailed(ref, failures)

    def _record_partition_index(self, table: NewTable) -> None:
        if table.partition_index is None:
            return
        self._partition_indexes.setdefault(table.ref, []).append(table.partition_index)

    def _require_table(self, ref: TableRef) -> None:
        if ref not in self._tables:
            raise CatalogConflict(ref)

    def _current_stored(self, table: CatalogTable) -> StoredTable:
        self._require_table(table.ref)
        stored = self._tables[table.ref]
        if stored.version_id != table.version_id:
            raise CatalogConflict(table.ref)

        return stored

    def _raise_requested_conflict(self, ref: TableRef) -> None:
        if not self._is_conflict_pending:
            return
        self._is_conflict_pending = False
        raise CatalogConflict(ref)
