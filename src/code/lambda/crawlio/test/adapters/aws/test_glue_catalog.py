import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from itertools import accumulate, batched, pairwise

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from crawlio.adapters.aws.glue_catalog import GlueCatalog, GlueCatalogError
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    OPENX_JSON_SERDE,
    OPENX_PATHS_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
    CorruptSnapshot,
    PartitionIndex,
    PartitionValues,
    StorageFormat,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.ports.catalog import (
    Catalog,
    CatalogConflict,
    PartitionBatchFailed,
    PartitionFailure,
)
from moto import mock_aws
from mypy_boto3_glue import GlueClient
from mypy_boto3_glue.type_defs import (
    BatchCreatePartitionRequestTypeDef,
    BatchCreatePartitionResponseTypeDef,
    BatchDeletePartitionRequestTypeDef,
    BatchDeletePartitionResponseTypeDef,
    ColumnTypeDef,
    PartitionErrorTypeDef,
    StorageDescriptorTypeDef,
    TableInputTypeDef,
)

from ...contracts.catalog_contract import (
    BUCKET,
    DECEMBER,
    ID_COMMENT,
    INVENTORY,
    NOVEMBER,
    OCTOBER,
    PARQUET_FORMAT,
    PARTITION_KEYS,
    RATES,
    SCHEMA,
    SCHEMA_WITH_QUANTITY,
    TABLE_PARAMETERS,
    TABLE_WRITES,
    CatalogContract,
    PartitionDescriptor,
    TableDefinition,
    TableWrite,
    existing_table,
    new_table,
    partition,
    partitions_numbered,
    table_location,
)

JsonObject = dict[str, object]
CatalogOperation = Callable[[GlueCatalog], None]

DATABASE = INVENTORY.database
CATALOG_ID = "123456789012"
VERSION_ID = "7"
CUSTOMERS = TableRef(DATABASE, "customers")
TABLE_URI = table_location(INVENTORY).uri
GLUE_MANAGED_MEMBERS = (
    "DatabaseName",
    "CreateTime",
    "UpdateTime",
    "CatalogId",
    "VersionId",
)
PARTITIONS_PER_LOOKUP_CALL = 100
PARTITIONS_PER_CREATE_CALL = 100
PARTITIONS_PER_DELETE_CALL = 25
PARTITIONS_FOR_THREE_CREATE_CALLS = 250
PARTITIONS_FOR_THREE_DELETE_CALLS = 60
PARTITIONS_FOR_TWO_DELETE_CALLS = 26
UNPROCESSED_RETRIES = 3
FOUND_PARTITION: PartitionValues = ("alpha", "one")
STUCK_PARTITION: PartitionValues = ("beta", "two")
YEAR_MONTH_INDEX = PartitionIndex("by_year_month", PARTITION_KEYS)
STALE_VERSION_REASON = (
    "moto 5.2 ignores UpdateTable VersionId; covered by TestGlueCatalogVersionGuard"
)
STAMPED_FENCE_REASON = (
    "moto 5.2 ignores UpdateTable VersionId; covered by "
    "TestGlueCatalogStampedConflicts and TestGlueCatalogStampOnMoto"
)
CHANGE_ID = "a1" * 32
LATER_CHANGE_ID = "b2" * 32
EXTERNAL_CHANGE_ID = "c3" * 32
PADDED_CHANGE_ID = f"  {CHANGE_ID} "
LOOKALIKE_PARAMETERS = {
    "crawlio.changeid": "lowercase",
    "Crawlio.changeId": "capitalized",
    "crawlio.change_id": "underscored",
}
BLANK_CHANGE_IDS = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("\t\n", id="tab-and-newline"),
]
NO_CHANGE_ID_ARGUMENTS = [
    pytest.param({}, id="omitted"),
    pytest.param({"change_id": None}, id="none"),
]
UNCOMMENTED_SCHEMA_WITH_QUANTITY = Schema(
    (
        Column.of("id", "string"),
        Column.of("price", "decimal(10,2)"),
        Column.of("tags", "array<string>"),
        Column.of("quantity", "bigint"),
    )
)
TEXT_INPUT_FORMAT = "org.apache.hadoop.mapred.TextInputFormat"
TEXT_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"
OPEN_CSV_SERDE = "org.apache.hadoop.hive.serde2.OpenCSVSerde"
PATHS_WITH_QUANTITY = "id,price,tags,quantity"
STALE_PATHS = "id,legacy"
OPENX_SERDE_PARAMETERS = {"ignore.malformed.json": "true", "case.insensitive": "false"}
OPENX_WRITTEN_PARAMETERS = {
    **OPENX_SERDE_PARAMETERS,
    OPENX_PATHS_PARAMETER: PATHS_WITH_QUANTITY,
}
STALE_OPENX_PARAMETERS = {**OPENX_SERDE_PARAMETERS, OPENX_PATHS_PARAMETER: STALE_PATHS}
PARQUET_SERDE_PARAMETERS = {"serialization.format": "1", "unknown.parameter": "kept"}
CSV_SERDE_PARAMETERS = {"separatorChar": ",", OPENX_PATHS_PARAMETER: "left,alone"}
SERDE_CASES = [
    pytest.param(
        OPENX_JSON_SERDE,
        OPENX_SERDE_PARAMETERS,
        OPENX_WRITTEN_PARAMETERS,
        id="openx-without-paths",
    ),
    pytest.param(
        OPENX_JSON_SERDE,
        STALE_OPENX_PARAMETERS,
        OPENX_WRITTEN_PARAMETERS,
        id="openx-with-stale-paths",
    ),
    pytest.param(
        PARQUET_FORMAT.serde_library,
        PARQUET_SERDE_PARAMETERS,
        PARQUET_SERDE_PARAMETERS,
        id="parquet",
    ),
    pytest.param(
        OPEN_CSV_SERDE,
        CSV_SERDE_PARAMETERS,
        CSV_SERDE_PARAMETERS,
        id="other-serde-with-a-paths-parameter",
    ),
]
SCHEMA_ORDERS = [
    pytest.param(SCHEMA_WITH_QUANTITY, PATHS_WITH_QUANTITY, id="appended-column"),
    pytest.param(
        Schema(tuple(reversed(SCHEMA_WITH_QUANTITY.columns))),
        "quantity,tags,price,id",
        id="reversed-columns",
    ),
]
INJECTED_ERROR_CODE = "InternalServiceException"
ALREADY_EXISTS_CODE = "AlreadyExistsException"
UNPROCESSED_KEYS_CODE = "UnprocessedKeys"
COLUMN_PARAMETERS = {"example.origin": "source-system", "example.reviewed": "true"}
PRICE_COLUMN_PARAMETERS = {"example.unit": "currency"}
LEGACY_COLUMN_PARAMETERS = {"example.retired": "true"}
CREATION_ATTEMPTS_PER_CHUNK = 3
CREATION_OPERATION = "BatchCreatePartition"
DELETION_OPERATION = "BatchDeletePartition"
NO_ERRORS: JsonObject = {"Errors": []}
TABLE_STORAGE_WITHOUT_AN_S3_LOCATION = [
    pytest.param({}, id="descriptor-without-a-location"),
    pytest.param({"Location": "hdfs://namenode/inventory/"}, id="non-s3-location"),
]
PARTITION_STORAGE_WITHOUT_AN_S3_LOCATION = [
    pytest.param({}, id="no-storage-descriptor"),
    pytest.param({"StorageDescriptor": {}}, id="descriptor-without-a-location"),
]
SNAPSHOT_STORAGE_WITHOUT_A_USABLE_S3_LOCATION = [
    pytest.param({}, id="missing-location"),
    pytest.param({"Location": "hdfs://namenode/inventory/"}, id="non-s3-location"),
    pytest.param({"Location": 5}, id="non-text-location"),
]
ONE_HUNDRED_PER_CALL_SIZES = [
    pytest.param((100,), id="exactly-one-hundred"),
    pytest.param((100, 1), id="one-hundred-and-one"),
]
TWENTY_FIVE_PER_CALL_SIZES = [
    pytest.param((25,), id="exactly-twenty-five"),
    pytest.param((25, 1), id="twenty-six"),
]


def glue_column(name: str, type_text: str, comment: str | None = None) -> ColumnTypeDef:
    column: ColumnTypeDef = {"Name": name, "Type": type_text}
    if comment is not None:
        column["Comment"] = comment

    return column


def with_parameters(
    column: ColumnTypeDef, parameters: Mapping[str, str]
) -> ColumnTypeDef:
    return {**column, "Parameters": dict(parameters)}


def stamped(
    members: TableInputTypeDef, change_id: str = CHANGE_ID
) -> TableInputTypeDef:
    return {
        **members,
        "Parameters": {**members.get("Parameters", {}), CHANGE_ID_PARAMETER: change_id},
    }


def without_parameters(members: TableInputTypeDef) -> TableInputTypeDef:
    unparameterized = members.copy()
    del unparameterized["Parameters"]

    return unparameterized


INVENTORY_COLUMNS = [
    glue_column("id", "string", ID_COMMENT),
    glue_column("price", "decimal(10,2)"),
    glue_column("tags", "array<string>"),
]
COLUMNS_WITH_QUANTITY = [*INVENTORY_COLUMNS, glue_column("quantity", "bigint")]
EARLIER_COLUMNS = [glue_column("id", "string"), glue_column("sku", "string")]
EXTERNAL_RATES: TableInputTypeDef = {
    "Name": RATES.name,
    "TableType": "EXTERNAL_TABLE",
    "Parameters": {"classification": "csv", "skip.header.line.count": "1"},
    "StorageDescriptor": {
        "Columns": [
            glue_column("code", "string", "internal code"),
            glue_column("rate", "double"),
        ],
        "Location": "s3://example-lake/rates/",
        "InputFormat": TEXT_INPUT_FORMAT,
        "OutputFormat": TEXT_OUTPUT_FORMAT,
        "SerdeInfo": {
            "SerializationLibrary": OPEN_CSV_SERDE,
            "Parameters": {"separatorChar": ",", "unknown.serde.flag": "true"},
        },
    },
}
BARE_CUSTOMERS: TableInputTypeDef = {
    "Name": CUSTOMERS.name,
    "StorageDescriptor": {
        "Columns": [glue_column("payload", "string")],
        "Location": "s3://example-lake/customers/",
    },
}
VIEW_CUSTOMERS: TableInputTypeDef = {
    "Name": CUSTOMERS.name,
    "TableType": "VIRTUAL_VIEW",
    "ViewOriginalText": "select payload from raw_customers",
    "ViewExpandedText": "select payload from example_db.raw_customers",
}


def storage_descriptor(
    columns: Sequence[ColumnTypeDef], location: str = TABLE_URI
) -> StorageDescriptorTypeDef:
    return {
        "Columns": list(columns),
        "Location": location,
        "InputFormat": PARQUET_FORMAT.input_format,
        "OutputFormat": PARQUET_FORMAT.output_format,
        "Compressed": True,
        "NumberOfBuckets": 4,
        "BucketColumns": ["id"],
        "SortColumns": [{"Column": "id", "SortOrder": 1}],
        "Parameters": {"recordCount": "10"},
        "StoredAsSubDirectories": False,
        "SerdeInfo": {
            "Name": "inventory-serde",
            "SerializationLibrary": PARQUET_FORMAT.serde_library,
            "Parameters": {"serialization.format": "1", "unknown.parameter": "kept"},
        },
    }


