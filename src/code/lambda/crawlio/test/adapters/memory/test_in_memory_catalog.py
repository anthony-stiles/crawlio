import json
from collections.abc import Callable, Mapping
from dataclasses import replace

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    OWNER_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
    CorruptSnapshot,
    NewTable,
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
from hypothesis import given
from hypothesis import strategies as st

from ...contracts.catalog_contract import (
    BUCKET,
    DECEMBER,
    DEPLOYMENT,
    FIRST_CHANGE_ID,
    ID_COMMENT,
    INVENTORY,
    NOVEMBER,
    OCTOBER,
    PARQUET_FORMAT,
    PARTITION_KEYS,
    RATES,
    SCHEMA,
    SCHEMA_WITH_QUANTITY,
    SCHEMA_WITH_SUPPLIER,
    SECOND_CHANGE_ID,
    TABLE_PARAMETERS,
    TABLE_REVISIONS,
    CatalogContract,
    PartitionDescriptor,
    TableDefinition,
    TableRevision,
    create_inventory,
    create_stamped_inventory,
    existing_table,
    listed_partitions,
    new_table,
    parameters_stamped_with,
    partition,
    table_location,
)

YEAR_MONTH_INDEX = PartitionIndex("by_year_month", PARTITION_KEYS)
CSV_FORMAT = StorageFormat(
    "org.apache.hadoop.mapred.TextInputFormat",
    "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
    "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe",
    {"field.delim": ",", "serialization.format": ","},
)
CSV_TABLE = NewTable(
    INVENTORY,
    Schema((Column.of("code", "string", "internal code"),)),
    ("day",),
    S3Location(BUCKET, "archive/inventory/"),
    CSV_FORMAT,
    {OWNER_PARAMETER: DEPLOYMENT, "classification": "csv"},
)
FIRST_ORDER = {"alpha": "1", "beta": "2"}
SECOND_ORDER = {"beta": "2", "alpha": "1"}
OPENX_FORMAT = StorageFormat(
    "org.apache.hadoop.mapred.TextInputFormat",
    "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
    "org.openx.data.jsonserde.JsonSerDe",
    {"ignore.malformed.json": "true", "case.insensitive": "false"},
)
OPENX_FORMAT_WITH_STALE_PATHS = replace(
    OPENX_FORMAT,
    serde_parameters={**OPENX_FORMAT.serde_parameters, "paths": "legacy,id"},
)
PARQUET_FORMAT_WITH_PATHS_PARAMETER = replace(
    PARQUET_FORMAT,
    serde_parameters={**PARQUET_FORMAT.serde_parameters, "paths": "legacy,id"},
)
PATHS_AFTER_QUANTITY_ADDED = "id,price,tags,quantity"
OPENX_FORMATS = [
    pytest.param(OPENX_FORMAT, id="no-paths-parameter"),
    pytest.param(OPENX_FORMAT_WITH_STALE_PATHS, id="stale-paths-parameter"),
]
FORMATS_WITHOUT_PATHS = [
    pytest.param(
        PARQUET_FORMAT_WITH_PATHS_PARAMETER, id="parquet-with-paths-parameter"
    ),
    pytest.param(CSV_FORMAT, id="lazy-simple"),
]
SNAPSHOT_FRAGMENTS = [
    pytest.param(ID_COMMENT, id="column-comment"),
    pytest.param("price", id="column-name"),
    pytest.param("decimal(10,2)", id="column-type"),
    pytest.param("array<string>", id="nested-column-type"),
    pytest.param("month", id="partition-key"),
    pytest.param(table_location(INVENTORY).uri, id="location"),
    pytest.param(PARQUET_FORMAT.input_format, id="input-format"),
    pytest.param(PARQUET_FORMAT.output_format, id="output-format"),
    pytest.param(PARQUET_FORMAT.serde_library, id="serde-library"),
    pytest.param("serialization.format", id="serde-parameter"),
    pytest.param(OWNER_PARAMETER, id="owner-parameter"),
    pytest.param("classification", id="table-parameter"),
]

