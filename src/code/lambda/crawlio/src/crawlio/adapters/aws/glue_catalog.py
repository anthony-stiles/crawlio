from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, TypedDict

from crawlio.adapters.aws.glue_catalog_scope import catalog_scope
from crawlio.adapters.aws.glue_table_input import GlueTableSnapshot
from crawlio.domain.catalog import (
    CatalogError,
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionIndex,
    PartitionValues,
    StorageFormat,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.ports.catalog import (
    CatalogConflict,
    PartitionBatchFailed,
    PartitionFailure,
    parameters_with_change_id,
    require_change_id,
)

if TYPE_CHECKING:
    from botocore.exceptions import ClientError
    from mypy_boto3_glue import GlueClient
    from mypy_boto3_glue.type_defs import (
        BatchGetPartitionResponseTypeDef,
        ColumnTypeDef,
        ColumnUnionTypeDef,
        GetPartitionsResponseTypeDef,
        PartitionErrorTypeDef,
        PartitionIndexTypeDef,
        PartitionInputTypeDef,
        PartitionTypeDef,
        SerDeInfoUnionTypeDef,
        StorageDescriptorOutputTypeDef,
        StorageDescriptorTypeDef,
        StorageDescriptorUnionTypeDef,
        TableInputTypeDef,
        TableTypeDef,
    )

EXTERNAL_TABLE = "EXTERNAL_TABLE"
PARTITION_KEY_TYPE = "string"
PARTITIONS_PER_LOOKUP = 100
PARTITIONS_PER_CREATION = 100
PARTITIONS_PER_DELETION = 25
CREATION_ATTEMPTS_PER_CHUNK = 3
UNPROCESSED_RETRIES = 3
LOOKUP_ATTEMPTS = 1 + UNPROCESSED_RETRIES
ALREADY_EXISTS_CODE = "AlreadyExistsException"
NOT_FOUND_CODE = "EntityNotFoundException"
UNPROCESSED_KEYS_CODE = "UnprocessedKeys"


class PartitionIndexRequest(TypedDict, total=False):
    PartitionIndexes: list[PartitionIndexTypeDef]


class VersionGuard(TypedDict, total=False):
    VersionId: str


class GlueCatalogError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PartitionLookup:
    found: Mapping[PartitionValues, CatalogPartition]
    unprocessed: tuple[PartitionValues, ...]

    def is_confirmed_missing(self, values: PartitionValues) -> bool:
        return values not in self.found and values not in self.unprocessed


def storage_location(
    subject: str, descriptor: StorageDescriptorOutputTypeDef
) -> S3Location:
    uri = descriptor.get("Location", "")
    try:
        return S3Location.parse(uri)
    except ValueError as error:
        raise CatalogError(
            f"{subject} has no s3 storage location, found {uri!r}"
        ) from error


def schema_of(descriptor: StorageDescriptorOutputTypeDef) -> Schema:
    return Schema(
        tuple(
            Column.of(column["Name"], column["Type"], column.get("Comment"))
            for column in descriptor.get("Columns", ())
        )
    )


def storage_format_of(descriptor: StorageDescriptorUnionTypeDef) -> StorageFormat:
    serde: SerDeInfoUnionTypeDef = descriptor.get("SerdeInfo") or {}

    return StorageFormat(
        descriptor.get("InputFormat", ""),
        descriptor.get("OutputFormat", ""),
        serde.get("SerializationLibrary", ""),
        serde.get("Parameters", {}),
    )


def catalog_table_of(ref: TableRef, table: TableTypeDef) -> CatalogTable:
    descriptor = table.get("StorageDescriptor", {})

    return CatalogTable(
        ref,
        schema_of(descriptor),
        tuple(key["Name"] for key in table.get("PartitionKeys", ())),
        storage_location(f"table {ref.qualified_name}", descriptor),
        storage_format_of(descriptor),
        table.get("Parameters", {}),
        table.get("VersionId"),
        GlueTableSnapshot.from_table(table).text,
    )


def catalog_partition_of(
    ref: TableRef, partition: PartitionTypeDef
) -> CatalogPartition:
    values = tuple(partition["Values"])
    subject = f"partition {values} of table {ref.qualified_name}"

    descriptor = partition.get("StorageDescriptor", {})

    return CatalogPartition(values, storage_location(subject, descriptor))


def glue_column(column: Column, comment: str | None) -> ColumnTypeDef:
    glue: ColumnTypeDef = {"Name": column.name, "Type": column.type.render()}
    if comment is not None:
        glue["Comment"] = comment

    return glue


def retained_column(
    column: Column, earlier: ColumnUnionTypeDef | None
) -> ColumnTypeDef:
    if earlier is None:
        return glue_column(column, column.comment)
    glue = glue_column(column, preferred_comment(column, earlier))
    if "Parameters" in earlier:
        glue["Parameters"] = dict(earlier["Parameters"])

    return glue


def preferred_comment(column: Column, earlier: ColumnUnionTypeDef) -> str | None:
    if column.comment is not None:
        return column.comment

    return earlier.get("Comment")


def replaced_columns(
    schema: Schema, earlier_columns: Sequence[ColumnUnionTypeDef]
) -> list[ColumnTypeDef]:
    earlier_by_name = {column["Name"].lower(): column for column in earlier_columns}

    return [
        retained_column(column, earlier_by_name.get(column.name))
        for column in schema.columns
    ]


def new_storage_descriptor(table: NewTable) -> StorageDescriptorTypeDef:
    storage_format = table.storage_format

    return {
        "Columns": [
            glue_column(column, column.comment) for column in table.schema.columns
        ],
        "Location": table.location.uri,
        "InputFormat": storage_format.input_format,
        "OutputFormat": storage_format.output_format,
        "SerdeInfo": {
            "SerializationLibrary": storage_format.serde_library,
            "Parameters": dict(storage_format.serde_parameters),
        },
    }


def partition_index_of(index: PartitionIndex) -> PartitionIndexTypeDef:
    return {"Keys": list(index.keys), "IndexName": index.name}


def partition_index_request_of(table: NewTable) -> PartitionIndexRequest:
    if table.partition_index is None:
        return {}

    return {"PartitionIndexes": [partition_index_of(table.partition_index)]}


def version_guard_of(table: CatalogTable) -> VersionGuard:
    if table.version_id is None:
        return {}

    return {"VersionId": table.version_id}


def new_table_input(table: NewTable, change_id: str | None) -> TableInputTypeDef:
    return {
        "Name": table.ref.name,
        "TableType": EXTERNAL_TABLE,
        "Parameters": dict(parameters_with_change_id(table.parameters, change_id)),
        "PartitionKeys": [
            {"Name": key, "Type": PARTITION_KEY_TYPE} for key in table.partition_keys
        ],
        "StorageDescriptor": new_storage_descriptor(table),
    }


def with_change_id(
    table_input: TableInputTypeDef, change_id: str | None
) -> TableInputTypeDef:
    if change_id is None:
        return table_input
    parameters = parameters_with_change_id(table_input.get("Parameters", {}), change_id)

    return {**table_input, "Parameters": dict(parameters)}


def with_serde_parameters(
    descriptor: StorageDescriptorTypeDef, schema: Schema
) -> StorageDescriptorTypeDef:
    serde_info = descriptor.get("SerdeInfo")
    if serde_info is None:
        return descriptor
    derived = storage_format_of(descriptor).for_schema(schema).serde_parameters
    if derived == serde_info.get("Parameters", {}):
        return descriptor

    return {**descriptor, "SerdeInfo": {**serde_info, "Parameters": dict(derived)}}


def with_schema(table_input: TableInputTypeDef, schema: Schema) -> TableInputTypeDef:
    descriptor = table_input["StorageDescriptor"]
    columns = replaced_columns(schema, descriptor.get("Columns", ()))
    replaced = with_serde_parameters({**descriptor, "Columns": columns}, schema)

    return {**table_input, "StorageDescriptor": replaced}


def partition_input_of(
    descriptor: StorageDescriptorUnionTypeDef, partition: CatalogPartition
) -> PartitionInputTypeDef:
    return {
        "Values": list(partition.values),
        "StorageDescriptor": {
            **deepcopy(descriptor),
            "Location": partition.location.uri,
        },
    }


def partition_failure_of(error: PartitionErrorTypeDef) -> PartitionFailure:
    detail = error.get("ErrorDetail", {})

    return PartitionFailure(
        tuple(error.get("PartitionValues", ())),
        detail.get("ErrorCode", ""),
        detail.get("ErrorMessage", ""),
    )


def failures_excluding(
    errors: Sequence[PartitionErrorTypeDef], ignored_code: str
) -> list[PartitionFailure]:
    failures = [partition_failure_of(error) for error in errors]

    return [failure for failure in failures if failure.error_code != ignored_code]


def values_of(item: PartitionInputTypeDef) -> PartitionValues:
    return tuple(item["Values"])


def error_message_of(error: ClientError) -> str:
    return error.response["Error"].get("Message", "")


def already_exists_failure_of(
    item: PartitionInputTypeDef, message: str
) -> PartitionFailure:
    return PartitionFailure(values_of(item), ALREADY_EXISTS_CODE, message)


def unprocessed_values_of(
    response: BatchGetPartitionResponseTypeDef,
) -> tuple[PartitionValues, ...]:
    return tuple(tuple(key["Values"]) for key in response.get("UnprocessedKeys", ()))


def describe_unprocessed(ref: TableRef, values: Sequence[PartitionValues]) -> str:
    return (
        f"partitions of table {ref.qualified_name} are still unprocessed "
        f"after {UNPROCESSED_RETRIES} retries: {list(values)}"
    )


def unprocessed_failures_of(
    ref: TableRef, lookup: PartitionLookup
) -> list[PartitionFailure]:
    return [
        PartitionFailure(
            values, UNPROCESSED_KEYS_CODE, describe_unprocessed(ref, [values])
        )
        for values in lookup.unprocessed
    ]


def confirmed_missing(
    inputs: tuple[PartitionInputTypeDef, ...], lookup: PartitionLookup
) -> tuple[PartitionInputTypeDef, ...]:
    return tuple(
        item for item in inputs if lookup.is_confirmed_missing(values_of(item))
    )


def in_request_order(
    inputs: Sequence[PartitionInputTypeDef], failures: Sequence[PartitionFailure]
) -> list[PartitionFailure]:
    positions = {values_of(item): position for position, item in enumerate(inputs)}

    return sorted(
        failures, key=lambda failure: positions.get(failure.values, len(positions))
    )


class GlueCatalog:
    def __init__(self, client: GlueClient, catalog_id: str | None = None) -> None:
        self._client = client
        self._exceptions = client.exceptions
        self._stale_table_errors = (
            self._exceptions.ConcurrentModificationException,
            self._exceptions.EntityNotFoundException,
        )
        self._scope = catalog_scope(catalog_id)

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        try:
            response = self._client.get_table(
                DatabaseName=ref.database, Name=ref.name, **self._scope
            )
        except self._exceptions.EntityNotFoundException:
            return None

        return catalog_table_of(ref, response["Table"])

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        require_change_id(change_id)
        try:
            self._client.create_table(
                DatabaseName=table.ref.database,
                TableInput=new_table_input(table, change_id),
                **partition_index_request_of(table),
                **self._scope,
            )
        except self._exceptions.AlreadyExistsException as error:
            raise CatalogConflict(table.ref) from error

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        require_change_id(change_id)
        snapshot = GlueTableSnapshot.parse(table.snapshot)
        table_input = snapshot.valid_table_input(table.ref.name)
        self._update_table(
            table, with_change_id(with_schema(table_input, schema), change_id)
        )

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        require_change_id(change_id)
        table_input = GlueTableSnapshot.parse(snapshot).valid_table_input(
            table.ref.name
        )
        self._update_table(table, with_change_id(table_input, change_id))

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        found: dict[PartitionValues, CatalogPartition] = {}
        try:
            for chunk in batched(
                dict.fromkeys(values), PARTITIONS_PER_LOOKUP, strict=False
            ):
                found.update(self._complete_look_up(table.ref, chunk))
        except self._exceptions.EntityNotFoundException:
            return {}

        return found

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        for page in self._partition_pages(table.ref):
            for partition in page["Partitions"]:
                yield catalog_partition_of(table.ref, partition)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        snapshot = GlueTableSnapshot.parse(table.snapshot)
        descriptor = snapshot.table_input()["StorageDescriptor"]
        inputs = [partition_input_of(descriptor, partition) for partition in partitions]
        failures = [
            failure
            for chunk in batched(inputs, PARTITIONS_PER_CREATION, strict=False)
            for failure in self._create_chunk(table.ref, chunk)
        ]
        if failures:
            raise PartitionBatchFailed(table.ref, tuple(failures))

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        failures = self._deletion_failures(table.ref, values)
        if failures:
            raise PartitionBatchFailed(table.ref, tuple(failures))

    def _update_table(
        self, table: CatalogTable, table_input: TableInputTypeDef
    ) -> None:
        try:
            self._client.update_table(
                DatabaseName=table.ref.database,
                TableInput=table_input,
                SkipArchive=True,
                **version_guard_of(table),
                **self._scope,
            )
        except self._stale_table_errors as error:
            raise CatalogConflict(table.ref) from error

    def _complete_look_up(
        self, ref: TableRef, chunk: tuple[PartitionValues, ...]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        lookup = self._look_up_chunk(ref, chunk)
        if lookup.unprocessed:
            raise GlueCatalogError(describe_unprocessed(ref, lookup.unprocessed))

        return lookup.found

    def _look_up_chunk(
        self, ref: TableRef, chunk: tuple[PartitionValues, ...]
    ) -> PartitionLookup:
        found: dict[PartitionValues, CatalogPartition] = {}
        unprocessed = chunk
        for _ in range(LOOKUP_ATTEMPTS):
            response = self._batch_get(ref, unprocessed)
            for partition in response.get("Partitions", ()):
                found[tuple(partition["Values"])] = catalog_partition_of(ref, partition)
            unprocessed = unprocessed_values_of(response)
            if not unprocessed:
                break

        return PartitionLookup(found, unprocessed)

    def _batch_get(
        self, ref: TableRef, values: tuple[PartitionValues, ...]
    ) -> BatchGetPartitionResponseTypeDef:
        return self._client.batch_get_partition(
            DatabaseName=ref.database,
            TableName=ref.name,
            PartitionsToGet=[{"Values": list(entry)} for entry in values],
            **self._scope,
        )

    def _partition_pages(self, ref: TableRef) -> Iterator[GetPartitionsResponseTypeDef]:
        paginator = self._client.get_paginator("get_partitions")
        try:
            yield from paginator.paginate(
                DatabaseName=ref.database,
                TableName=ref.name,
                ExcludeColumnSchema=True,
                **self._scope,
            )
        except self._exceptions.EntityNotFoundException:
            return

    def _create_chunk(
        self, ref: TableRef, inputs: tuple[PartitionInputTypeDef, ...]
    ) -> list[PartitionFailure]:
        return in_request_order(inputs, self._create_until_settled(ref, inputs))

    def _create_until_settled(
        self, ref: TableRef, inputs: tuple[PartitionInputTypeDef, ...]
    ) -> list[PartitionFailure]:
        pending = inputs
        unresolved: list[PartitionFailure] = []
        rejection = ""
        for _ in range(CREATION_ATTEMPTS_PER_CHUNK):
            try:
                return [*self._create_pending(ref, pending), *unresolved]
            except self._exceptions.AlreadyExistsException as error:
                rejection = error_message_of(error)
            lookup = self._look_up_existing(ref, pending)
            unresolved += unprocessed_failures_of(ref, lookup)
            pending = confirmed_missing(pending, lookup)
            if not pending:
                return unresolved

        return [
            *(already_exists_failure_of(item, rejection) for item in pending),
            *unresolved,
        ]

    def _create_pending(
        self, ref: TableRef, inputs: tuple[PartitionInputTypeDef, ...]
    ) -> list[PartitionFailure]:
        try:
            response = self._client.batch_create_partition(
                DatabaseName=ref.database,
                TableName=ref.name,
                PartitionInputList=list(inputs),
                **self._scope,
            )
        except self._exceptions.EntityNotFoundException as error:
            raise CatalogConflict(ref) from error

        return failures_excluding(response.get("Errors", ()), ALREADY_EXISTS_CODE)

    def _look_up_existing(
        self, ref: TableRef, inputs: tuple[PartitionInputTypeDef, ...]
    ) -> PartitionLookup:
        try:
            return self._look_up_chunk(ref, tuple(values_of(item) for item in inputs))
        except self._exceptions.EntityNotFoundException as error:
            raise CatalogConflict(ref) from error

    def _deletion_failures(
        self, ref: TableRef, values: Sequence[PartitionValues]
    ) -> list[PartitionFailure]:
        failures: list[PartitionFailure] = []
        for chunk in batched(
            dict.fromkeys(values), PARTITIONS_PER_DELETION, strict=False
        ):
            try:
                response = self._client.batch_delete_partition(
                    DatabaseName=ref.database,
                    TableName=ref.name,
                    PartitionsToDelete=[{"Values": list(entry)} for entry in chunk],
                    **self._scope,
                )
            except self._exceptions.EntityNotFoundException:
                return []
            failures += failures_excluding(response.get("Errors", ()), NOT_FOUND_CODE)

        return failures