def table_input(
    columns: Sequence[ColumnTypeDef], name: str = INVENTORY.name
) -> TableInputTypeDef:
    return {
        "Name": name,
        "Description": "stock levels",
        "Owner": "inventory-team",
        "Retention": 7,
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {**TABLE_PARAMETERS, "notes": "kept"},
        "PartitionKeys": [
            {"Name": "year", "Type": "string", "Comment": "partition year"},
            {"Name": "month", "Type": "string"},
        ],
        "StorageDescriptor": storage_descriptor(columns),
    }


def with_serde(
    members: TableInputTypeDef, library: str, parameters: Mapping[str, str]
) -> TableInputTypeDef:
    descriptor = members["StorageDescriptor"]

    return {
        **members,
        "StorageDescriptor": {
            **descriptor,
            "SerdeInfo": {
                **descriptor["SerdeInfo"],
                "SerializationLibrary": library,
                "Parameters": dict(parameters),
            },
        },
    }


def created_table_input() -> TableInputTypeDef:
    return {
        "Name": INVENTORY.name,
        "TableType": "EXTERNAL_TABLE",
        "Parameters": dict(TABLE_PARAMETERS),
        "PartitionKeys": [
            {"Name": "year", "Type": "string"},
            {"Name": "month", "Type": "string"},
        ],
        "StorageDescriptor": {
            "Columns": INVENTORY_COLUMNS,
            "Location": TABLE_URI,
            "InputFormat": PARQUET_FORMAT.input_format,
            "OutputFormat": PARQUET_FORMAT.output_format,
            "SerdeInfo": {
                "SerializationLibrary": PARQUET_FORMAT.serde_library,
                "Parameters": dict(PARQUET_FORMAT.serde_parameters),
            },
        },
    }


def glue_table(members: Mapping[str, object]) -> JsonObject:
    return {
        **members,
        "DatabaseName": DATABASE,
        "CatalogId": CATALOG_ID,
        "VersionId": VERSION_ID,
        "IsRegisteredWithLakeFormation": False,
    }


def snapshot_text(members: Mapping[str, object]) -> str:
    return json.dumps(members, sort_keys=True, separators=(",", ":"))


def snapshot_with_storage(storage: JsonObject) -> str:
    return snapshot_text(
        {
            "Name": INVENTORY.name,
            "StorageDescriptor": {"Columns": INVENTORY_COLUMNS, **storage},
        }
    )


def catalog_table(
    members: Mapping[str, object] | None = None, version_id: str | None = VERSION_ID
) -> CatalogTable:
    snapshot = snapshot_text(members or table_input(INVENTORY_COLUMNS))

    return CatalogTable(
        INVENTORY,
        SCHEMA,
        PARTITION_KEYS,
        table_location(INVENTORY),
        PARQUET_FORMAT,
        TABLE_PARAMETERS,
        version_id,
        snapshot,
    )


def glue_partition(values: PartitionValues) -> JsonObject:
    return {
        "Values": list(values),
        "DatabaseName": DATABASE,
        "TableName": INVENTORY.name,
        "StorageDescriptor": {"Location": partition(values).location.uri},
    }


def partition_without_location(storage: JsonObject) -> JsonObject:
    return {
        "Values": list(OCTOBER),
        "DatabaseName": DATABASE,
        "TableName": INVENTORY.name,
        **storage,
    }


def chunks_of[Item](items: Sequence[Item], size: int) -> list[tuple[Item, ...]]:
    return list(batched(items, size, strict=False))


def calls_of_sizes[Item](
    items: Sequence[Item], sizes: Sequence[int]
) -> list[Sequence[Item]]:
    stops = accumulate(sizes, initial=0)

    return [items[start:stop] for start, stop in pairwise(stops)]


def values_of(partitions: Sequence[CatalogPartition]) -> list[PartitionValues]:
    return [item.values for item in partitions]


def partitions_at(
    partitions: Sequence[CatalogPartition], positions: Sequence[int]
) -> list[CatalogPartition]:
    return [partitions[position] for position in positions]


def failed_values_and_codes(
    failed: PartitionBatchFailed,
) -> list[tuple[PartitionValues, str]]:
    return [(failure.values, failure.error_code) for failure in failed.failures]


def value_requests(values: Sequence[PartitionValues]) -> list[JsonObject]:
    return [{"Values": list(item)} for item in values]


def lookup_response(
    found: Sequence[PartitionValues], unprocessed: Sequence[PartitionValues] = ()
) -> JsonObject:
    return {
        "Partitions": [glue_partition(values) for values in found],
        "UnprocessedKeys": value_requests(unprocessed),
    }


def partition_input(item: CatalogPartition) -> JsonObject:
    return {
        "Values": list(item.values),
        "StorageDescriptor": storage_descriptor(INVENTORY_COLUMNS, item.location.uri),
    }


def partition_parameters(**members: object) -> JsonObject:
    return {"DatabaseName": DATABASE, "TableName": INVENTORY.name, **members}


def lookup_parameters(values: Sequence[PartitionValues]) -> JsonObject:
    return partition_parameters(PartitionsToGet=value_requests(values))


def creation_parameters(partitions: Sequence[CatalogPartition]) -> JsonObject:
    return partition_parameters(
        PartitionInputList=[partition_input(item) for item in partitions]
    )


def deletion_parameters(values: Sequence[PartitionValues]) -> JsonObject:
    return partition_parameters(PartitionsToDelete=value_requests(values))


def update_parameters(
    members: TableInputTypeDef, version_id: str | None = VERSION_ID
) -> JsonObject:
    parameters: JsonObject = {
        "DatabaseName": DATABASE,
        "TableInput": members,
        "SkipArchive": True,
    }
    if version_id is not None:
        parameters["VersionId"] = version_id

    return parameters


def with_catalog_id(parameters: JsonObject, catalog_id: str | None) -> JsonObject:
    if catalog_id is None:
        return parameters

    return {**parameters, "CatalogId": catalog_id}


def entry_error(values: PartitionValues, code: str, message: str) -> JsonObject:
    return {
        "PartitionValues": list(values),
        "ErrorDetail": {"ErrorCode": code, "ErrorMessage": message},
    }


def error_code_of(error: BaseException | None) -> str:
    assert isinstance(error, ClientError)

    return error.response["Error"]["Code"]


def stored_members(client: GlueClient, ref: TableRef = INVENTORY) -> JsonObject:
    stored = client.get_table(DatabaseName=ref.database, Name=ref.name)["Table"]

    return {
        name: value
        for name, value in stored.items()
        if name not in GLUE_MANAGED_MEMBERS
    }


def stub_creation(stubber: Stubber, partitions: Sequence[CatalogPartition]) -> None:
    stubber.add_response(
        "batch_create_partition", NO_ERRORS, creation_parameters(partitions)
    )


def stub_creation_rejected_as_already_existing(
    stubber: Stubber, partitions: Sequence[CatalogPartition]
) -> None:
    stubber.add_client_error(
        "batch_create_partition",
        ALREADY_EXISTS_CODE,
        expected_params=creation_parameters(partitions),
    )


def stub_look_up(
    stubber: Stubber,
    requested: Sequence[CatalogPartition],
    found: Sequence[CatalogPartition],
) -> None:
    stubber.add_response(
        "batch_get_partition",
        lookup_response(values_of(found)),
        lookup_parameters(values_of(requested)),
    )


def stub_look_up_leaving_unprocessed(
    stubber: Stubber,
    requested: Sequence[CatalogPartition],
    found: Sequence[CatalogPartition],
    unprocessed: CatalogPartition,
) -> None:
    stubber.add_response(
        "batch_get_partition",
        lookup_response(values_of(found), unprocessed=[unprocessed.values]),
        lookup_parameters(values_of(requested)),
    )
    for _ in range(UNPROCESSED_RETRIES):
        stubber.add_response(
            "batch_get_partition",
            lookup_response([], unprocessed=[unprocessed.values]),
            lookup_parameters([unprocessed.values]),
        )


def has_pending_responses(stubber: Stubber) -> bool:
    try:
        stubber.assert_no_pending_responses()
    except AssertionError:
        return True

    return False


@pytest.fixture
def moto_client(aws_session: boto3.Session) -> Iterator[GlueClient]:
    with mock_aws():
        client = aws_session.client("glue")
        client.create_database(DatabaseInput={"Name": DATABASE})
        yield client


@pytest.fixture
def moto_catalog(moto_client: GlueClient) -> GlueCatalog:
    return GlueCatalog(moto_client)


@pytest.fixture
def stub_client(aws_session: boto3.Session) -> GlueClient:
    return aws_session.client("glue")


@pytest.fixture
def stubber(stub_client: GlueClient) -> Iterator[Stubber]:
    with Stubber(stub_client) as active:
        yield active
        active.assert_no_pending_responses()


@pytest.fixture
def stubbed_catalog(stub_client: GlueClient, stubber: Stubber) -> GlueCatalog:
    return GlueCatalog(stub_client)


@dataclass(frozen=True, slots=True)
class StubbedCall:
    method: str
    parameters: JsonObject
    response: JsonObject
    invoke: CatalogOperation


def get_inventory(catalog: GlueCatalog) -> None:
    catalog.get_table(INVENTORY)


def create_inventory_table(catalog: GlueCatalog) -> None:
    catalog.create_table(new_table())


def add_quantity(catalog: GlueCatalog) -> None:
    catalog.update_schema(catalog_table(), SCHEMA_WITH_QUANTITY)


def restore_earlier_definition(catalog: GlueCatalog) -> None:
    catalog.restore(catalog_table(), snapshot_text(table_input(EARLIER_COLUMNS)))


def look_up_october(catalog: GlueCatalog) -> None:
    catalog.get_partitions(catalog_table(), [OCTOBER])


def list_every_partition(catalog: GlueCatalog) -> None:
    list(catalog.list_partitions(catalog_table()))


def create_october(catalog: GlueCatalog) -> None:
    catalog.create_partitions(catalog_table(), [partition(OCTOBER)])


def delete_october(catalog: GlueCatalog) -> None:
    catalog.delete_partitions(catalog_table(), [OCTOBER])


def look_up_nothing(catalog: GlueCatalog) -> None:
    catalog.get_partitions(catalog_table(), [])


def create_nothing(catalog: GlueCatalog) -> None:
    catalog.create_partitions(catalog_table(), [])


def delete_nothing(catalog: GlueCatalog) -> None:
    catalog.delete_partitions(catalog_table(), [])


def create_with(catalog: GlueCatalog, change_id: str) -> None:
    catalog.create_table(new_table(), change_id=change_id)


def update_with(catalog: GlueCatalog, change_id: str) -> None:
    catalog.update_schema(catalog_table(), SCHEMA_WITH_QUANTITY, change_id=change_id)


def restore_with(catalog: GlueCatalog, change_id: str) -> None:
    catalog.restore(
        catalog_table(),
        snapshot_text(table_input(EARLIER_COLUMNS)),
        change_id=change_id,
    )