TableOperation = Callable[[Catalog, CatalogTable], None]
PartitionWrite = Callable[[Catalog, CatalogTable, PartitionValues], None]
DEFAULT_PARTITION_ERROR_CODE = "InternalServiceException"
THROTTLING_ERROR_CODE = "ThrottlingException"

SKU_COLUMN: dict[str, object] = {"name": "sku", "type": "string", "comment": None}
PARQUET_FORMAT_DOCUMENT: dict[str, object] = {
    "input_format": PARQUET_FORMAT.input_format,
    "output_format": PARQUET_FORMAT.output_format,
    "serde_library": PARQUET_FORMAT.serde_library,
    "serde_parameters": {},
}
DEFINITION_KEYS = [
    "columns",
    "partition_keys",
    "location",
    "storage_format",
    "parameters",
]
UNUSABLE_DEFINITION_VALUES = [
    pytest.param("columns", "sku", id="columns-not-a-list"),
    pytest.param("columns", None, id="columns-null"),
    pytest.param("columns", ["sku"], id="column-not-an-object"),
    pytest.param(
        "columns", [{"type": "string", "comment": None}], id="column-without-a-name"
    ),
    pytest.param("columns", [{**SKU_COLUMN, "name": 5}], id="column-name-not-text"),
    pytest.param("columns", [{**SKU_COLUMN, "name": " "}], id="column-name-blank"),
    pytest.param("columns", [{**SKU_COLUMN, "type": 5}], id="column-type-not-text"),
    pytest.param(
        "columns", [{**SKU_COLUMN, "type": "nonsense"}], id="column-type-unknown"
    ),
    pytest.param("columns", [SKU_COLUMN, SKU_COLUMN], id="repeated-column"),
    pytest.param("partition_keys", "year", id="partition-keys-not-a-list"),
    pytest.param("partition_keys", None, id="partition-keys-null"),
    pytest.param("partition_keys", ["year", "year"], id="repeated-partition-key"),
    pytest.param("partition_keys", ["id"], id="partition-key-that-is-a-column"),
    pytest.param("location", "inventory/", id="location-not-an-s3-uri"),
    pytest.param("location", "s3://", id="location-without-a-bucket"),
    pytest.param("location", 5, id="location-not-text"),
    pytest.param("storage_format", None, id="storage-format-null"),
    pytest.param("storage_format", {}, id="storage-format-without-fields"),
    pytest.param(
        "storage_format",
        {**PARQUET_FORMAT_DOCUMENT, "input_format": 5},
        id="storage-format-field-not-text",
    ),
    pytest.param("parameters", None, id="parameters-null"),
    pytest.param("parameters", "owner", id="parameters-not-an-object"),
    pytest.param("parameters", {"classification": 5}, id="parameter-value-not-text"),
]


def memory_catalog() -> InMemoryCatalog:
    return InMemoryCatalog()


def update_schema(catalog: Catalog, table: CatalogTable) -> None:
    catalog.update_schema(table, SCHEMA_WITH_QUANTITY)


def restore_own_snapshot(catalog: Catalog, table: CatalogTable) -> None:
    catalog.restore(table, table.snapshot)


def create_partition_at(
    catalog: Catalog, table: CatalogTable, values: PartitionValues
) -> None:
    catalog.create_partitions(table, [partition(values)])


def delete_partition_at(
    catalog: Catalog, table: CatalogTable, values: PartitionValues
) -> None:
    catalog.delete_partitions(table, [values])


def version_number(table: CatalogTable) -> int:
    assert table.version_id is not None

    return int(table.version_id)


def snapshot_parameters(table: CatalogTable) -> dict[str, str]:
    parameters: dict[str, str] = json.loads(table.snapshot)["parameters"]

    return parameters