def stamped_calls(change_id: str) -> tuple[StubbedCall, StubbedCall, StubbedCall]:
    return (
        StubbedCall(
            "create_table",
            {
                "DatabaseName": DATABASE,
                "TableInput": stamped(created_table_input(), change_id),
            },
            {},
            partial(create_with, change_id=change_id),
        ),
        StubbedCall(
            "update_table",
            update_parameters(stamped(table_input(COLUMNS_WITH_QUANTITY), change_id)),
            {},
            partial(update_with, change_id=change_id),
        ),
        StubbedCall(
            "update_table",
            update_parameters(stamped(table_input(EARLIER_COLUMNS), change_id)),
            {},
            partial(restore_with, change_id=change_id),
        ),
    )


STAMPED_CREATION, STAMPED_UPDATE, STAMPED_RESTORE = stamped_calls(CHANGE_ID)
PADDED_CALLS = [
    pytest.param(call, id=name)
    for name, call in zip(
        ("create-table", "update-schema", "restore"),
        stamped_calls(PADDED_CHANGE_ID),
        strict=True,
    )
]


STUBBED_CALLS = [
    pytest.param(
        StubbedCall(
            "get_table",
            {"DatabaseName": DATABASE, "Name": INVENTORY.name},
            {"Table": glue_table(table_input(INVENTORY_COLUMNS))},
            get_inventory,
        ),
        id="get-table",
    ),
    pytest.param(
        StubbedCall(
            "create_table",
            {"DatabaseName": DATABASE, "TableInput": created_table_input()},
            {},
            create_inventory_table,
        ),
        id="create-table",
    ),
    pytest.param(
        StubbedCall(
            "update_table",
            update_parameters(table_input(COLUMNS_WITH_QUANTITY)),
            {},
            add_quantity,
        ),
        id="update-schema",
    ),
    pytest.param(
        StubbedCall(
            "update_table",
            update_parameters(table_input(EARLIER_COLUMNS)),
            {},
            restore_earlier_definition,
        ),
        id="restore",
    ),
    pytest.param(STAMPED_CREATION, id="create-table-stamped"),
    pytest.param(STAMPED_UPDATE, id="update-schema-stamped"),
    pytest.param(STAMPED_RESTORE, id="restore-stamped"),
    pytest.param(
        StubbedCall(
            "batch_get_partition",
            lookup_parameters([OCTOBER]),
            lookup_response([OCTOBER]),
            look_up_october,
        ),
        id="get-partitions",
    ),
    pytest.param(
        StubbedCall(
            "get_partitions",
            partition_parameters(ExcludeColumnSchema=True),
            {"Partitions": [glue_partition(OCTOBER)]},
            list_every_partition,
        ),
        id="list-partitions",
    ),
    pytest.param(
        StubbedCall(
            "batch_create_partition",
            creation_parameters([partition(OCTOBER)]),
            NO_ERRORS,
            create_october,
        ),
        id="create-partitions",
    ),
    pytest.param(
        StubbedCall(
            "batch_delete_partition",
            deletion_parameters([OCTOBER]),
            NO_ERRORS,
            delete_october,
        ),
        id="delete-partitions",
    ),
]
CATALOG_IDS = [
    pytest.param(None, id="default-catalog"),
    pytest.param(CATALOG_ID, id="explicit-catalog"),
]
EMPTY_REQUESTS = [
    pytest.param(look_up_nothing, id="get-partitions"),
    pytest.param(create_nothing, id="create-partitions"),
    pytest.param(delete_nothing, id="delete-partitions"),
]


def restore_snapshot(catalog: GlueCatalog, table: CatalogTable, snapshot: str) -> None:
    catalog.restore(table, snapshot)


def update_schema_from_snapshot(
    catalog: GlueCatalog, table: CatalogTable, snapshot: str
) -> None:
    catalog.update_schema(replace(table, snapshot=snapshot), SCHEMA_WITH_QUANTITY)


SNAPSHOT_OPERATIONS = [
    pytest.param(restore_snapshot, id="restore"),
    pytest.param(update_schema_from_snapshot, id="update-schema"),
]
SNAPSHOTS_THAT_GLUE_WOULD_REJECT = [
    pytest.param(
        {"Name": INVENTORY.name, "StorageDescriptor": {"Columns": 5}},
        id="columns-is-a-number",
    ),
    pytest.param(
        {
            "Name": INVENTORY.name,
            "Parameters": {"retention.days": 7},
            "StorageDescriptor": {"Columns": [], "Location": TABLE_URI},
        },
        id="parameter-value-is-not-text",
    ),
]


class PartitionWriteFailureHook:
    def __init__(self, client: GlueClient, values: PartitionValues) -> None:
        self._events = client.meta.events
        self._values = values
        self._is_withheld = False
        self._hooks: tuple[tuple[str, Callable[..., None]], ...] = (
            (
                f"provide-client-params.glue.{CREATION_OPERATION}",
                self._withhold_from_creation,
            ),
            (
                f"provide-client-params.glue.{DELETION_OPERATION}",
                self._withhold_from_deletion,
            ),
            (f"after-call.glue.{CREATION_OPERATION}", self._report_failure),
            (f"after-call.glue.{DELETION_OPERATION}", self._report_failure),
        )

    def arm(self) -> None:
        for event, hook in self._hooks:
            self._events.register(event, hook)

    def _disarm(self) -> None:
        for event, hook in self._hooks:
            self._events.unregister(event, hook)

    def _withhold_from_creation(
        self, params: BatchCreatePartitionRequestTypeDef, **_: object
    ) -> None:
        inputs = params["PartitionInputList"]
        kept = [
            item for item in inputs if tuple(item.get("Values", ())) != self._values
        ]
        params["PartitionInputList"] = kept
        self._is_withheld = self._is_withheld or len(kept) < len(inputs)

    def _withhold_from_deletion(
        self, params: BatchDeletePartitionRequestTypeDef, **_: object
    ) -> None:
        requested = params["PartitionsToDelete"]
        kept = [entry for entry in requested if tuple(entry["Values"]) != self._values]
        params["PartitionsToDelete"] = kept
        self._is_withheld = self._is_withheld or len(kept) < len(requested)

    def _report_failure(
        self,
        parsed: BatchCreatePartitionResponseTypeDef
        | BatchDeletePartitionResponseTypeDef,
        **_: object,
    ) -> None:
        if not self._is_withheld:
            return
        parsed["Errors"] = [*parsed.get("Errors", []), self._failure()]
        self._disarm()

    def _failure(self) -> PartitionErrorTypeDef:
        return {
            "PartitionValues": list(self._values),
            "ErrorDetail": {
                "ErrorCode": INJECTED_ERROR_CODE,
                "ErrorMessage": (
                    f"simulated {INJECTED_ERROR_CODE} "
                    f"while writing partition {self._values}"
                ),
            },
        }


class UpdateTableConflictHook:
    def __init__(self, client: GlueClient) -> None:
        self._client = client
        self.attempts = 0

    def arm(self) -> None:
        self._client.meta.events.register(
            "provide-client-params.glue.UpdateTable", self._refuse
        )

    def _refuse(self, **_: object) -> None:
        self.attempts += 1

        raise self._client.exceptions.ConcurrentModificationException(
            {
                "Error": {
                    "Code": "ConcurrentModificationException",
                    "Message": "simulated concurrent update",
                }
            },
            "UpdateTable",
        )


def stamped_update_of(catalog: GlueCatalog, table: CatalogTable) -> None:
    catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID)


def stamped_restore_of(catalog: GlueCatalog, table: CatalogTable) -> None:
    catalog.restore(
        table, snapshot_text(table_input(EARLIER_COLUMNS)), change_id=CHANGE_ID
    )


STAMPED_REWRITES = [
    pytest.param(stamped_update_of, id="update-schema"),
    pytest.param(stamped_restore_of, id="restore"),
]
STAMPED_WRITES = [
    pytest.param(create_with, id="create-table"),
    pytest.param(update_with, id="update-schema"),
    pytest.param(restore_with, id="restore"),
]


def restore_stamped_from(
    catalog: GlueCatalog, table: CatalogTable, snapshot: str, change_id: str
) -> None:
    catalog.restore(table, snapshot, change_id=change_id)


def update_stamped_from(
    catalog: GlueCatalog, table: CatalogTable, snapshot: str, change_id: str
) -> None:
    catalog.update_schema(
        replace(table, snapshot=snapshot), SCHEMA_WITH_QUANTITY, change_id=change_id
    )


STAMPED_SNAPSHOT_OPERATIONS = [
    pytest.param(restore_stamped_from, id="restore"),
    pytest.param(update_stamped_from, id="update-schema"),
]


def snapshot_with_parameters(parameters: object) -> JsonObject:
    return {
        "Name": INVENTORY.name,
        "Parameters": parameters,
        "StorageDescriptor": {"Columns": [], "Location": TABLE_URI},
    }


SNAPSHOTS_REJECTED_WITH_A_STAMP = [
    *SNAPSHOTS_THAT_GLUE_WOULD_REJECT,
    pytest.param(snapshot_with_parameters("owner=team"), id="parameters-is-text"),
    pytest.param(snapshot_with_parameters(["owner"]), id="parameters-is-a-list"),
    pytest.param(snapshot_with_parameters(None), id="parameters-is-null"),
]
PARAMETERS_BESIDE_THE_STAMP = [
    pytest.param({}, id="empty"),
    pytest.param(LOOKALIKE_PARAMETERS, id="lookalike-names"),
]
FENCE_REFUSALS = [
    TABLE_WRITES[0],
    *(
        pytest.param(
            *write.values,
            marks=pytest.mark.skip(reason=STAMPED_FENCE_REASON),
            id=write.id,
        )
        for write in TABLE_WRITES[1:]
    ),
]
STAMPED_CONFLICTS = [
    pytest.param(STAMPED_CREATION, "AlreadyExistsException", id="create-table-exists"),
    pytest.param(
        STAMPED_UPDATE, "ConcurrentModificationException", id="update-schema-modified"
    ),
    pytest.param(STAMPED_UPDATE, "EntityNotFoundException", id="update-schema-removed"),
    pytest.param(
        STAMPED_RESTORE, "ConcurrentModificationException", id="restore-modified"
    ),
    pytest.param(STAMPED_RESTORE, "EntityNotFoundException", id="restore-removed"),
]


class TestGlueCatalog(CatalogContract):
    moto_client: GlueClient

    @pytest.fixture
    def catalog(self, moto_client: GlueClient, moto_catalog: GlueCatalog) -> Catalog:
        self.moto_client = moto_client

        return moto_catalog

    def arrange_partition_write_failure(
        self, catalog: Catalog, values: PartitionValues
    ) -> None:
        PartitionWriteFailureHook(self.moto_client, values).arm()

    def stored_partition_descriptor(
        self, catalog: Catalog, ref: TableRef, values: PartitionValues
    ) -> PartitionDescriptor:
        stored = self.moto_client.get_partition(
            DatabaseName=ref.database,
            TableName=ref.name,
            PartitionValues=list(values),
        )["Partition"]
        descriptor = stored["StorageDescriptor"]
        serde = descriptor["SerdeInfo"]

        return PartitionDescriptor(
            Schema(
                tuple(
                    Column.of(column["Name"], column["Type"], column.get("Comment"))
                    for column in descriptor["Columns"]
                )
            ),
            StorageFormat(
                descriptor["InputFormat"],
                descriptor["OutputFormat"],
                serde["SerializationLibrary"],
                serde["Parameters"],
            ),
            S3Location.parse(descriptor["Location"]),
        )

    @pytest.mark.skip(reason=STALE_VERSION_REASON)
    def test_update_of_a_stale_table_conflicts(self, catalog: Catalog) -> None: ...

    @pytest.mark.skip(reason=STALE_VERSION_REASON)
    def test_stale_update_leaves_the_stored_table_unchanged(
        self, catalog: Catalog
    ) -> None: ...

    @pytest.mark.skip(reason=STALE_VERSION_REASON)
    def test_stale_update_of_an_openx_table_leaves_paths_unchanged(
        self, catalog: Catalog
    ) -> None: ...

    @pytest.mark.skip(reason=STALE_VERSION_REASON)
    def test_restore_of_a_stale_table_conflicts(self, catalog: Catalog) -> None: ...

    @pytest.mark.skip(reason=STALE_VERSION_REASON)
    def test_stale_restore_leaves_the_stored_table_unchanged(
        self, catalog: Catalog
    ) -> None: ...

    @pytest.mark.parametrize("write", FENCE_REFUSALS)
    def test_a_stamped_write_refused_by_the_fence_changes_neither_schema_nor_stamp(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        super().test_a_stamped_write_refused_by_the_fence_changes_neither_schema_nor_stamp(
            catalog, write
        )


class TestGlueCatalogOnMoto:
    def test_table_created_outside_crawlio_maps_to_its_definition(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=EXTERNAL_RATES)

        table = existing_table(moto_catalog, RATES)

        assert TableDefinition.of(table) == TableDefinition(
            RATES,
            Schema(
                (
                    Column.of("code", "string", "internal code"),
                    Column.of("rate", "double"),
                )
            ),
            (),
            S3Location(BUCKET, "rates/"),
            StorageFormat(
                TEXT_INPUT_FORMAT,
                TEXT_OUTPUT_FORMAT,
                OPEN_CSV_SERDE,
                {"separatorChar": ",", "unknown.serde.flag": "true"},
            ),
            {"classification": "csv", "skip.header.line.count": "1"},
        )

    def test_missing_storage_details_map_to_empty_values(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=BARE_CUSTOMERS)

        table = existing_table(moto_catalog, CUSTOMERS)

        assert TableDefinition.of(table) == TableDefinition(
            CUSTOMERS,
            Schema((Column.of("payload", "string"),)),
            (),
            S3Location(BUCKET, "customers/"),
            StorageFormat("", "", "", {}),
            {},
        )

    def test_table_without_a_location_is_reported_by_name(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(DatabaseName=DATABASE, TableInput=VIEW_CUSTOMERS)

        with pytest.raises(CatalogError, match=CUSTOMERS.name):
            moto_catalog.get_table(CUSTOMERS)

    def test_table_carries_the_version_id_of_the_stored_table(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        moto_client.update_table(
            DatabaseName=DATABASE, TableInput=table_input(COLUMNS_WITH_QUANTITY)
        )
        stored = moto_client.get_table(DatabaseName=DATABASE, Name=INVENTORY.name)

        table = existing_table(moto_catalog)

        assert table.version_id == stored["Table"]["VersionId"]

    def test_snapshot_is_the_canonical_table_input_without_glue_managed_members(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )

        table = existing_table(moto_catalog)

        assert table.snapshot == snapshot_text(table_input(INVENTORY_COLUMNS))

    def test_schema_update_changes_only_the_columns(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        table = existing_table(moto_catalog)

        moto_catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert stored_members(moto_client) == table_input(COLUMNS_WITH_QUANTITY)

    def test_schema_update_keeps_the_comment_of_a_column_without_a_new_comment(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        table = existing_table(moto_catalog)

        moto_catalog.update_schema(table, UNCOMMENTED_SCHEMA_WITH_QUANTITY)

        assert stored_members(moto_client) == table_input(COLUMNS_WITH_QUANTITY)

    def test_restore_brings_back_every_member_of_the_earlier_definition(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        earlier = existing_table(moto_catalog)
        moto_catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)

        moto_catalog.restore(existing_table(moto_catalog), earlier.snapshot)

        assert stored_members(moto_client) == table_input(INVENTORY_COLUMNS)

    def test_created_partition_copies_the_storage_descriptor_of_the_table_snapshot(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        snapshotted = existing_table(moto_catalog)
        moto_client.update_table(
            DatabaseName=DATABASE, TableInput=table_input(COLUMNS_WITH_QUANTITY)
        )
        created = partition(OCTOBER)

        moto_catalog.create_partitions(snapshotted, [created])

        stored = moto_client.get_partition(
            DatabaseName=DATABASE,
            TableName=INVENTORY.name,
            PartitionValues=list(OCTOBER),
        )
        assert stored["Partition"]["StorageDescriptor"] == storage_descriptor(
            INVENTORY_COLUMNS, created.location.uri
        )


class TestGlueCatalogStoredLocations:
    @pytest.mark.parametrize("storage", TABLE_STORAGE_WITHOUT_AN_S3_LOCATION)
    def test_table_without_an_s3_location_is_a_catalog_error_naming_the_table(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, storage: JsonObject
    ) -> None:
        stubber.add_response(
            "get_table",
            {
                "Table": glue_table(
                    {"Name": INVENTORY.name, "StorageDescriptor": storage}
                )
            },
            {"DatabaseName": DATABASE, "Name": INVENTORY.name},
        )

        with pytest.raises(CatalogError, match=INVENTORY.name):
            stubbed_catalog.get_table(INVENTORY)

    @pytest.mark.parametrize("storage", PARTITION_STORAGE_WITHOUT_AN_S3_LOCATION)
    def test_looked_up_partition_without_an_s3_location_is_a_catalog_error(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, storage: JsonObject
    ) -> None:
        stubber.add_response(
            "batch_get_partition",
            {"Partitions": [partition_without_location(storage)]},
            lookup_parameters([OCTOBER]),
        )

        with pytest.raises(CatalogError):
            stubbed_catalog.get_partitions(catalog_table(), [OCTOBER])

    @pytest.mark.parametrize("storage", PARTITION_STORAGE_WITHOUT_AN_S3_LOCATION)
    def test_listed_partition_without_an_s3_location_is_a_catalog_error(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, storage: JsonObject
    ) -> None:
        stubber.add_response(
            "get_partitions",
            {"Partitions": [partition_without_location(storage)]},
            partition_parameters(ExcludeColumnSchema=True),
        )

        with pytest.raises(CatalogError):
            list(stubbed_catalog.list_partitions(catalog_table()))

    def test_table_glue_reports_without_a_version_id_has_none(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "get_table",
            {
                "Table": {
                    "Name": INVENTORY.name,
                    "StorageDescriptor": storage_descriptor(INVENTORY_COLUMNS),
                }
            },
            {"DatabaseName": DATABASE, "Name": INVENTORY.name},
        )

        table = existing_table(stubbed_catalog)

        assert table.version_id is None


class TestGlueCatalogTableCreation:
    def test_creates_an_external_table_without_a_partition_index(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "create_table",
            {},
            {"DatabaseName": DATABASE, "TableInput": created_table_input()},
        )

        stubbed_catalog.create_table(new_table())

        stubber.assert_no_pending_responses()

    def test_creates_the_partition_index_together_with_the_table(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "create_table",
            {},
            {
                "DatabaseName": DATABASE,
                "TableInput": created_table_input(),
                "PartitionIndexes": [
                    {"Keys": ["year", "month"], "IndexName": "by_year_month"}
                ],
            },
        )

        stubbed_catalog.create_table(
            replace(new_table(), partition_index=YEAR_MONTH_INDEX)
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogVersionGuard:
    def test_schema_update_sends_the_table_version_and_skips_the_archive(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(table_input(COLUMNS_WITH_QUANTITY), VERSION_ID),
        )

        stubbed_catalog.update_schema(catalog_table(), SCHEMA_WITH_QUANTITY)

        stubber.assert_no_pending_responses()

    def test_schema_update_of_a_table_without_a_version_id_sends_none(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(table_input(COLUMNS_WITH_QUANTITY), None),
        )

        stubbed_catalog.update_schema(
            catalog_table(version_id=None), SCHEMA_WITH_QUANTITY
        )

        stubber.assert_no_pending_responses()

    def test_schema_update_conflicts_when_the_table_changed_concurrently(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_client_error(
            "update_table",
            "ConcurrentModificationException",
            expected_params=update_parameters(table_input(COLUMNS_WITH_QUANTITY)),
        )

        with pytest.raises(CatalogConflict) as conflict:
            stubbed_catalog.update_schema(catalog_table(), SCHEMA_WITH_QUANTITY)

        assert conflict.value.ref == INVENTORY

    def test_restore_sends_the_table_version_and_skips_the_archive(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(table_input(EARLIER_COLUMNS), VERSION_ID),
        )

        stubbed_catalog.restore(
            catalog_table(), snapshot_text(table_input(EARLIER_COLUMNS))
        )

        stubber.assert_no_pending_responses()

    def test_restore_of_a_table_without_a_version_id_sends_none(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(EARLIER_COLUMNS), None)
        )

        stubbed_catalog.restore(
            catalog_table(version_id=None), snapshot_text(table_input(EARLIER_COLUMNS))
        )

        stubber.assert_no_pending_responses()

    def test_restore_conflicts_when_the_table_changed_concurrently(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_client_error(
            "update_table",
            "ConcurrentModificationException",
            expected_params=update_parameters(table_input(EARLIER_COLUMNS)),
        )

        with pytest.raises(CatalogConflict) as conflict:
            stubbed_catalog.restore(
                catalog_table(), snapshot_text(table_input(EARLIER_COLUMNS))
            )

        assert conflict.value.ref == INVENTORY


class TestGlueCatalogSchemaUpdate:
    def test_update_names_the_table_it_was_loaded_from(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        renamed = table_input(INVENTORY_COLUMNS, name="legacy_name")
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(COLUMNS_WITH_QUANTITY))
        )

        stubbed_catalog.update_schema(catalog_table(renamed), SCHEMA_WITH_QUANTITY)

        stubber.assert_no_pending_responses()

    def test_update_decides_each_column_comment_from_the_schema_then_the_snapshot(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot_columns = [
            glue_column("Id", "int", "old id"),
            glue_column("price", "int", "old price"),
            glue_column("legacy", "string", "old legacy"),
        ]
        schema = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("price", "decimal(10,2)", "new price"),
                Column.of("quantity", "bigint"),
            )
        )
        updated_columns = [
            glue_column("id", "bigint", "old id"),
            glue_column("price", "decimal(10,2)", "new price"),
            glue_column("quantity", "bigint"),
        ]
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(updated_columns))
        )

        stubbed_catalog.update_schema(
            catalog_table(table_input(snapshot_columns)), schema
        )

        stubber.assert_no_pending_responses()

    def test_update_keeps_the_parameters_of_each_retained_column_and_gives_new_ones_none(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot_columns = [
            with_parameters(glue_column("Id", "int", "old id"), COLUMN_PARAMETERS),
            with_parameters(glue_column("price", "int"), PRICE_COLUMN_PARAMETERS),
            with_parameters(glue_column("legacy", "string"), LEGACY_COLUMN_PARAMETERS),
        ]
        schema = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("price", "decimal(10,2)", "new price"),
                Column.of("quantity", "bigint"),
            )
        )
        updated_columns = [
            with_parameters(glue_column("id", "bigint", "old id"), COLUMN_PARAMETERS),
            with_parameters(
                glue_column("price", "decimal(10,2)", "new price"),
                PRICE_COLUMN_PARAMETERS,
            ),
            glue_column("quantity", "bigint"),
        ]
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(updated_columns))
        )

        stubbed_catalog.update_schema(
            catalog_table(table_input(snapshot_columns)), schema
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogSerdeParameters:
    @pytest.mark.parametrize(("library", "stored", "written"), SERDE_CASES)
    def test_schema_update_is_one_version_fenced_write_of_columns_and_derived_serde(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        library: str,
        stored: Mapping[str, str],
        written: Mapping[str, str],
    ) -> None:
        stubber.add_response(
            "get_table",
            {
                "Table": glue_table(
                    with_serde(table_input(INVENTORY_COLUMNS), library, stored)
                )
            },
            {"DatabaseName": DATABASE, "Name": INVENTORY.name},
        )
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                with_serde(table_input(COLUMNS_WITH_QUANTITY), library, written),
                VERSION_ID,
            ),
        )
        table = existing_table(stubbed_catalog)

        stubbed_catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        stubber.assert_no_pending_responses()

    def test_schema_update_of_a_table_without_serde_info_adds_none(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        schema = Schema((Column.of("payload", "string"), Column.of("size", "bigint")))
        updated: TableInputTypeDef = {
            **BARE_CUSTOMERS,
            "StorageDescriptor": {
                "Columns": [
                    glue_column("payload", "string"),
                    glue_column("size", "bigint"),
                ],
                "Location": "s3://example-lake/customers/",
            },
        }
        stubber.add_response(
            "get_table",
            {"Table": glue_table(BARE_CUSTOMERS)},
            {"DatabaseName": DATABASE, "Name": CUSTOMERS.name},
        )
        stubber.add_response("update_table", {}, update_parameters(updated))

        stubbed_catalog.update_schema(
            existing_table(stubbed_catalog, CUSTOMERS), schema
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(("library", "stored", "written"), SERDE_CASES)
    def test_stored_table_changes_only_the_columns_and_the_derived_serde_parameters(
        self,
        moto_client: GlueClient,
        moto_catalog: GlueCatalog,
        library: str,
        stored: Mapping[str, str],
        written: Mapping[str, str],
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE,
            TableInput=with_serde(table_input(INVENTORY_COLUMNS), library, stored),
        )

        moto_catalog.update_schema(existing_table(moto_catalog), SCHEMA_WITH_QUANTITY)

        assert stored_members(moto_client) == with_serde(
            table_input(COLUMNS_WITH_QUANTITY), library, written
        )

    @pytest.mark.parametrize(("schema", "paths"), SCHEMA_ORDERS)
    def test_updated_table_reports_the_paths_in_schema_order(
        self,
        moto_client: GlueClient,
        moto_catalog: GlueCatalog,
        schema: Schema,
        paths: str,
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE,
            TableInput=with_serde(
                table_input(INVENTORY_COLUMNS), OPENX_JSON_SERDE, STALE_OPENX_PARAMETERS
            ),
        )

        moto_catalog.update_schema(existing_table(moto_catalog), schema)

        reported = existing_table(moto_catalog).storage_format.serde_parameters
        assert reported.get(OPENX_PATHS_PARAMETER) == paths

    def test_schema_update_of_an_openx_table_keeps_the_parameters_of_a_retained_column(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        retained = with_parameters(glue_column("id", "string"), COLUMN_PARAMETERS)
        moto_client.create_table(
            DatabaseName=DATABASE,
            TableInput=with_serde(
                table_input([retained]), OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS
            ),
        )
        schema = Schema((Column.of("id", "string"), Column.of("qty", "bigint")))

        moto_catalog.update_schema(existing_table(moto_catalog), schema)

        assert stored_members(moto_client) == with_serde(
            table_input([retained, glue_column("qty", "bigint")]),
            OPENX_JSON_SERDE,
            {**OPENX_SERDE_PARAMETERS, OPENX_PATHS_PARAMETER: "id,qty"},
        )


class TestGlueCatalogRestore:
    def test_restore_names_the_table_it_was_loaded_from(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        renamed = table_input(EARLIER_COLUMNS, name="legacy_name")
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(EARLIER_COLUMNS))
        )

        stubbed_catalog.restore(catalog_table(), snapshot_text(renamed))

        stubber.assert_no_pending_responses()

    def test_restore_sends_only_members_that_a_table_input_accepts(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        with_glue_managed_members = {
            **table_input(EARLIER_COLUMNS),
            "DatabaseName": DATABASE,
            "CatalogId": CATALOG_ID,
            "VersionId": "3",
            "CreateTime": "2026-10-01T09:00:00+00:00",
        }
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(EARLIER_COLUMNS))
        )

        stubbed_catalog.restore(
            catalog_table(), snapshot_text(with_glue_managed_members)
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogMalformedSnapshot:
    @pytest.mark.parametrize("operation", SNAPSHOT_OPERATIONS)
    @pytest.mark.parametrize("members", SNAPSHOTS_THAT_GLUE_WOULD_REJECT)
    def test_snapshot_that_glue_would_reject_is_corrupt_and_chained(
        self,
        moto_client: GlueClient,
        moto_catalog: GlueCatalog,
        operation: Callable[[GlueCatalog, CatalogTable, str], None],
        members: JsonObject,
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        current = existing_table(moto_catalog)

        with pytest.raises(CorruptSnapshot) as raised:
            operation(moto_catalog, current, snapshot_text(members))

        assert raised.value.__cause__ is not None
        assert existing_table(moto_catalog) == current


class TestGlueCatalogSnapshotWithoutAUsableS3Location:
    @pytest.mark.parametrize("operation", SNAPSHOT_OPERATIONS)
    @pytest.mark.parametrize("storage", SNAPSHOT_STORAGE_WITHOUT_A_USABLE_S3_LOCATION)
    def test_is_corrupt_and_sends_no_update(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        operation: Callable[[GlueCatalog, CatalogTable, str], None],
        storage: JsonObject,
    ) -> None:
        with pytest.raises(CorruptSnapshot):
            operation(stubbed_catalog, catalog_table(), snapshot_with_storage(storage))

    @pytest.mark.parametrize("operation", SNAPSHOT_OPERATIONS)
    @pytest.mark.parametrize("storage", SNAPSHOT_STORAGE_WITHOUT_A_USABLE_S3_LOCATION)
    def test_leaves_the_stored_table_unchanged(
        self,
        moto_client: GlueClient,
        moto_catalog: GlueCatalog,
        operation: Callable[[GlueCatalog, CatalogTable, str], None],
        storage: JsonObject,
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )
        current = existing_table(moto_catalog)

        with pytest.raises(CorruptSnapshot):
            operation(moto_catalog, current, snapshot_with_storage(storage))

        assert stored_members(moto_client) == table_input(INVENTORY_COLUMNS)


class TestGlueCatalogPartitionLookup:
    def test_looks_up_at_most_one_hundred_partitions_per_call(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        requested = values_of(partitions_numbered(PARTITIONS_FOR_THREE_CREATE_CALLS))
        for batch in chunks_of(requested, PARTITIONS_PER_CREATE_CALL):
            stubber.add_response(
                "batch_get_partition",
                lookup_response(batch),
                lookup_parameters(batch),
            )

        found = stubbed_catalog.get_partitions(catalog_table(), requested)

        assert list(found) == requested

    def test_looks_up_each_requested_partition_once_in_request_order(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_get_partition",
            lookup_response([NOVEMBER, OCTOBER]),
            lookup_parameters([NOVEMBER, OCTOBER, DECEMBER]),
        )

        found = stubbed_catalog.get_partitions(
            catalog_table(), [NOVEMBER, OCTOBER, NOVEMBER, DECEMBER, OCTOBER]
        )

        assert dict(found) == {
            NOVEMBER: partition(NOVEMBER),
            OCTOBER: partition(OCTOBER),
        }

    def test_looks_up_unprocessed_partitions_again_and_only_those(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_get_partition",
            lookup_response([OCTOBER], unprocessed=[NOVEMBER]),
            lookup_parameters([OCTOBER, NOVEMBER]),
        )
        stubber.add_response(
            "batch_get_partition",
            lookup_response([NOVEMBER]),
            lookup_parameters([NOVEMBER]),
        )

        found = stubbed_catalog.get_partitions(catalog_table(), [OCTOBER, NOVEMBER])

        assert dict(found) == {
            OCTOBER: partition(OCTOBER),
            NOVEMBER: partition(NOVEMBER),
        }

    def test_gives_up_after_three_retries_and_names_the_unprocessed_partitions(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_get_partition",
            lookup_response([FOUND_PARTITION], unprocessed=[STUCK_PARTITION]),
            lookup_parameters([FOUND_PARTITION, STUCK_PARTITION]),
        )
        for _ in range(UNPROCESSED_RETRIES):
            stubber.add_response(
                "batch_get_partition",
                lookup_response([], unprocessed=[STUCK_PARTITION]),
                lookup_parameters([STUCK_PARTITION]),
            )

        with pytest.raises(GlueCatalogError) as raised:
            stubbed_catalog.get_partitions(
                catalog_table(), [FOUND_PARTITION, STUCK_PARTITION]
            )

        message = str(raised.value)
        assert all(value in message for value in STUCK_PARTITION)
        assert not any(value in message for value in FOUND_PARTITION)

    def test_accepts_partitions_that_the_last_allowed_retry_processes(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_get_partition",
            lookup_response([FOUND_PARTITION], unprocessed=[STUCK_PARTITION]),
            lookup_parameters([FOUND_PARTITION, STUCK_PARTITION]),
        )
        for _ in range(UNPROCESSED_RETRIES - 1):
            stubber.add_response(
                "batch_get_partition",
                lookup_response([], unprocessed=[STUCK_PARTITION]),
                lookup_parameters([STUCK_PARTITION]),
            )
        stubber.add_response(
            "batch_get_partition",
            lookup_response([STUCK_PARTITION]),
            lookup_parameters([STUCK_PARTITION]),
        )

        found = stubbed_catalog.get_partitions(
            catalog_table(), [FOUND_PARTITION, STUCK_PARTITION]
        )

        assert set(found) == {FOUND_PARTITION, STUCK_PARTITION}

    @pytest.mark.parametrize("call_sizes", ONE_HUNDRED_PER_CALL_SIZES)
    def test_splits_lookups_exactly_at_one_hundred_partitions(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        call_sizes: tuple[int, ...],
    ) -> None:
        requested = values_of(partitions_numbered(sum(call_sizes)))
        for batch in calls_of_sizes(requested, call_sizes):
            stubber.add_response(
                "batch_get_partition",
                lookup_response(batch),
                lookup_parameters(batch),
            )

        found = stubbed_catalog.get_partitions(catalog_table(), requested)

        assert list(found) == requested


class TestGlueCatalogPartitionListing:
    def test_lists_partitions_without_column_schemas_page_by_page(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(OCTOBER)], "NextToken": "second-page"},
            partition_parameters(ExcludeColumnSchema=True),
        )
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(NOVEMBER)]},
            partition_parameters(ExcludeColumnSchema=True, NextToken="second-page"),
        )

        listed = list(stubbed_catalog.list_partitions(catalog_table()))

        assert listed == [partition(OCTOBER), partition(NOVEMBER)]

    def test_requests_pages_only_as_the_listing_advances(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(OCTOBER)], "NextToken": "second-page"},
            partition_parameters(ExcludeColumnSchema=True),
        )
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(NOVEMBER)]},
            partition_parameters(ExcludeColumnSchema=True, NextToken="second-page"),
        )

        listing = stubbed_catalog.list_partitions(catalog_table())
        pending_before_iterating = has_pending_responses(stubber)
        first = next(listing)
        pending_after_first_partition = has_pending_responses(stubber)
        rest = list(listing)

        assert pending_before_iterating
        assert pending_after_first_partition
        assert (first, *rest) == (partition(OCTOBER), partition(NOVEMBER))
        stubber.assert_no_pending_responses()