def snapshot_with(table: CatalogTable, key: str, value: object) -> str:
    document: dict[str, object] = json.loads(table.snapshot)
    document[key] = value

    return json.dumps(document)


def snapshot_without(table: CatalogTable, key: str) -> str:
    document: dict[str, object] = json.loads(table.snapshot)
    del document[key]

    return json.dumps(document)


def table_with_parameter_order(
    parameters: Mapping[str, str], serde_parameters: Mapping[str, str]
) -> NewTable:
    return replace(
        new_table(),
        parameters=parameters,
        storage_format=replace(PARQUET_FORMAT, serde_parameters=serde_parameters),
    )


def table_stored_as(storage_format: StorageFormat) -> NewTable:
    return replace(new_table(), storage_format=storage_format)


def paths_of(table: CatalogTable) -> str | None:
    return table.storage_format.serde_parameters.get("paths")


UPDATING_OPERATIONS = [
    pytest.param(update_schema, id="update-schema"),
    pytest.param(restore_own_snapshot, id="restore"),
]
FAILING_PARTITION_WRITES = [
    pytest.param(create_partition_at, DECEMBER, id="create"),
    pytest.param(delete_partition_at, OCTOBER, id="delete"),
]


class TestInMemoryCatalog(CatalogContract):
    @pytest.fixture
    def catalog(self) -> Catalog:
        return memory_catalog()

    def stored_partition_descriptor(
        self, catalog: Catalog, ref: TableRef, values: PartitionValues
    ) -> PartitionDescriptor:
        assert isinstance(catalog, InMemoryCatalog)
        stored = catalog.partition_descriptor(ref, values)

        return PartitionDescriptor(
            stored.schema, stored.storage_format, stored.location
        )

    def arrange_partition_write_failure(
        self, catalog: Catalog, values: PartitionValues
    ) -> None:
        assert isinstance(catalog, InMemoryCatalog)
        catalog.fail_next_partition_write(values)


class TestCatalogConflict:
    def test_names_the_table_that_conflicted(self) -> None:
        conflict = CatalogConflict(INVENTORY)

        assert conflict.ref == INVENTORY
        assert INVENTORY.qualified_name in str(conflict)


class TestPartitionBatchFailed:
    def test_keeps_the_table_and_the_failures(self) -> None:
        failures = (
            PartitionFailure(OCTOBER, DEFAULT_PARTITION_ERROR_CODE, "internal error"),
            PartitionFailure(DECEMBER, THROTTLING_ERROR_CODE, "rate exceeded"),
        )

        batch_failure = PartitionBatchFailed(INVENTORY, failures)

        assert batch_failure.ref == INVENTORY
        assert batch_failure.failures == failures

    def test_names_the_table_and_every_failed_value(self) -> None:
        failures = (
            PartitionFailure(OCTOBER, DEFAULT_PARTITION_ERROR_CODE, "internal error"),
            PartitionFailure(DECEMBER, THROTTLING_ERROR_CODE, "rate exceeded"),
        )

        message = str(PartitionBatchFailed(INVENTORY, failures))

        assert INVENTORY.qualified_name in message
        assert "10" in message
        assert "12" in message

    def test_keeps_the_details_of_a_failure(self) -> None:
        failure = PartitionFailure(OCTOBER, THROTTLING_ERROR_CODE, "rate exceeded")

        assert failure.values == OCTOBER
        assert failure.error_code == THROTTLING_ERROR_CODE
        assert failure.message == "rate exceeded"

    def test_failures_with_the_same_details_are_equal(self) -> None:
        first = PartitionFailure(OCTOBER, THROTTLING_ERROR_CODE, "rate exceeded")
        second = PartitionFailure(OCTOBER, THROTTLING_ERROR_CODE, "rate exceeded")

        assert first == second
        assert first != PartitionFailure(
            NOVEMBER, THROTTLING_ERROR_CODE, "rate exceeded"
        )


class TestInMemoryCatalogOneShotPartitionFailure:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()
        self.table = create_inventory(self.catalog)
        self.catalog.create_partitions(self.table, [partition(OCTOBER)])

    @pytest.mark.parametrize(("write", "values"), FAILING_PARTITION_WRITES)
    def test_reports_the_internal_service_exception_by_default(
        self, write: PartitionWrite, values: PartitionValues
    ) -> None:
        self.catalog.fail_next_partition_write(values)

        with pytest.raises(PartitionBatchFailed) as failed:
            write(self.catalog, self.table, values)

        (failure,) = failed.value.failures
        assert failure.values == values
        assert failure.error_code == DEFAULT_PARTITION_ERROR_CODE

    @pytest.mark.parametrize(("write", "values"), FAILING_PARTITION_WRITES)
    def test_reports_the_error_code_it_was_given(
        self, write: PartitionWrite, values: PartitionValues
    ) -> None:
        self.catalog.fail_next_partition_write(values, error_code=THROTTLING_ERROR_CODE)

        with pytest.raises(PartitionBatchFailed) as failed:
            write(self.catalog, self.table, values)

        (failure,) = failed.value.failures
        assert failure.error_code == THROTTLING_ERROR_CODE

    @pytest.mark.parametrize(("write", "values"), FAILING_PARTITION_WRITES)
    def test_explains_the_failure(
        self, write: PartitionWrite, values: PartitionValues
    ) -> None:
        self.catalog.fail_next_partition_write(values)

        with pytest.raises(PartitionBatchFailed) as failed:
            write(self.catalog, self.table, values)

        (failure,) = failed.value.failures
        assert failure.message.strip()

    @pytest.mark.parametrize(("write", "values"), FAILING_PARTITION_WRITES)
    def test_fails_only_the_next_write(
        self, write: PartitionWrite, values: PartitionValues
    ) -> None:
        self.catalog.fail_next_partition_write(values)
        with pytest.raises(PartitionBatchFailed):
            write(self.catalog, self.table, values)

        write(self.catalog, self.table, values)

    def test_a_retried_creation_creates_the_partition(self) -> None:
        self.catalog.fail_next_partition_write(DECEMBER)
        with pytest.raises(PartitionBatchFailed):
            create_partition_at(self.catalog, self.table, DECEMBER)

        create_partition_at(self.catalog, self.table, DECEMBER)

        assert listed_partitions(self.catalog, self.table) == {
            partition(OCTOBER),
            partition(DECEMBER),
        }

    def test_a_retried_deletion_deletes_the_partition(self) -> None:
        self.catalog.fail_next_partition_write(OCTOBER)
        with pytest.raises(PartitionBatchFailed):
            delete_partition_at(self.catalog, self.table, OCTOBER)

        delete_partition_at(self.catalog, self.table, OCTOBER)

        assert listed_partitions(self.catalog, self.table) == set()

    def test_one_failure_serves_one_write_whichever_kind_comes_first(self) -> None:
        self.catalog.fail_next_partition_write(OCTOBER)
        with pytest.raises(PartitionBatchFailed):
            delete_partition_at(self.catalog, self.table, OCTOBER)

        create_partition_at(self.catalog, self.table, OCTOBER)
        delete_partition_at(self.catalog, self.table, OCTOBER)

        assert listed_partitions(self.catalog, self.table) == set()

    @pytest.mark.parametrize(("write", "values"), FAILING_PARTITION_WRITES)
    def test_other_operations_do_not_use_up_the_failure(
        self, write: PartitionWrite, values: PartitionValues
    ) -> None:
        self.catalog.fail_next_partition_write(values)

        self.catalog.get_table(INVENTORY)
        self.catalog.create_table(new_table(RATES))
        self.catalog.get_partitions(self.table, [OCTOBER])
        list(self.catalog.list_partitions(self.table))

        with pytest.raises(PartitionBatchFailed):
            write(self.catalog, self.table, values)