class TestGlueCatalogPartitionCreation:
    def test_creates_at_most_one_hundred_partitions_per_call(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_FOR_THREE_CREATE_CALLS)
        for batch in chunks_of(partitions, PARTITIONS_PER_CREATE_CALL):
            stubber.add_response(
                "batch_create_partition", NO_ERRORS, creation_parameters(batch)
            )

        stubbed_catalog.create_partitions(catalog_table(), partitions)

        stubber.assert_no_pending_responses()

    def test_raises_one_batch_failure_after_creating_the_remaining_chunks(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(150)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        first_chunk[3].values,
                        "InvalidInputException",
                        "value is invalid",
                    ),
                    entry_error(
                        first_chunk[5].values,
                        "AlreadyExistsException",
                        "Partition already exists.",
                    ),
                ]
            },
            creation_parameters(first_chunk),
        )
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        second_chunk[20].values,
                        "ResourceNumberLimitExceededException",
                        "too many partitions",
                    )
                ]
            },
            creation_parameters(second_chunk),
        )

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert raised.value.ref == INVENTORY
        assert raised.value.failures == (
            PartitionFailure(
                first_chunk[3].values, "InvalidInputException", "value is invalid"
            ),
            PartitionFailure(
                second_chunk[20].values,
                "ResourceNumberLimitExceededException",
                "too many partitions",
            ),
        )

    def test_conflicts_when_the_table_is_gone_at_a_later_chunk(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_FOR_THREE_CREATE_CALLS)
        first_chunk, second_chunk, _ = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        first_chunk[3].values,
                        "InvalidInputException",
                        "value is invalid",
                    )
                ]
            },
            creation_parameters(first_chunk),
        )
        stubber.add_client_error(
            "batch_create_partition",
            "EntityNotFoundException",
            expected_params=creation_parameters(second_chunk),
        )

        with pytest.raises(CatalogConflict) as conflict:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert conflict.value.ref == INVENTORY
        assert error_code_of(conflict.value.__cause__) == "EntityNotFoundException"
        stubber.assert_no_pending_responses()

    def test_partitions_that_already_exist_are_not_creation_failures(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        OCTOBER, "AlreadyExistsException", "Partition already exists."
                    )
                ]
            },
            creation_parameters([partition(OCTOBER), partition(NOVEMBER)]),
        )

        stubbed_catalog.create_partitions(
            catalog_table(), [partition(OCTOBER), partition(NOVEMBER)]
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("call_sizes", ONE_HUNDRED_PER_CALL_SIZES)
    def test_splits_creations_exactly_at_one_hundred_partitions(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        call_sizes: tuple[int, ...],
    ) -> None:
        partitions = partitions_numbered(sum(call_sizes))
        for batch in calls_of_sizes(partitions, call_sizes):
            stubber.add_response(
                "batch_create_partition", NO_ERRORS, creation_parameters(batch)
            )

        stubbed_catalog.create_partitions(catalog_table(), partitions)

        stubber.assert_no_pending_responses()


class TestGlueCatalogPartitionCreationRace:
    def test_creates_only_the_missing_partitions_of_a_chunk_rejected_as_already_existing(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        present, missing = first_chunk[:60], first_chunk[60:]
        stub_creation_rejected_as_already_existing(stubber, first_chunk)
        stub_look_up(stubber, first_chunk, present)
        stub_creation(stubber, missing)
        stub_creation(stubber, second_chunk)

        stubbed_catalog.create_partitions(catalog_table(), partitions)

        stubber.assert_no_pending_responses()

    def test_a_rejected_chunk_whose_partitions_are_all_found_is_not_a_failure(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = [partition(OCTOBER), partition(NOVEMBER)]
        stub_creation_rejected_as_already_existing(stubber, partitions)
        stub_look_up(stubber, partitions, partitions)

        stubbed_catalog.create_partitions(catalog_table(), partitions)

        stubber.assert_no_pending_responses()

    def test_reports_partitions_still_missing_after_three_attempts_once_later_chunks_ran(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        found_by_the_last_look_up = first_chunk[7]
        for _ in range(CREATION_ATTEMPTS_PER_CHUNK - 1):
            stub_creation_rejected_as_already_existing(stubber, first_chunk)
            stub_look_up(stubber, first_chunk, ())
        stub_creation_rejected_as_already_existing(stubber, first_chunk)
        stub_look_up(stubber, first_chunk, [found_by_the_last_look_up])
        stub_creation(stubber, second_chunk)

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert raised.value.ref == INVENTORY
        assert [
            (failure.values, failure.error_code) for failure in raised.value.failures
        ] == [
            (item.values, ALREADY_EXISTS_CODE)
            for item in first_chunk
            if item != found_by_the_last_look_up
        ]
        stubber.assert_no_pending_responses()

    def test_reports_a_partition_whose_look_up_stays_unprocessed_once_later_chunks_ran(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        unresolved = first_chunk[7]
        found = [item for item in first_chunk if item != unresolved]
        stub_creation_rejected_as_already_existing(stubber, first_chunk)
        stub_look_up_leaving_unprocessed(stubber, first_chunk, found, unresolved)
        stub_creation(stubber, second_chunk)

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert raised.value.ref == INVENTORY
        (failure,) = raised.value.failures
        assert failure.values == unresolved.values
        assert failure.error_code == UNPROCESSED_KEYS_CODE
        assert f"{UNPROCESSED_RETRIES} retries" in failure.message
        stubber.assert_no_pending_responses()

    def test_retries_only_the_confirmed_missing_partitions_and_reports_the_unprocessed(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        present, unresolved, missing = (
            first_chunk[:60],
            first_chunk[60],
            first_chunk[61:],
        )
        stub_creation_rejected_as_already_existing(stubber, first_chunk)
        stub_look_up_leaving_unprocessed(stubber, first_chunk, present, unresolved)
        stub_creation(stubber, missing)
        stub_creation(stubber, second_chunk)

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert failed_values_and_codes(raised.value) == [
            (unresolved.values, UNPROCESSED_KEYS_CODE)
        ]
        stubber.assert_no_pending_responses()

    def test_lists_entry_failures_and_unprocessed_partitions_in_request_order(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(150)
        first_chunk, second_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)
        unresolved = second_chunk[20]
        found = [item for item in second_chunk if item != unresolved]
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        first_chunk[3].values,
                        "InvalidInputException",
                        "value is invalid",
                    )
                ]
            },
            creation_parameters(first_chunk),
        )
        stub_creation_rejected_as_already_existing(stubber, second_chunk)
        stub_look_up_leaving_unprocessed(stubber, second_chunk, found, unresolved)

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert failed_values_and_codes(raised.value) == [
            (first_chunk[3].values, "InvalidInputException"),
            (unresolved.values, UNPROCESSED_KEYS_CODE),
        ]
        stubber.assert_no_pending_responses()

    def test_orders_the_failures_of_a_chunk_by_request_position(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(9)
        unresolved = partitions[2]
        missing = partitions_at(partitions, [1, 3, 4, 5, 6, 7, 8])
        stub_creation_rejected_as_already_existing(stubber, partitions)
        stub_look_up_leaving_unprocessed(
            stubber, partitions, partitions_at(partitions, [0]), unresolved
        )
        stubber.add_response(
            "batch_create_partition",
            {
                "Errors": [
                    entry_error(
                        partitions[7].values,
                        "InvalidInputException",
                        "value is invalid",
                    )
                ]
            },
            creation_parameters(missing),
        )

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert failed_values_and_codes(raised.value) == [
            (unresolved.values, UNPROCESSED_KEYS_CODE),
            (partitions[7].values, "InvalidInputException"),
        ]
        stubber.assert_no_pending_responses()

    def test_does_not_revisit_partitions_left_unprocessed_by_earlier_attempts(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(9)
        first_attempt = partitions
        second_attempt = partitions_at(partitions, [1, 2, 3, 5, 6, 7, 8])
        third_attempt = partitions_at(partitions, [2, 3, 5, 7, 8])
        stub_creation_rejected_as_already_existing(stubber, first_attempt)
        stub_look_up_leaving_unprocessed(
            stubber, first_attempt, partitions_at(partitions, [0]), partitions[4]
        )
        stub_creation_rejected_as_already_existing(stubber, second_attempt)
        stub_look_up_leaving_unprocessed(
            stubber, second_attempt, partitions_at(partitions, [1]), partitions[6]
        )
        stub_creation_rejected_as_already_existing(stubber, third_attempt)
        stub_look_up_leaving_unprocessed(
            stubber, third_attempt, partitions_at(partitions, [2]), partitions[5]
        )

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert failed_values_and_codes(raised.value) == [
            (partitions[3].values, ALREADY_EXISTS_CODE),
            (partitions[4].values, UNPROCESSED_KEYS_CODE),
            (partitions[5].values, UNPROCESSED_KEYS_CODE),
            (partitions[6].values, UNPROCESSED_KEYS_CODE),
            (partitions[7].values, ALREADY_EXISTS_CODE),
            (partitions[8].values, ALREADY_EXISTS_CODE),
        ]
        stubber.assert_no_pending_responses()

    def test_conflicts_when_the_table_is_gone_during_the_look_up_of_a_rejected_chunk(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        first_chunk = chunks_of(partitions, PARTITIONS_PER_CREATE_CALL)[0]
        stub_creation_rejected_as_already_existing(stubber, first_chunk)
        stubber.add_client_error(
            "batch_get_partition",
            "EntityNotFoundException",
            expected_params=lookup_parameters(values_of(first_chunk)),
        )

        with pytest.raises(CatalogConflict) as conflict:
            stubbed_catalog.create_partitions(catalog_table(), partitions)

        assert conflict.value.ref == INVENTORY
        assert error_code_of(conflict.value.__cause__) == "EntityNotFoundException"
        stubber.assert_no_pending_responses()


class TestGlueCatalogPartitionDeletion:
    def test_deletes_at_most_twenty_five_partitions_per_call(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        values = values_of(partitions_numbered(PARTITIONS_FOR_THREE_DELETE_CALLS))
        for batch in chunks_of(values, PARTITIONS_PER_DELETE_CALL):
            stubber.add_response(
                "batch_delete_partition", NO_ERRORS, deletion_parameters(batch)
            )

        stubbed_catalog.delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(
        "partition_count",
        [PARTITIONS_FOR_TWO_DELETE_CALLS, PARTITIONS_FOR_THREE_DELETE_CALLS],
    )
    def test_makes_no_further_call_when_the_table_is_gone_at_the_first_chunk(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, partition_count: int
    ) -> None:
        values = values_of(partitions_numbered(partition_count))
        first_chunk = chunks_of(values, PARTITIONS_PER_DELETE_CALL)[0]
        stubber.add_client_error(
            "batch_delete_partition",
            "EntityNotFoundException",
            expected_params=deletion_parameters(first_chunk),
        )

        stubbed_catalog.delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()

    def test_makes_no_further_call_when_the_table_is_gone_at_a_later_chunk(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        values = values_of(partitions_numbered(PARTITIONS_FOR_THREE_DELETE_CALLS))
        first_chunk, second_chunk, _ = chunks_of(values, PARTITIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_partition", NO_ERRORS, deletion_parameters(first_chunk)
        )
        stubber.add_client_error(
            "batch_delete_partition",
            "EntityNotFoundException",
            expected_params=deletion_parameters(second_chunk),
        )

        stubbed_catalog.delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()

    def test_drops_earlier_failures_when_the_table_is_gone_at_a_later_chunk(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        values = values_of(partitions_numbered(PARTITIONS_FOR_THREE_DELETE_CALLS))
        first_chunk, second_chunk, _ = chunks_of(values, PARTITIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_partition",
            {
                "Errors": [
                    entry_error(
                        first_chunk[2], "InternalServiceException", "try again later"
                    )
                ]
            },
            deletion_parameters(first_chunk),
        )
        stubber.add_client_error(
            "batch_delete_partition",
            "EntityNotFoundException",
            expected_params=deletion_parameters(second_chunk),
        )

        stubbed_catalog.delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()

    def test_deletes_each_requested_partition_once_in_request_order(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_delete_partition",
            NO_ERRORS,
            deletion_parameters([NOVEMBER, OCTOBER, DECEMBER]),
        )

        stubbed_catalog.delete_partitions(
            catalog_table(), [NOVEMBER, OCTOBER, NOVEMBER, DECEMBER, OCTOBER]
        )

        stubber.assert_no_pending_responses()

    def test_raises_one_batch_failure_after_deleting_the_remaining_chunks(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        values = values_of(partitions_numbered(30))
        first_chunk, second_chunk = chunks_of(values, PARTITIONS_PER_DELETE_CALL)
        stubber.add_response(
            "batch_delete_partition",
            {
                "Errors": [
                    entry_error(
                        first_chunk[2], "InternalServiceException", "try again later"
                    ),
                    entry_error(
                        first_chunk[3], "EntityNotFoundException", "Partition not found"
                    ),
                ]
            },
            deletion_parameters(first_chunk),
        )
        stubber.add_response(
            "batch_delete_partition",
            {
                "Errors": [
                    entry_error(second_chunk[1], "InvalidInputException", "bad values")
                ]
            },
            deletion_parameters(second_chunk),
        )

        with pytest.raises(PartitionBatchFailed) as raised:
            stubbed_catalog.delete_partitions(catalog_table(), values)

        assert raised.value.ref == INVENTORY
        assert raised.value.failures == (
            PartitionFailure(
                first_chunk[2], "InternalServiceException", "try again later"
            ),
            PartitionFailure(second_chunk[1], "InvalidInputException", "bad values"),
        )

    def test_partitions_that_are_not_found_are_not_deletion_failures(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "batch_delete_partition",
            {
                "Errors": [
                    entry_error(
                        OCTOBER, "EntityNotFoundException", "Partition not found"
                    )
                ]
            },
            deletion_parameters([OCTOBER, NOVEMBER]),
        )

        stubbed_catalog.delete_partitions(catalog_table(), [OCTOBER, NOVEMBER])

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("call_sizes", TWENTY_FIVE_PER_CALL_SIZES)
    def test_splits_deletions_exactly_at_twenty_five_partitions(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        call_sizes: tuple[int, ...],
    ) -> None:
        values = values_of(partitions_numbered(sum(call_sizes)))
        for batch in calls_of_sizes(values, call_sizes):
            stubber.add_response(
                "batch_delete_partition", NO_ERRORS, deletion_parameters(batch)
            )

        stubbed_catalog.delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()


class TestGlueCatalogEmptyRequests:
    @pytest.mark.parametrize("request_nothing", EMPTY_REQUESTS)
    def test_requesting_nothing_makes_no_call(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        request_nothing: CatalogOperation,
    ) -> None:
        request_nothing(stubbed_catalog)

        stubber.assert_no_pending_responses()


class TestGlueCatalogRequestScope:
    @pytest.mark.parametrize("call", STUBBED_CALLS)
    @pytest.mark.parametrize("catalog_id", CATALOG_IDS)
    def test_sends_the_catalog_id_only_when_one_is_configured(
        self,
        stubber: Stubber,
        stub_client: GlueClient,
        call: StubbedCall,
        catalog_id: str | None,
    ) -> None:
        stubber.add_response(
            call.method, call.response, with_catalog_id(call.parameters, catalog_id)
        )

        call.invoke(GlueCatalog(stub_client, catalog_id))

        stubber.assert_no_pending_responses()

    def test_sends_the_catalog_id_with_every_page_of_the_partition_listing(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        first_page = partition_parameters(ExcludeColumnSchema=True)
        second_page = partition_parameters(
            ExcludeColumnSchema=True, NextToken="second-page"
        )
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(OCTOBER)], "NextToken": "second-page"},
            with_catalog_id(first_page, CATALOG_ID),
        )
        stubber.add_response(
            "get_partitions",
            {"Partitions": [glue_partition(NOVEMBER)]},
            with_catalog_id(second_page, CATALOG_ID),
        )

        listing = GlueCatalog(stub_client, CATALOG_ID).list_partitions(catalog_table())

        assert list(listing) == [partition(OCTOBER), partition(NOVEMBER)]

    def test_sends_the_catalog_id_with_every_lookup_chunk_and_retry(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        requested = values_of(partitions_numbered(PARTITIONS_PER_LOOKUP_CALL + 1))
        first_chunk, second_chunk = chunks_of(requested, PARTITIONS_PER_LOOKUP_CALL)
        deferred = first_chunk[-1]
        stubber.add_response(
            "batch_get_partition",
            lookup_response(first_chunk[:-1], unprocessed=[deferred]),
            with_catalog_id(lookup_parameters(first_chunk), CATALOG_ID),
        )
        stubber.add_response(
            "batch_get_partition",
            lookup_response([deferred]),
            with_catalog_id(lookup_parameters([deferred]), CATALOG_ID),
        )
        stubber.add_response(
            "batch_get_partition",
            lookup_response(second_chunk),
            with_catalog_id(lookup_parameters(second_chunk), CATALOG_ID),
        )

        found = GlueCatalog(stub_client, CATALOG_ID).get_partitions(
            catalog_table(), requested
        )

        assert list(found) == requested

    def test_sends_the_catalog_id_with_every_creation_chunk(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        partitions = partitions_numbered(PARTITIONS_PER_CREATE_CALL + 1)
        for batch in chunks_of(partitions, PARTITIONS_PER_CREATE_CALL):
            stubber.add_response(
                "batch_create_partition",
                NO_ERRORS,
                with_catalog_id(creation_parameters(batch), CATALOG_ID),
            )

        GlueCatalog(stub_client, CATALOG_ID).create_partitions(
            catalog_table(), partitions
        )

        stubber.assert_no_pending_responses()

    def test_sends_the_catalog_id_with_every_deletion_chunk(
        self, stubber: Stubber, stub_client: GlueClient
    ) -> None:
        values = values_of(partitions_numbered(PARTITIONS_PER_DELETE_CALL + 1))
        for batch in chunks_of(values, PARTITIONS_PER_DELETE_CALL):
            stubber.add_response(
                "batch_delete_partition",
                NO_ERRORS,
                with_catalog_id(deletion_parameters(batch), CATALOG_ID),
            )

        GlueCatalog(stub_client, CATALOG_ID).delete_partitions(catalog_table(), values)

        stubber.assert_no_pending_responses()


def stamped_by_another_writer(table: CatalogTable) -> CatalogTable:
    return replace(
        table, parameters={**table.parameters, CHANGE_ID_PARAMETER: EXTERNAL_CHANGE_ID}
    )


def create_inventory_stamped(client: GlueClient, change_id: str) -> None:
    client.create_table(
        DatabaseName=DATABASE,
        TableInput=stamped(table_input(INVENTORY_COLUMNS), change_id),
    )


class TestGlueCatalogStampedCreation:
    def test_stamps_the_change_id_in_the_same_call_as_the_partition_index(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "create_table",
            {},
            {
                "DatabaseName": DATABASE,
                "TableInput": stamped(created_table_input()),
                "PartitionIndexes": [
                    {"Keys": ["year", "month"], "IndexName": "by_year_month"}
                ],
            },
        )

        stubbed_catalog.create_table(
            replace(new_table(), partition_index=YEAR_MONTH_INDEX), change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_replaces_a_stamp_carried_by_the_new_table(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        carried = replace(
            new_table(),
            parameters={**TABLE_PARAMETERS, CHANGE_ID_PARAMETER: EXTERNAL_CHANGE_ID},
        )
        stubber.add_response("create_table", {}, STAMPED_CREATION.parameters)

        stubbed_catalog.create_table(carried, change_id=CHANGE_ID)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_the_request_is_unchanged(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        stubber.add_response(
            "create_table",
            {},
            {"DatabaseName": DATABASE, "TableInput": created_table_input()},
        )

        stubbed_catalog.create_table(new_table(), **no_change_id)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_a_stamp_carried_by_the_new_table_is_sent_verbatim(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        carried = replace(
            new_table(),
            parameters={**TABLE_PARAMETERS, CHANGE_ID_PARAMETER: EXTERNAL_CHANGE_ID},
        )
        stubber.add_response(
            "create_table",
            {},
            {
                "DatabaseName": DATABASE,
                "TableInput": stamped(created_table_input(), EXTERNAL_CHANGE_ID),
            },
        )

        stubbed_catalog.create_table(carried, **no_change_id)

        stubber.assert_no_pending_responses()


class TestGlueCatalogStampedSchemaUpdate:
    def test_replaces_the_stamp_in_the_snapshot(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot = stamped(table_input(INVENTORY_COLUMNS), EXTERNAL_CHANGE_ID)
        stubber.add_response("update_table", {}, STAMPED_UPDATE.parameters)

        stubbed_catalog.update_schema(
            catalog_table(snapshot), SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_replaces_a_stamp_in_the_parameters_of_the_base_table(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response("update_table", {}, STAMPED_UPDATE.parameters)

        stubbed_catalog.update_schema(
            stamped_by_another_writer(catalog_table()),
            SCHEMA_WITH_QUANTITY,
            change_id=CHANGE_ID,
        )

        stubber.assert_no_pending_responses()

    def test_adds_the_stamp_to_a_snapshot_without_parameters(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot = without_parameters(table_input(INVENTORY_COLUMNS))
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                stamped(without_parameters(table_input(COLUMNS_WITH_QUANTITY)))
            ),
        )

        stubbed_catalog.update_schema(
            catalog_table(snapshot), SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_sends_no_version_for_a_table_without_one(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(stamped(table_input(COLUMNS_WITH_QUANTITY)), None),
        )

        stubbed_catalog.update_schema(
            catalog_table(version_id=None), SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_a_schema_that_changes_nothing_still_writes_the_stamp(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(stamped(table_input(INVENTORY_COLUMNS))),
        )

        stubbed_catalog.update_schema(catalog_table(), SCHEMA, change_id=CHANGE_ID)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize(("library", "stored", "written"), SERDE_CASES)
    def test_stamps_beside_the_derived_serde_parameters(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        library: str,
        stored: Mapping[str, str],
        written: Mapping[str, str],
    ) -> None:
        stubber.add_response(
            "get_table",
            {
                "Table": glue_table(
                    with_serde(table_input(INVENTORY_COLUMNS), library, stored)
                )
            },
            {"DatabaseName": DATABASE, "Name": INVENTORY.name},
        )
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                stamped(
                    with_serde(table_input(COLUMNS_WITH_QUANTITY), library, written)
                )
            ),
        )
        table = existing_table(stubbed_catalog)

        stubbed_catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_the_request_is_unchanged(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(COLUMNS_WITH_QUANTITY))
        )

        stubbed_catalog.update_schema(
            catalog_table(), SCHEMA_WITH_QUANTITY, **no_change_id
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_the_stamp_in_the_snapshot_is_sent_verbatim(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        snapshot = stamped(table_input(INVENTORY_COLUMNS), EXTERNAL_CHANGE_ID)
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                stamped(table_input(COLUMNS_WITH_QUANTITY), EXTERNAL_CHANGE_ID)
            ),
        )

        stubbed_catalog.update_schema(
            catalog_table(snapshot), SCHEMA_WITH_QUANTITY, **no_change_id
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogStampedRestore:
    def test_replaces_the_stamp_in_the_snapshot(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot = stamped(table_input(EARLIER_COLUMNS), EXTERNAL_CHANGE_ID)
        stubber.add_response("update_table", {}, STAMPED_RESTORE.parameters)

        stubbed_catalog.restore(
            catalog_table(), snapshot_text(snapshot), change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_replaces_a_stamp_in_the_parameters_of_the_base_table(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response("update_table", {}, STAMPED_RESTORE.parameters)

        stubbed_catalog.restore(
            stamped_by_another_writer(catalog_table()),
            snapshot_text(table_input(EARLIER_COLUMNS)),
            change_id=CHANGE_ID,
        )

        stubber.assert_no_pending_responses()

    def test_adds_the_stamp_to_a_snapshot_without_parameters(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        snapshot = without_parameters(table_input(EARLIER_COLUMNS))
        stubber.add_response("update_table", {}, update_parameters(stamped(snapshot)))

        stubbed_catalog.restore(
            catalog_table(), snapshot_text(snapshot), change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    def test_sends_no_version_for_a_table_without_one(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog
    ) -> None:
        stubber.add_response(
            "update_table",
            {},
            update_parameters(stamped(table_input(EARLIER_COLUMNS)), None),
        )

        stubbed_catalog.restore(
            catalog_table(version_id=None),
            snapshot_text(table_input(EARLIER_COLUMNS)),
            change_id=CHANGE_ID,
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_the_stamp_of_the_snapshot_comes_back(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        snapshot = stamped(table_input(EARLIER_COLUMNS), EXTERNAL_CHANGE_ID)
        base = replace(
            catalog_table(),
            parameters={**TABLE_PARAMETERS, CHANGE_ID_PARAMETER: LATER_CHANGE_ID},
        )
        stubber.add_response("update_table", {}, update_parameters(snapshot))

        stubbed_catalog.restore(base, snapshot_text(snapshot), **no_change_id)

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("no_change_id", NO_CHANGE_ID_ARGUMENTS)
    def test_without_a_change_id_a_snapshot_without_a_stamp_sends_none(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        no_change_id: dict[str, None],
    ) -> None:
        stubber.add_response(
            "update_table", {}, update_parameters(table_input(EARLIER_COLUMNS))
        )

        stubbed_catalog.restore(
            stamped_by_another_writer(catalog_table()),
            snapshot_text(table_input(EARLIER_COLUMNS)),
            **no_change_id,
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogBlankChangeId:
    @pytest.mark.parametrize("write", STAMPED_WRITES)
    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    def test_is_refused_before_any_request(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        write: Callable[[GlueCatalog, str], None],
        blank: str,
    ) -> None:
        with pytest.raises(CatalogError) as refused:
            write(stubbed_catalog, blank)

        assert not isinstance(refused.value, CorruptSnapshot)
        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("operation", STAMPED_SNAPSHOT_OPERATIONS)
    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    def test_is_refused_as_a_caller_error_even_for_a_corrupt_snapshot(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        operation: Callable[[GlueCatalog, CatalogTable, str, str], None],
        blank: str,
    ) -> None:
        with pytest.raises(CatalogError) as refused:
            operation(stubbed_catalog, catalog_table(), "not json", blank)

        assert not isinstance(refused.value, CorruptSnapshot)
        stubber.assert_no_pending_responses()


class TestGlueCatalogStampedCorruptSnapshots:
    @pytest.mark.parametrize("operation", STAMPED_SNAPSHOT_OPERATIONS)
    @pytest.mark.parametrize("members", SNAPSHOTS_REJECTED_WITH_A_STAMP)
    def test_a_snapshot_that_glue_would_reject_is_corrupt_and_sends_no_update(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        operation: Callable[[GlueCatalog, CatalogTable, str, str], None],
        members: JsonObject,
    ) -> None:
        with pytest.raises(CorruptSnapshot) as raised:
            operation(
                stubbed_catalog, catalog_table(), snapshot_text(members), CHANGE_ID
            )

        assert raised.value.__cause__ is not None
        stubber.assert_no_pending_responses()


class TestGlueCatalogStampValue:
    @pytest.mark.parametrize("call", PADDED_CALLS)
    def test_a_padded_change_id_is_stamped_verbatim(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, call: StubbedCall
    ) -> None:
        stubber.add_response(call.method, call.response, call.parameters)

        call.invoke(stubbed_catalog)

        stubber.assert_no_pending_responses()


class TestGlueCatalogStampBesideOtherParameters:
    @pytest.mark.parametrize("parameters", PARAMETERS_BESIDE_THE_STAMP)
    def test_creation_stamps_beside_them(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        parameters: Mapping[str, str],
    ) -> None:
        stubber.add_response(
            "create_table",
            {},
            {
                "DatabaseName": DATABASE,
                "TableInput": {
                    **created_table_input(),
                    "Parameters": {**parameters, CHANGE_ID_PARAMETER: CHANGE_ID},
                },
            },
        )

        stubbed_catalog.create_table(
            replace(new_table(), parameters=parameters), change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("parameters", PARAMETERS_BESIDE_THE_STAMP)
    def test_schema_update_stamps_beside_those_of_the_snapshot(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        parameters: Mapping[str, str],
    ) -> None:
        snapshot: TableInputTypeDef = {
            **table_input(INVENTORY_COLUMNS),
            "Parameters": dict(parameters),
        }
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                {
                    **table_input(COLUMNS_WITH_QUANTITY),
                    "Parameters": {**parameters, CHANGE_ID_PARAMETER: CHANGE_ID},
                }
            ),
        )

        stubbed_catalog.update_schema(
            catalog_table(snapshot), SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()

    @pytest.mark.parametrize("parameters", PARAMETERS_BESIDE_THE_STAMP)
    def test_restore_stamps_beside_those_of_the_snapshot(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        parameters: Mapping[str, str],
    ) -> None:
        snapshot: TableInputTypeDef = {
            **table_input(EARLIER_COLUMNS),
            "Parameters": dict(parameters),
        }
        stubber.add_response(
            "update_table",
            {},
            update_parameters(
                {
                    **snapshot,
                    "Parameters": {**parameters, CHANGE_ID_PARAMETER: CHANGE_ID},
                }
            ),
        )

        stubbed_catalog.restore(
            catalog_table(), snapshot_text(snapshot), change_id=CHANGE_ID
        )

        stubber.assert_no_pending_responses()


class TestGlueCatalogStampedConflicts:
    @pytest.mark.parametrize(("call", "code"), STAMPED_CONFLICTS)
    def test_a_refused_stamped_write_is_a_catalog_conflict(
        self,
        stubber: Stubber,
        stubbed_catalog: GlueCatalog,
        call: StubbedCall,
        code: str,
    ) -> None:
        stubber.add_client_error(call.method, code, expected_params=call.parameters)

        with pytest.raises(CatalogConflict) as conflict:
            call.invoke(stubbed_catalog)

        assert conflict.value.ref == INVENTORY


class TestGlueCatalogStampOnMoto:
    def test_schema_update_stores_the_columns_and_the_stamp_together(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        moto_client.create_table(
            DatabaseName=DATABASE, TableInput=table_input(INVENTORY_COLUMNS)
        )

        moto_catalog.update_schema(
            existing_table(moto_catalog), SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID
        )

        assert stored_members(moto_client) == stamped(
            table_input(COLUMNS_WITH_QUANTITY)
        )
        assert existing_table(moto_catalog).change_id == CHANGE_ID

    def test_snapshot_of_a_stamped_table_carries_the_stamp(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        create_inventory_stamped(moto_client, EXTERNAL_CHANGE_ID)

        table = existing_table(moto_catalog)

        assert table.change_id == EXTERNAL_CHANGE_ID
        assert table.snapshot == snapshot_text(
            stamped(table_input(INVENTORY_COLUMNS), EXTERNAL_CHANGE_ID)
        )

    def test_restore_stores_every_member_of_the_snapshot_beside_the_stamp(
        self, moto_client: GlueClient, moto_catalog: GlueCatalog
    ) -> None:
        create_inventory_stamped(moto_client, EXTERNAL_CHANGE_ID)
        earlier = existing_table(moto_catalog)
        moto_catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY, change_id=CHANGE_ID)

        moto_catalog.restore(
            existing_table(moto_catalog), earlier.snapshot, change_id=LATER_CHANGE_ID
        )

        assert stored_members(moto_client) == stamped(
            table_input(INVENTORY_COLUMNS), LATER_CHANGE_ID
        )

    @pytest.mark.parametrize("rewrite", STAMPED_REWRITES)
    def test_concurrent_modification_conflicts_after_one_attempt_and_keeps_the_stamp(
        self,
        moto_client: GlueClient,
        moto_catalog: GlueCatalog,
        rewrite: Callable[[GlueCatalog, CatalogTable], None],
    ) -> None:
        create_inventory_stamped(moto_client, EXTERNAL_CHANGE_ID)
        table = existing_table(moto_catalog)
        hook = UpdateTableConflictHook(moto_client)
        hook.arm()

        with pytest.raises(CatalogConflict) as conflict:
            rewrite(moto_catalog, table)

        assert conflict.value.ref == INVENTORY
        assert hook.attempts == 1
        assert stored_members(moto_client) == stamped(
            table_input(INVENTORY_COLUMNS), EXTERNAL_CHANGE_ID
        )
        assert existing_table(moto_catalog) == table
        assert table.change_id == EXTERNAL_CHANGE_ID


class TestGlueCatalogUnexpectedFailures:
    @pytest.mark.parametrize("call", STUBBED_CALLS)
    def test_aws_failures_outside_the_port_contract_propagate_unchanged(
        self, stubber: Stubber, stubbed_catalog: GlueCatalog, call: StubbedCall
    ) -> None:
        stubber.add_client_error(
            call.method, "AccessDeniedException", expected_params=call.parameters
        )

        with pytest.raises(ClientError) as raised:
            call.invoke(stubbed_catalog)

        assert raised.value.response["Error"]["Code"] == "AccessDeniedException"