class TestInMemoryCatalogOneShotConflict:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()
        self.table = create_inventory(self.catalog)

    @pytest.mark.parametrize("operation", UPDATING_OPERATIONS)
    def test_next_update_conflicts_even_for_a_current_table(
        self, operation: TableOperation
    ) -> None:
        self.catalog.fail_next_update_with_conflict()

        with pytest.raises(CatalogConflict) as conflict:
            operation(self.catalog, self.table)

        assert conflict.value.ref == INVENTORY

    @pytest.mark.parametrize("operation", UPDATING_OPERATIONS)
    def test_conflicting_update_changes_nothing(
        self, operation: TableOperation
    ) -> None:
        self.catalog.fail_next_update_with_conflict()

        with pytest.raises(CatalogConflict):
            operation(self.catalog, self.table)

        assert existing_table(self.catalog) == self.table

    @pytest.mark.parametrize("following", UPDATING_OPERATIONS)
    @pytest.mark.parametrize("failing", UPDATING_OPERATIONS)
    def test_conflict_happens_once_whatever_the_operations(
        self, failing: TableOperation, following: TableOperation
    ) -> None:
        self.catalog.fail_next_update_with_conflict()
        with pytest.raises(CatalogConflict):
            failing(self.catalog, self.table)

        following(self.catalog, self.table)

        assert existing_table(self.catalog) != self.table

    def test_other_operations_do_not_use_up_the_conflict(self) -> None:
        self.catalog.fail_next_update_with_conflict()

        self.catalog.get_table(INVENTORY)
        self.catalog.create_table(new_table(RATES))
        self.catalog.create_partitions(self.table, [partition(OCTOBER)])
        self.catalog.get_partitions(self.table, [OCTOBER])
        list(self.catalog.list_partitions(self.table))
        self.catalog.delete_partitions(self.table, [OCTOBER])

        with pytest.raises(CatalogConflict):
            update_schema(self.catalog, self.table)


class TestInMemoryCatalogListingWhileChanging:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()
        self.table = create_inventory(self.catalog)

    def test_partitions_can_be_deleted_while_listing(self) -> None:
        created = [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
        self.catalog.create_partitions(self.table, created)
        visited: set[CatalogPartition] = set()

        for listed in self.catalog.list_partitions(self.table):
            self.catalog.delete_partitions(self.table, [listed.values])
            visited.add(listed)

        assert visited == set(created)
        assert listed_partitions(self.catalog, self.table) == set()


class TestInMemoryCatalogPartitionIndexes:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()

    def test_records_the_index_of_a_created_table(self) -> None:
        self.catalog.create_table(
            replace(new_table(), partition_index=YEAR_MONTH_INDEX)
        )

        assert self.catalog.partition_indexes(INVENTORY) == (YEAR_MONTH_INDEX,)

    def test_records_nothing_for_a_table_without_an_index(self) -> None:
        self.catalog.create_table(new_table())

        assert self.catalog.partition_indexes(INVENTORY) == ()

    def test_keeps_the_index_of_each_table_apart(self) -> None:
        self.catalog.create_table(
            replace(new_table(), partition_index=YEAR_MONTH_INDEX)
        )
        self.catalog.create_table(new_table(RATES))

        assert self.catalog.partition_indexes(RATES) == ()

    def test_conflicting_creation_does_not_record_its_index(self) -> None:
        self.catalog.create_table(new_table())

        with pytest.raises(CatalogConflict):
            self.catalog.create_table(
                replace(new_table(), partition_index=YEAR_MONTH_INDEX)
            )

        assert self.catalog.partition_indexes(INVENTORY) == ()


class TestInMemoryCatalogVersionIds:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()

    def test_every_change_takes_the_next_number_of_the_table_counter(self) -> None:
        created = create_inventory(self.catalog)
        update_schema(self.catalog, created)
        updated = existing_table(self.catalog)
        restore_own_snapshot(self.catalog, updated)
        restored = existing_table(self.catalog)

        first = version_number(created)

        assert [version_number(updated), version_number(restored)] == [
            first + 1,
            first + 2,
        ]

    def test_each_table_counts_its_own_versions(self) -> None:
        inventory = create_inventory(self.catalog)
        update_schema(self.catalog, inventory)
        self.catalog.create_table(new_table(RATES))

        rates = existing_table(self.catalog, RATES)

        assert version_number(rates) == version_number(inventory)


class TestInMemoryCatalogStampedWrites:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()

    def test_a_stamped_creation_takes_the_version_of_an_unstamped_creation(
        self,
    ) -> None:
        stamped = create_stamped_inventory(self.catalog, FIRST_CHANGE_ID)
        self.catalog.create_table(new_table(RATES))

        assert version_number(stamped) == version_number(
            existing_table(self.catalog, RATES)
        )

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_a_stamped_revision_increments_the_version_exactly_once(
        self, revise: TableRevision
    ) -> None:
        table = create_inventory(self.catalog)

        revise(self.catalog, table, FIRST_CHANGE_ID)

        assert version_number(existing_table(self.catalog)) == version_number(table) + 1

    def test_the_snapshot_of_a_stamped_creation_carries_the_stamp(self) -> None:
        table = create_stamped_inventory(self.catalog, FIRST_CHANGE_ID)

        assert snapshot_parameters(table)[CHANGE_ID_PARAMETER] == FIRST_CHANGE_ID

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_the_snapshot_of_a_stamped_revision_carries_the_stamp(
        self, revise: TableRevision
    ) -> None:
        revise(self.catalog, create_inventory(self.catalog), FIRST_CHANGE_ID)

        stored = existing_table(self.catalog)

        assert snapshot_parameters(stored)[CHANGE_ID_PARAMETER] == FIRST_CHANGE_ID

    def test_the_snapshot_of_an_unstamped_table_carries_no_stamp(self) -> None:
        table = create_inventory(self.catalog)

        assert CHANGE_ID_PARAMETER not in snapshot_parameters(table)

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_a_conflicting_stamped_revision_changes_neither_schema_nor_stamp(
        self, revise: TableRevision
    ) -> None:
        table = create_stamped_inventory(self.catalog, FIRST_CHANGE_ID)
        self.catalog.fail_next_update_with_conflict()

        with pytest.raises(CatalogConflict):
            revise(self.catalog, table, SECOND_CHANGE_ID)

        stored = existing_table(self.catalog)
        assert stored == table
        assert stored.change_id == FIRST_CHANGE_ID

    def test_a_stamped_creation_does_not_use_up_the_conflict(self) -> None:
        table = create_inventory(self.catalog)
        self.catalog.fail_next_update_with_conflict()

        self.catalog.create_table(new_table(RATES), change_id=FIRST_CHANGE_ID)

        with pytest.raises(CatalogConflict):
            update_schema(self.catalog, table)

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_a_blank_change_id_does_not_use_up_the_conflict(
        self, revise: TableRevision
    ) -> None:
        table = create_stamped_inventory(self.catalog, FIRST_CHANGE_ID)
        self.catalog.fail_next_update_with_conflict()

        with pytest.raises(CatalogError):
            revise(self.catalog, table, " ")

        with pytest.raises(CatalogConflict):
            revise(self.catalog, table, SECOND_CHANGE_ID)

        assert existing_table(self.catalog) == table

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_the_snapshot_of_a_restamped_table_carries_only_the_new_stamp(
        self, revise: TableRevision
    ) -> None:
        stamped = create_stamped_inventory(self.catalog, FIRST_CHANGE_ID)

        revise(self.catalog, stamped, SECOND_CHANGE_ID)

        assert snapshot_parameters(existing_table(self.catalog)) == (
            parameters_stamped_with(SECOND_CHANGE_ID)
        )

    def test_a_stamped_creation_records_its_partition_index(self) -> None:
        self.catalog.create_table(
            replace(new_table(), partition_index=YEAR_MONTH_INDEX),
            change_id=FIRST_CHANGE_ID,
        )

        assert self.catalog.partition_indexes(INVENTORY) == (YEAR_MONTH_INDEX,)

    def test_a_blank_change_id_creates_no_table_and_records_no_partition_index(
        self,
    ) -> None:
        with pytest.raises(CatalogError):
            self.catalog.create_table(
                replace(new_table(), partition_index=YEAR_MONTH_INDEX),
                change_id=" ",
            )

        assert self.catalog.get_table(INVENTORY) is None
        assert self.catalog.partition_indexes(INVENTORY) == ()


class TestInMemoryCatalogCorruptDefinitions:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()
        self.table = create_inventory(self.catalog)

    @pytest.mark.parametrize(("key", "value"), UNUSABLE_DEFINITION_VALUES)
    def test_restore_of_a_definition_with_an_unusable_value_is_corrupt(
        self, key: str, value: object
    ) -> None:
        snapshot = snapshot_with(self.table, key, value)

        with pytest.raises(CorruptSnapshot):
            self.catalog.restore(self.table, snapshot)

        assert existing_table(self.catalog) == self.table

    @pytest.mark.parametrize("key", DEFINITION_KEYS)
    def test_restore_of_a_definition_missing_a_key_is_corrupt(self, key: str) -> None:
        snapshot = snapshot_without(self.table, key)

        with pytest.raises(CorruptSnapshot):
            self.catalog.restore(self.table, snapshot)

        assert existing_table(self.catalog) == self.table


class TestInMemoryCatalogOpenXPaths:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()

    @pytest.mark.parametrize("openx_format", OPENX_FORMATS)
    def test_update_schema_sets_paths_to_the_top_level_names_of_the_new_schema(
        self, openx_format: StorageFormat
    ) -> None:
        self.catalog.create_table(table_stored_as(openx_format))

        self.catalog.update_schema(existing_table(self.catalog), SCHEMA_WITH_QUANTITY)

        assert paths_of(existing_table(self.catalog)) == PATHS_AFTER_QUANTITY_ADDED

    @pytest.mark.parametrize("openx_format", OPENX_FORMATS)
    def test_update_schema_keeps_every_other_field_of_an_openx_table(
        self, openx_format: StorageFormat
    ) -> None:
        self.catalog.create_table(table_stored_as(openx_format))
        table = existing_table(self.catalog)

        self.catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert TableDefinition.of(existing_table(self.catalog)) == replace(
            TableDefinition.of(table),
            schema=SCHEMA_WITH_QUANTITY,
            storage_format=replace(
                OPENX_FORMAT,
                serde_parameters={
                    **OPENX_FORMAT.serde_parameters,
                    "paths": PATHS_AFTER_QUANTITY_ADDED,
                },
            ),
        )

    def test_update_schema_keeps_the_table_parameters_of_an_openx_table(self) -> None:
        self.catalog.create_table(table_stored_as(OPENX_FORMAT))

        self.catalog.update_schema(existing_table(self.catalog), SCHEMA_WITH_QUANTITY)

        assert dict(existing_table(self.catalog).parameters) == TABLE_PARAMETERS

    def test_each_update_derives_paths_from_the_schema_it_writes(self) -> None:
        self.catalog.create_table(table_stored_as(OPENX_FORMAT))
        self.catalog.update_schema(existing_table(self.catalog), SCHEMA_WITH_QUANTITY)

        self.catalog.update_schema(existing_table(self.catalog), SCHEMA)

        assert paths_of(existing_table(self.catalog)) == "id,price,tags"

    @pytest.mark.parametrize("storage_format", FORMATS_WITHOUT_PATHS)
    def test_update_schema_leaves_the_storage_format_of_other_serdes_unchanged(
        self, storage_format: StorageFormat
    ) -> None:
        self.catalog.create_table(table_stored_as(storage_format))

        self.catalog.update_schema(existing_table(self.catalog), SCHEMA_WITH_QUANTITY)

        assert existing_table(self.catalog).storage_format == storage_format

    def test_stale_update_leaves_paths_unchanged(self) -> None:
        self.catalog.create_table(table_stored_as(OPENX_FORMAT))
        stale = existing_table(self.catalog)
        self.catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)

        with pytest.raises(CatalogConflict):
            self.catalog.update_schema(stale, SCHEMA_WITH_SUPPLIER)

        assert paths_of(existing_table(self.catalog)) == PATHS_AFTER_QUANTITY_ADDED

    @pytest.mark.parametrize("openx_format", OPENX_FORMATS)
    def test_create_table_stores_the_storage_format_as_given(
        self, openx_format: StorageFormat
    ) -> None:
        self.catalog.create_table(table_stored_as(openx_format))

        assert existing_table(self.catalog).storage_format == openx_format

    @pytest.mark.parametrize("openx_format", OPENX_FORMATS)
    def test_restore_returns_the_serde_parameters_of_the_snapshot(
        self, openx_format: StorageFormat
    ) -> None:
        self.catalog.create_table(table_stored_as(openx_format))
        earlier = existing_table(self.catalog)
        self.catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)

        self.catalog.restore(existing_table(self.catalog), earlier.snapshot)

        assert existing_table(self.catalog).storage_format == openx_format

    def test_restore_keeps_the_paths_of_a_later_snapshot(self) -> None:
        self.catalog.create_table(table_stored_as(OPENX_FORMAT))
        self.catalog.update_schema(existing_table(self.catalog), SCHEMA_WITH_QUANTITY)
        updated = existing_table(self.catalog)

        self.catalog.restore(updated, updated.snapshot)

        assert paths_of(existing_table(self.catalog)) == PATHS_AFTER_QUANTITY_ADDED


class TestInMemoryCatalogSnapshots:
    def setup_method(self) -> None:
        self.catalog = memory_catalog()

    def test_snapshot_is_json_text(self) -> None:
        table = create_inventory(self.catalog)

        assert isinstance(json.loads(table.snapshot), dict)

    @pytest.mark.parametrize("fragment", SNAPSHOT_FRAGMENTS)
    def test_snapshot_describes_the_stored_definition(self, fragment: str) -> None:
        table = create_inventory(self.catalog)

        assert fragment in table.snapshot

    def test_snapshot_does_not_depend_on_parameter_order(self) -> None:
        other_catalog = memory_catalog()
        self.catalog.create_table(table_with_parameter_order(FIRST_ORDER, FIRST_ORDER))
        other_catalog.create_table(
            table_with_parameter_order(SECOND_ORDER, SECOND_ORDER)
        )

        assert (
            existing_table(self.catalog).snapshot
            == existing_table(other_catalog).snapshot
        )

    def test_restore_applies_every_field_of_a_snapshot_from_another_catalog(
        self,
    ) -> None:
        create_inventory(self.catalog)
        source = memory_catalog()
        source.create_table(CSV_TABLE)

        self.catalog.restore(
            existing_table(self.catalog), existing_table(source).snapshot
        )

        assert TableDefinition.of(existing_table(self.catalog)) == TableDefinition.of(
            CSV_TABLE
        )

    @given(comment=st.one_of(st.none(), st.text()))
    def test_restore_reproduces_any_column_comment(self, comment: str | None) -> None:
        catalog = memory_catalog()
        described = replace(
            new_table(), schema=Schema((Column.of("code", "string", comment),))
        )
        catalog.create_table(described)
        earlier = existing_table(catalog)
        update_schema(catalog, earlier)

        catalog.restore(existing_table(catalog), earlier.snapshot)

        assert existing_table(catalog).schema == described.schema
