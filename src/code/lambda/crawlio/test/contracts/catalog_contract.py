from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace

import pytest
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    OWNER_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
    CorruptSnapshot,
    NewTable,
    PartitionValues,
    StorageFormat,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.ports.catalog import Catalog, CatalogConflict, PartitionBatchFailed

BUCKET = "example-lake"
DATABASE = "example_db"
DEPLOYMENT = "example-prod"
INVENTORY = TableRef(DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
PARTITION_KEYS = ("year", "month")
ID_COMMENT = "stock keeping unit"
SCHEMA = Schema(
    (
        Column.of("id", "string", ID_COMMENT),
        Column.of("price", "decimal(10,2)"),
        Column.of("tags", "array<string>"),
    )
)
SCHEMA_WITH_QUANTITY = SCHEMA.with_columns((Column.of("quantity", "bigint"),))
SCHEMA_WITH_SUPPLIER = SCHEMA_WITH_QUANTITY.with_columns(
    (Column.of("supplier", "string"),)
)
PARQUET_FORMAT = StorageFormat(
    "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
    "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
    "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
    {"serialization.format": "1"},
)
TABLE_PARAMETERS = {OWNER_PARAMETER: DEPLOYMENT, "classification": "parquet"}
OPENX_FORMAT = StorageFormat(
    "org.apache.hadoop.mapred.TextInputFormat",
    "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
    "org.openx.data.jsonserde.JsonSerDe",
    {
        "ignore.malformed.json": "true",
        "case.insensitive": "false",
        "paths": "id,price,tags",
    },
)
FORMATS_WITHOUT_PATHS_REWRITE = [
    pytest.param(
        replace(
            PARQUET_FORMAT,
            serde_parameters={**PARQUET_FORMAT.serde_parameters, "paths": "legacy,id"},
        ),
        id="parquet-with-paths-parameter",
    ),
    pytest.param(
        StorageFormat(
            OPENX_FORMAT.input_format,
            OPENX_FORMAT.output_format,
            "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe",
            {"field.delim": ",", "serialization.format": ","},
        ),
        id="lazy-simple",
    ),
]
PATHS_AFTER_QUANTITY_ADDED = "id,price,tags,quantity"
PATHS_AFTER_SUPPLIER_ADDED = "id,price,tags,quantity,supplier"
OCTOBER: PartitionValues = ("2026", "10")
NOVEMBER: PartitionValues = ("2026", "11")
DECEMBER: PartitionValues = ("2026", "12")
UNKNOWN_PARTITION: PartitionValues = ("1999", "01")
RELOCATED_LOCATION = S3Location(BUCKET, "relocated/")
PARTITIONS_BEYOND_ONE_BATCH = 250
PARTITIONS_BEYOND_ONE_PAGE = 1001
SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION = [
    pytest.param("not json", id="not-json"),
    pytest.param("", id="empty-text"),
    pytest.param("[]", id="json-array"),
    pytest.param('"text"', id="json-string"),
    pytest.param("42", id="json-number"),
    pytest.param("true", id="json-boolean"),
    pytest.param("null", id="json-null"),
    pytest.param("{}", id="object-without-a-definition"),
]
FIRST_CHANGE_ID = "a1b2c3d4" * 8
SECOND_CHANGE_ID = "e5f60718" * 8
THIRD_CHANGE_ID = "9a8b7c6d" * 8
SEEDED_CHANGE_ID = "0123abcd" * 8
BLANK_CHANGE_IDS = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("\t\n", id="tab-and-newline"),
    pytest.param("\u00a0\u2003", id="unicode-spaces"),
]
CHANGE_IDS_SPELLED_LIKE_OTHER_PARAMETER_VALUES = [
    pytest.param(DEPLOYMENT, id="the-owner"),
    pytest.param("parquet", id="the-classification"),
]


@dataclass(frozen=True, slots=True)
class TableDefinition:
    ref: TableRef
    schema: Schema
    partition_keys: tuple[str, ...]
    location: S3Location
    storage_format: StorageFormat
    parameters: dict[str, str]

    @classmethod
    def of(cls, table: CatalogTable | NewTable) -> TableDefinition:
        return cls(
            table.ref,
            table.schema,
            table.partition_keys,
            table.location,
            table.storage_format,
            dict(table.parameters),
        )


@dataclass(frozen=True, slots=True)
class PartitionDescriptor:
    schema: Schema
    storage_format: StorageFormat
    location: S3Location


def table_location(ref: TableRef) -> S3Location:
    return S3Location(BUCKET, f"{ref.name}/")


def new_table(ref: TableRef = INVENTORY, schema: Schema = SCHEMA) -> NewTable:
    return NewTable(
        ref,
        schema,
        PARTITION_KEYS,
        table_location(ref),
        PARQUET_FORMAT,
        TABLE_PARAMETERS,
    )


def partition(values: PartitionValues, ref: TableRef = INVENTORY) -> CatalogPartition:
    year, month = values

    return CatalogPartition(
        values, S3Location(BUCKET, f"{ref.name}/year={year}/month={month}/")
    )


def partitions_numbered(count: int) -> list[CatalogPartition]:
    return [partition(("2026", f"{number:04d}")) for number in range(count)]


def existing_table(catalog: Catalog, ref: TableRef = INVENTORY) -> CatalogTable:
    table = catalog.get_table(ref)
    assert table is not None

    return table


def create_inventory(catalog: Catalog) -> CatalogTable:
    catalog.create_table(new_table())

    return existing_table(catalog)


def create_openx_inventory(catalog: Catalog) -> CatalogTable:
    catalog.create_table(replace(new_table(), storage_format=OPENX_FORMAT))

    return existing_table(catalog)


def paths_of(table: CatalogTable) -> str | None:
    return table.storage_format.serde_parameters.get("paths")


def missing_table(catalog: Catalog) -> CatalogTable:
    return replace(create_inventory(catalog), ref=RATES)


def listed_partitions(catalog: Catalog, table: CatalogTable) -> set[CatalogPartition]:
    return set(catalog.list_partitions(table))


def parameters_stamped_with(change_id: str) -> dict[str, str]:
    return {**TABLE_PARAMETERS, CHANGE_ID_PARAMETER: change_id}


def table_carrying(change_id: str | None, ref: TableRef = INVENTORY) -> NewTable:
    table = new_table(ref)
    if change_id is None:
        return table

    return replace(table, parameters=parameters_stamped_with(change_id))


def create_carrying(
    catalog: Catalog, ref: TableRef, change_id: str | None
) -> CatalogTable:
    catalog.create_table(table_carrying(change_id, ref))

    return existing_table(catalog, ref)


def create_stamped_inventory(catalog: Catalog, change_id: str) -> CatalogTable:
    catalog.create_table(new_table(), change_id=change_id)

    return existing_table(catalog)


def stamp_then_supersede(catalog: Catalog) -> tuple[CatalogTable, CatalogTable]:
    earlier = create_stamped_inventory(catalog, FIRST_CHANGE_ID)
    catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY, change_id=SECOND_CHANGE_ID)

    return earlier, existing_table(catalog)


def land_competing_write(catalog: Catalog, ref: TableRef) -> None:
    current = catalog.get_table(ref)
    if current is None:
        catalog.create_table(
            new_table(ref, SCHEMA_WITH_SUPPLIER), change_id=SECOND_CHANGE_ID
        )
        return
    catalog.update_schema(current, SCHEMA_WITH_SUPPLIER, change_id=SECOND_CHANGE_ID)


PreparedWrite = Callable[[str | None], None]
Preparation = Callable[[Catalog, TableRef, str | None], PreparedWrite]
TableRevision = Callable[[Catalog, CatalogTable, str], None]


def prepare_creation(
    catalog: Catalog, ref: TableRef, carried: str | None
) -> PreparedWrite:
    return lambda change_id: catalog.create_table(
        table_carrying(carried, ref), change_id=change_id
    )


def prepare_update(
    catalog: Catalog, ref: TableRef, carried: str | None
) -> PreparedWrite:
    table = create_carrying(catalog, ref, carried)

    return lambda change_id: catalog.update_schema(
        table, SCHEMA_WITH_QUANTITY, change_id=change_id
    )


def prepare_restore(
    catalog: Catalog, ref: TableRef, carried: str | None
) -> PreparedWrite:
    earlier = create_carrying(catalog, ref, carried)
    catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)
    later = existing_table(catalog, ref)

    return lambda change_id: catalog.restore(
        later, earlier.snapshot, change_id=change_id
    )


def update_schema_stamped(
    catalog: Catalog, table: CatalogTable, change_id: str
) -> None:
    catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=change_id)


def restore_own_snapshot_stamped(
    catalog: Catalog, table: CatalogTable, change_id: str
) -> None:
    catalog.restore(table, table.snapshot, change_id=change_id)


@dataclass(frozen=True, slots=True)
class TableWrite:
    prepare: Preparation
    written_schema: Schema


TABLE_WRITES = [
    pytest.param(TableWrite(prepare_creation, SCHEMA), id="create-table"),
    pytest.param(TableWrite(prepare_update, SCHEMA_WITH_QUANTITY), id="update-schema"),
    pytest.param(TableWrite(prepare_restore, SCHEMA), id="restore"),
]
TABLE_REVISIONS = [
    pytest.param(update_schema_stamped, id="update-schema"),
    pytest.param(restore_own_snapshot_stamped, id="restore"),
]


class CatalogContract:
    @pytest.fixture
    def catalog(self) -> Catalog:
        raise NotImplementedError

    def stored_partition_descriptor(
        self, catalog: Catalog, ref: TableRef, values: PartitionValues
    ) -> PartitionDescriptor:
        raise NotImplementedError

    def arrange_partition_write_failure(
        self, catalog: Catalog, values: PartitionValues
    ) -> None:
        raise NotImplementedError

    def test_unknown_table_is_not_found(self, catalog: Catalog) -> None:
        assert catalog.get_table(INVENTORY) is None

    def test_creating_a_table_does_not_create_another(self, catalog: Catalog) -> None:
        create_inventory(catalog)

        assert catalog.get_table(RATES) is None

    def test_created_table_keeps_its_definition(self, catalog: Catalog) -> None:
        requested = new_table()

        catalog.create_table(requested)

        assert TableDefinition.of(existing_table(catalog)) == TableDefinition.of(
            requested
        )

    def test_created_table_has_a_version_id(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        assert table.version_id is not None

    def test_created_table_has_a_snapshot(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        assert table.snapshot.strip()

    def test_creating_an_existing_table_conflicts(self, catalog: Catalog) -> None:
        create_inventory(catalog)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.create_table(new_table())

        assert conflict.value.ref == INVENTORY

    def test_failed_creation_leaves_the_existing_table_unchanged(
        self, catalog: Catalog
    ) -> None:
        before = create_inventory(catalog)

        with pytest.raises(CatalogConflict):
            catalog.create_table(new_table(schema=SCHEMA_WITH_QUANTITY))

        assert existing_table(catalog) == before

    def test_update_replaces_the_schema(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert existing_table(catalog).schema == SCHEMA_WITH_QUANTITY

    def test_update_keeps_every_other_field(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert TableDefinition.of(existing_table(catalog)) == replace(
            TableDefinition.of(table), schema=SCHEMA_WITH_QUANTITY
        )

    def test_update_changes_the_version_id(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert existing_table(catalog).version_id != table.version_id

    def test_update_changes_the_snapshot(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert existing_table(catalog).snapshot != table.snapshot

    def test_update_of_a_stale_table_conflicts(self, catalog: Catalog) -> None:
        stale = create_inventory(catalog)
        catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.update_schema(stale, SCHEMA_WITH_SUPPLIER)

        assert conflict.value.ref == INVENTORY

    def test_stale_update_leaves_the_stored_table_unchanged(
        self, catalog: Catalog
    ) -> None:
        stale = create_inventory(catalog)
        catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)
        current = existing_table(catalog)

        with pytest.raises(CatalogConflict):
            catalog.update_schema(stale, SCHEMA_WITH_SUPPLIER)

        assert existing_table(catalog) == current

    def test_update_of_an_openx_table_rewrites_paths_with_the_schema(
        self, catalog: Catalog
    ) -> None:
        table = create_openx_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        updated = existing_table(catalog)
        assert updated.schema == SCHEMA_WITH_QUANTITY
        assert paths_of(updated) == PATHS_AFTER_QUANTITY_ADDED

    def test_update_of_an_openx_table_keeps_every_other_field(
        self, catalog: Catalog
    ) -> None:
        table = create_openx_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert TableDefinition.of(existing_table(catalog)) == replace(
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

    def test_each_update_of_an_openx_table_rewrites_paths(
        self, catalog: Catalog
    ) -> None:
        catalog.update_schema(create_openx_inventory(catalog), SCHEMA_WITH_QUANTITY)

        catalog.update_schema(existing_table(catalog), SCHEMA_WITH_SUPPLIER)

        assert paths_of(existing_table(catalog)) == PATHS_AFTER_SUPPLIER_ADDED

    @pytest.mark.parametrize("storage_format", FORMATS_WITHOUT_PATHS_REWRITE)
    def test_update_of_a_table_of_another_serde_keeps_its_serde_parameters(
        self, catalog: Catalog, storage_format: StorageFormat
    ) -> None:
        catalog.create_table(replace(new_table(), storage_format=storage_format))

        catalog.update_schema(existing_table(catalog), SCHEMA_WITH_QUANTITY)

        assert existing_table(catalog).storage_format == storage_format

    def test_stale_update_of_an_openx_table_leaves_paths_unchanged(
        self, catalog: Catalog
    ) -> None:
        stale = create_openx_inventory(catalog)
        catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)
        current = existing_table(catalog)

        with pytest.raises(CatalogConflict):
            catalog.update_schema(stale, SCHEMA_WITH_SUPPLIER)

        assert paths_of(existing_table(catalog)) == PATHS_AFTER_QUANTITY_ADDED
        assert existing_table(catalog) == current

    def test_update_of_a_missing_table_conflicts(self, catalog: Catalog) -> None:
        missing = missing_table(catalog)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.update_schema(missing, SCHEMA_WITH_QUANTITY)

        assert conflict.value.ref == RATES

    def test_restore_brings_back_the_earlier_definition(self, catalog: Catalog) -> None:
        earlier = create_inventory(catalog)
        catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)
        later = existing_table(catalog)

        catalog.restore(later, earlier.snapshot)

        assert TableDefinition.of(existing_table(catalog)) == TableDefinition.of(
            earlier
        )

    def test_restore_creates_a_new_version(self, catalog: Catalog) -> None:
        earlier = create_inventory(catalog)
        catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)
        later = existing_table(catalog)

        catalog.restore(later, earlier.snapshot)

        assert existing_table(catalog).version_id not in {
            earlier.version_id,
            later.version_id,
        }

    def test_restore_of_a_stale_table_conflicts(self, catalog: Catalog) -> None:
        stale = create_inventory(catalog)
        catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.restore(stale, stale.snapshot)

        assert conflict.value.ref == INVENTORY

    def test_stale_restore_leaves_the_stored_table_unchanged(
        self, catalog: Catalog
    ) -> None:
        stale = create_inventory(catalog)
        catalog.update_schema(stale, SCHEMA_WITH_QUANTITY)
        current = existing_table(catalog)

        with pytest.raises(CatalogConflict):
            catalog.restore(stale, stale.snapshot)

        assert existing_table(catalog) == current

    def test_restore_of_a_missing_table_conflicts(self, catalog: Catalog) -> None:
        missing = missing_table(catalog)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.restore(missing, missing.snapshot)

        assert conflict.value.ref == RATES

    def test_restoring_the_current_snapshot_only_changes_the_version(
        self, catalog: Catalog
    ) -> None:
        current = create_inventory(catalog)

        catalog.restore(current, current.snapshot)

        restored = existing_table(catalog)
        assert TableDefinition.of(restored) == TableDefinition.of(current)
        assert restored.version_id != current.version_id

    @pytest.mark.parametrize("snapshot", SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION)
    def test_restore_of_a_snapshot_that_is_not_a_table_definition_is_corrupt(
        self, catalog: Catalog, snapshot: str
    ) -> None:
        current = create_inventory(catalog)

        with pytest.raises(CorruptSnapshot):
            catalog.restore(current, snapshot)

    @pytest.mark.parametrize("snapshot", SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION)
    def test_corrupt_restore_leaves_the_stored_table_unchanged(
        self, catalog: Catalog, snapshot: str
    ) -> None:
        current = create_inventory(catalog)

        with pytest.raises(CorruptSnapshot):
            catalog.restore(current, snapshot)

        assert existing_table(catalog) == current

    def test_schema_update_keeps_existing_partitions(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        assert listed_partitions(catalog, existing_table(catalog)) == {
            partition(OCTOBER)
        }

    def test_restore_keeps_existing_partitions(self, catalog: Catalog) -> None:
        earlier = create_inventory(catalog)
        catalog.create_partitions(earlier, [partition(OCTOBER)])
        catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY)

        catalog.restore(existing_table(catalog), earlier.snapshot)

        assert listed_partitions(catalog, existing_table(catalog)) == {
            partition(OCTOBER)
        }

    def test_get_partitions_returns_only_the_requested_ones_that_exist(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])

        found = catalog.get_partitions(table, [OCTOBER, UNKNOWN_PARTITION])

        assert dict(found) == {OCTOBER: partition(OCTOBER)}

    def test_empty_partition_request_returns_nothing(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        found = catalog.get_partitions(table, [])

        assert dict(found) == {}

    def test_duplicate_partition_requests_are_not_an_error(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        found = catalog.get_partitions(table, [OCTOBER, OCTOBER])

        assert dict(found) == {OCTOBER: partition(OCTOBER)}

    def test_partitions_of_a_missing_table_are_not_found(
        self, catalog: Catalog
    ) -> None:
        missing = missing_table(catalog)

        found = catalog.get_partitions(missing, [OCTOBER])

        assert dict(found) == {}

    def test_created_partitions_are_found_with_their_own_locations(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = [partition(OCTOBER), partition(NOVEMBER)]

        catalog.create_partitions(table, created)

        found = catalog.get_partitions(table, [OCTOBER, NOVEMBER])
        assert dict(found) == {item.values: item for item in created}

    def test_created_partitions_are_listed(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        created = [partition(OCTOBER), partition(NOVEMBER)]

        catalog.create_partitions(table, created)

        assert listed_partitions(catalog, table) == set(created)

    def test_recreating_existing_partitions_adds_only_the_new_ones(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])

        assert listed_partitions(catalog, table) == {
            partition(OCTOBER),
            partition(NOVEMBER),
        }

    def test_recreating_a_partition_keeps_its_original_location(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])
        relocated = CatalogPartition(OCTOBER, RELOCATED_LOCATION)

        catalog.create_partitions(table, [relocated, partition(NOVEMBER)])

        found = catalog.get_partitions(table, [OCTOBER])
        assert dict(found) == {OCTOBER: partition(OCTOBER)}

    def test_empty_create_request_changes_nothing(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.create_partitions(table, [])

        assert listed_partitions(catalog, table) == {partition(OCTOBER)}

    def test_creating_partitions_of_a_missing_table_conflicts(
        self, catalog: Catalog
    ) -> None:
        missing = missing_table(catalog)

        with pytest.raises(CatalogConflict) as conflict:
            catalog.create_partitions(missing, [partition(OCTOBER, RATES)])

        assert conflict.value.ref == RATES

    def test_creating_partitions_of_a_missing_table_creates_nothing(
        self, catalog: Catalog
    ) -> None:
        missing = missing_table(catalog)

        with pytest.raises(CatalogConflict):
            catalog.create_partitions(missing, [partition(OCTOBER, RATES)])

        assert listed_partitions(catalog, missing) == set()
        assert dict(catalog.get_partitions(missing, [OCTOBER])) == {}

    def test_accepts_more_partitions_than_fit_in_one_batch(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = partitions_numbered(PARTITIONS_BEYOND_ONE_BATCH)

        catalog.create_partitions(table, created)

        assert listed_partitions(catalog, table) == set(created)

    def test_partition_listing_is_lazy(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        listing = catalog.list_partitions(table)

        assert isinstance(listing, Iterator)

    def test_table_without_partitions_lists_nothing(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)

        assert list(catalog.list_partitions(table)) == []

    def test_missing_table_lists_nothing(self, catalog: Catalog) -> None:
        missing = missing_table(catalog)

        assert list(catalog.list_partitions(missing)) == []

    def test_listing_yields_every_partition_beyond_one_page_exactly_once(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = partitions_numbered(PARTITIONS_BEYOND_ONE_PAGE)
        catalog.create_partitions(table, created)

        listed = list(catalog.list_partitions(table))

        assert len(listed) == PARTITIONS_BEYOND_ONE_PAGE
        assert set(listed) == set(created)

    def test_created_partition_copies_the_table_schema_and_storage_format(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = partition(OCTOBER)

        catalog.create_partitions(table, [created])

        assert self.stored_partition_descriptor(
            catalog, INVENTORY, OCTOBER
        ) == PartitionDescriptor(table.schema, table.storage_format, created.location)

    def test_partition_created_after_a_schema_change_copies_the_new_schema(
        self, catalog: Catalog
    ) -> None:
        catalog.update_schema(create_inventory(catalog), SCHEMA_WITH_QUANTITY)
        table = existing_table(catalog)

        catalog.create_partitions(table, [partition(OCTOBER)])

        stored = self.stored_partition_descriptor(catalog, INVENTORY, OCTOBER)
        assert stored.schema == SCHEMA_WITH_QUANTITY

    def test_partition_created_before_a_schema_change_keeps_the_old_schema(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY)

        stored = self.stored_partition_descriptor(catalog, INVENTORY, OCTOBER)
        assert stored.schema == SCHEMA

    def test_delete_removes_exactly_the_requested_partitions(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(
            table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
        )

        catalog.delete_partitions(table, [OCTOBER, DECEMBER])

        assert listed_partitions(catalog, table) == {partition(NOVEMBER)}

    def test_deleting_missing_partitions_is_not_an_error(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])

        catalog.delete_partitions(table, [UNKNOWN_PARTITION, NOVEMBER])

        assert listed_partitions(catalog, table) == {partition(OCTOBER)}

    def test_deleting_the_same_partition_twice_is_not_an_error(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])
        catalog.delete_partitions(table, [OCTOBER])

        catalog.delete_partitions(table, [OCTOBER])

        assert listed_partitions(catalog, table) == {partition(NOVEMBER)}

    def test_deleting_partitions_of_a_missing_table_is_not_an_error(
        self, catalog: Catalog
    ) -> None:
        missing = missing_table(catalog)
        table = existing_table(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.delete_partitions(missing, [OCTOBER])

        assert listed_partitions(catalog, table) == {partition(OCTOBER)}

    def test_empty_delete_request_changes_nothing(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])

        catalog.delete_partitions(table, [])

        assert listed_partitions(catalog, table) == {partition(OCTOBER)}

    def test_deleted_partition_can_be_created_again_at_a_new_location(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])
        catalog.delete_partitions(table, [OCTOBER])
        relocated = CatalogPartition(OCTOBER, RELOCATED_LOCATION)

        catalog.create_partitions(table, [relocated])

        found = catalog.get_partitions(table, [OCTOBER])
        assert dict(found) == {OCTOBER: relocated}

    def test_partitions_of_one_table_are_invisible_to_another(
        self, catalog: Catalog
    ) -> None:
        inventory = create_inventory(catalog)
        catalog.create_table(new_table(RATES))
        rates = existing_table(catalog, RATES)
        catalog.create_partitions(inventory, [partition(OCTOBER), partition(NOVEMBER)])

        catalog.create_partitions(rates, [partition(OCTOBER, RATES)])

        assert listed_partitions(catalog, rates) == {partition(OCTOBER, RATES)}
        assert dict(catalog.get_partitions(rates, [NOVEMBER])) == {}

    def test_creating_partitions_reports_the_one_that_failed(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.create_partitions(
                table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
            )

        assert failed.value.ref == INVENTORY
        assert [failure.values for failure in failed.value.failures] == [NOVEMBER]

    def test_a_failed_partition_creation_explains_why(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])

        (failure,) = failed.value.failures
        assert failure.error_code.strip()
        assert failure.message.strip()

    def test_creating_partitions_applies_the_rest_of_the_batch(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed):
            catalog.create_partitions(
                table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
            )

        assert listed_partitions(catalog, table) == {
            partition(OCTOBER),
            partition(DECEMBER),
        }
        assert dict(catalog.get_partitions(table, [NOVEMBER])) == {}

    def test_existing_partitions_are_not_creation_failures(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER)])
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.create_partitions(
                table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
            )

        assert [failure.values for failure in failed.value.failures] == [NOVEMBER]
        assert listed_partitions(catalog, table) == {
            partition(OCTOBER),
            partition(DECEMBER),
        }

    def test_one_failure_in_a_batch_beyond_one_request_leaves_every_other_created(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = partitions_numbered(PARTITIONS_BEYOND_ONE_BATCH)
        failing = created[len(created) // 2]
        self.arrange_partition_write_failure(catalog, failing.values)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.create_partitions(table, created)

        assert [failure.values for failure in failed.value.failures] == [failing.values]
        assert listed_partitions(catalog, table) == set(created) - {failing}

    def test_deleting_partitions_reports_the_one_that_failed(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(
            table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
        )
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.delete_partitions(table, [OCTOBER, NOVEMBER, DECEMBER])

        assert failed.value.ref == INVENTORY
        assert [failure.values for failure in failed.value.failures] == [NOVEMBER]

    def test_a_failed_partition_deletion_explains_why(self, catalog: Catalog) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.delete_partitions(table, [OCTOBER, NOVEMBER])

        (failure,) = failed.value.failures
        assert failure.error_code.strip()
        assert failure.message.strip()

    def test_deleting_partitions_applies_the_rest_of_the_batch(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(
            table, [partition(OCTOBER), partition(NOVEMBER), partition(DECEMBER)]
        )
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed):
            catalog.delete_partitions(table, [OCTOBER, NOVEMBER, DECEMBER])

        assert listed_partitions(catalog, table) == {partition(NOVEMBER)}
        assert dict(catalog.get_partitions(table, [NOVEMBER])) == {
            NOVEMBER: partition(NOVEMBER)
        }

    def test_missing_partitions_are_not_deletion_failures(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        catalog.create_partitions(table, [partition(OCTOBER), partition(NOVEMBER)])
        self.arrange_partition_write_failure(catalog, NOVEMBER)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.delete_partitions(table, [UNKNOWN_PARTITION, NOVEMBER, OCTOBER])

        assert [failure.values for failure in failed.value.failures] == [NOVEMBER]
        assert listed_partitions(catalog, table) == {partition(NOVEMBER)}

    def test_one_failure_in_a_deletion_beyond_one_request_leaves_every_other_deleted(
        self, catalog: Catalog
    ) -> None:
        table = create_inventory(catalog)
        created = partitions_numbered(PARTITIONS_BEYOND_ONE_BATCH)
        catalog.create_partitions(table, created)
        failing = created[len(created) // 2]
        self.arrange_partition_write_failure(catalog, failing.values)

        with pytest.raises(PartitionBatchFailed) as failed:
            catalog.delete_partitions(table, [item.values for item in created])

        assert [failure.values for failure in failed.value.failures] == [failing.values]
        assert listed_partitions(catalog, table) == {failing}

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_stamped_write_records_the_change_id_with_its_schema(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, None)

        prepared(FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.change_id == FIRST_CHANGE_ID
        assert stored.schema == write.written_schema

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_stamped_write_takes_the_version_step_of_an_unstamped_write(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        stamped = write.prepare(catalog, INVENTORY, None)
        unstamped = write.prepare(catalog, RATES, None)

        stamped(FIRST_CHANGE_ID)
        unstamped(None)

        stored_version = existing_table(catalog).version_id
        assert stored_version == existing_table(catalog, RATES).version_id

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_stamped_write_keeps_the_owner_and_every_other_field(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, None)

        prepared(FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.owner == DEPLOYMENT
        assert TableDefinition.of(stored) == replace(
            TableDefinition.of(new_table()),
            schema=write.written_schema,
            parameters=parameters_stamped_with(FIRST_CHANGE_ID),
        )

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_stamped_write_overrides_the_stamp_its_input_carries(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, SEEDED_CHANGE_ID)

        prepared(FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.change_id == FIRST_CHANGE_ID
        assert dict(stored.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_an_unstamped_write_keeps_the_stamp_its_input_carries(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, SEEDED_CHANGE_ID)

        prepared(None)

        stored = existing_table(catalog)
        assert stored.change_id == SEEDED_CHANGE_ID
        assert dict(stored.parameters) == parameters_stamped_with(SEEDED_CHANGE_ID)

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_an_unstamped_write_of_an_unstamped_input_leaves_no_stamp(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, None)

        prepared(None)

        stored = existing_table(catalog)
        assert stored.change_id is None
        assert dict(stored.parameters) == TABLE_PARAMETERS

    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_blank_change_id_is_rejected_before_any_write(
        self, catalog: Catalog, write: TableWrite, blank: str
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, SEEDED_CHANGE_ID)
        before = catalog.get_table(INVENTORY)

        with pytest.raises(CatalogError):
            prepared(blank)

        assert catalog.get_table(INVENTORY) == before

    @pytest.mark.parametrize("blank", BLANK_CHANGE_IDS)
    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_blank_change_id_is_rejected_before_the_fence_is_consulted(
        self, catalog: Catalog, write: TableWrite, blank: str
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, None)
        land_competing_write(catalog, INVENTORY)
        current = existing_table(catalog)

        with pytest.raises(CatalogError):
            prepared(blank)

        assert existing_table(catalog) == current

    @pytest.mark.parametrize("spelling", CHANGE_IDS_SPELLED_LIKE_OTHER_PARAMETER_VALUES)
    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_change_id_spelled_like_another_parameter_value_changes_only_the_stamp(
        self, catalog: Catalog, write: TableWrite, spelling: str
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, SEEDED_CHANGE_ID)

        prepared(spelling)

        stored = existing_table(catalog)
        assert stored.owner == DEPLOYMENT
        assert dict(stored.parameters) == parameters_stamped_with(spelling)

    def test_a_stamped_creation_without_other_parameters_stores_only_the_stamp(
        self, catalog: Catalog
    ) -> None:
        requested = replace(new_table(), parameters={})

        catalog.create_table(requested, change_id=FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.owner is None
        assert dict(stored.parameters) == {CHANGE_ID_PARAMETER: FIRST_CHANGE_ID}

    def test_a_stamped_creation_leaves_the_parameters_of_its_input_alone(
        self, catalog: Catalog
    ) -> None:
        requested = table_carrying(SEEDED_CHANGE_ID)

        catalog.create_table(requested, change_id=FIRST_CHANGE_ID)

        assert dict(requested.parameters) == parameters_stamped_with(SEEDED_CHANGE_ID)

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_a_stamped_revision_leaves_the_table_it_was_based_on_as_it_was(
        self, catalog: Catalog, revise: TableRevision
    ) -> None:
        based_on = create_stamped_inventory(catalog, FIRST_CHANGE_ID)

        revise(catalog, based_on, SECOND_CHANGE_ID)

        assert based_on.change_id == FIRST_CHANGE_ID
        assert dict(based_on.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    def test_an_update_stamped_with_the_stored_stamp_still_applies_its_schema(
        self, catalog: Catalog
    ) -> None:
        table = create_stamped_inventory(catalog, FIRST_CHANGE_ID)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.schema == SCHEMA_WITH_QUANTITY
        assert stored.change_id == FIRST_CHANGE_ID
        assert stored.version_id != table.version_id

    def test_a_restore_stamped_with_the_stored_stamp_still_applies_its_snapshot(
        self, catalog: Catalog
    ) -> None:
        earlier, later = stamp_then_supersede(catalog)

        catalog.restore(later, earlier.snapshot, change_id=SECOND_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.schema == SCHEMA
        assert stored.change_id == SECOND_CHANGE_ID
        assert stored.version_id != later.version_id

    @pytest.mark.parametrize("write", TABLE_WRITES)
    def test_a_stamped_write_refused_by_the_fence_changes_neither_schema_nor_stamp(
        self, catalog: Catalog, write: TableWrite
    ) -> None:
        prepared = write.prepare(catalog, INVENTORY, None)
        land_competing_write(catalog, INVENTORY)
        current = existing_table(catalog)

        with pytest.raises(CatalogConflict) as conflict:
            prepared(THIRD_CHANGE_ID)

        stored = existing_table(catalog)
        assert conflict.value.ref == INVENTORY
        assert stored == current
        assert stored.schema == SCHEMA_WITH_SUPPLIER
        assert stored.change_id == SECOND_CHANGE_ID

    def test_a_later_stamped_update_overrides_the_earlier_stamp(
        self, catalog: Catalog
    ) -> None:
        first = create_inventory(catalog)
        catalog.update_schema(first, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        catalog.update_schema(
            existing_table(catalog), SCHEMA_WITH_SUPPLIER, change_id=SECOND_CHANGE_ID
        )

        stored = existing_table(catalog)
        assert stored.change_id == SECOND_CHANGE_ID
        assert stored.schema == SCHEMA_WITH_SUPPLIER

    def test_an_unstamped_update_keeps_the_stamp_of_the_write_before(
        self, catalog: Catalog
    ) -> None:
        first = create_stamped_inventory(catalog, FIRST_CHANGE_ID)
        catalog.update_schema(first, SCHEMA_WITH_QUANTITY, change_id=SECOND_CHANGE_ID)

        catalog.update_schema(existing_table(catalog), SCHEMA_WITH_SUPPLIER)

        stored = existing_table(catalog)
        assert stored.change_id == SECOND_CHANGE_ID
        assert stored.schema == SCHEMA_WITH_SUPPLIER

    def test_a_stamped_update_of_an_openx_table_rewrites_paths_with_the_stamp(
        self, catalog: Catalog
    ) -> None:
        table = create_openx_inventory(catalog)

        catalog.update_schema(table, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.change_id == FIRST_CHANGE_ID
        assert paths_of(stored) == PATHS_AFTER_QUANTITY_ADDED

    def test_a_later_stamped_restore_overrides_the_earlier_stamp(
        self, catalog: Catalog
    ) -> None:
        earlier = create_inventory(catalog)
        catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        catalog.restore(
            existing_table(catalog), earlier.snapshot, change_id=SECOND_CHANGE_ID
        )

        stored = existing_table(catalog)
        assert stored.change_id == SECOND_CHANGE_ID
        assert stored.schema == SCHEMA

    def test_restore_without_a_stamp_brings_back_the_stamp_of_the_snapshot(
        self, catalog: Catalog
    ) -> None:
        earlier, later = stamp_then_supersede(catalog)

        catalog.restore(later, earlier.snapshot)

        stored = existing_table(catalog)
        assert stored.change_id == FIRST_CHANGE_ID
        assert stored.schema == SCHEMA
        assert dict(stored.parameters) == parameters_stamped_with(FIRST_CHANGE_ID)

    def test_restore_with_a_stamp_overrides_the_stamp_of_the_snapshot(
        self, catalog: Catalog
    ) -> None:
        earlier, later = stamp_then_supersede(catalog)

        catalog.restore(later, earlier.snapshot, change_id=THIRD_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored.change_id == THIRD_CHANGE_ID
        assert stored.schema == SCHEMA
        assert dict(stored.parameters) == parameters_stamped_with(THIRD_CHANGE_ID)

    def test_restore_without_a_stamp_brings_back_a_snapshot_that_had_none(
        self, catalog: Catalog
    ) -> None:
        earlier = create_inventory(catalog)
        catalog.update_schema(earlier, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID)

        catalog.restore(existing_table(catalog), earlier.snapshot)

        stored = existing_table(catalog)
        assert stored.change_id is None
        assert stored.schema == SCHEMA

    @pytest.mark.parametrize("snapshot", SNAPSHOTS_WITHOUT_A_TABLE_DEFINITION)
    def test_a_corrupt_snapshot_is_refused_without_changing_the_stamp(
        self, catalog: Catalog, snapshot: str
    ) -> None:
        current = create_stamped_inventory(catalog, FIRST_CHANGE_ID)

        with pytest.raises(CorruptSnapshot):
            catalog.restore(current, snapshot, change_id=SECOND_CHANGE_ID)

        stored = existing_table(catalog)
        assert stored == current
        assert stored.change_id == FIRST_CHANGE_ID

    @pytest.mark.parametrize("revise", TABLE_REVISIONS)
    def test_a_stamped_revision_of_a_missing_table_conflicts_and_creates_nothing(
        self, catalog: Catalog, revise: TableRevision
    ) -> None:
        present = create_stamped_inventory(catalog, FIRST_CHANGE_ID)

        with pytest.raises(CatalogConflict) as conflict:
            revise(catalog, replace(present, ref=RATES), SECOND_CHANGE_ID)

        assert conflict.value.ref == RATES
        assert catalog.get_table(RATES) is None
        assert existing_table(catalog) == present

    def test_partition_writes_leave_the_stamp_alone(self, catalog: Catalog) -> None:
        stamped = create_stamped_inventory(catalog, FIRST_CHANGE_ID)

        catalog.create_partitions(stamped, [partition(OCTOBER), partition(NOVEMBER)])
        catalog.delete_partitions(stamped, [OCTOBER])

        assert existing_table(catalog) == stamped
        assert existing_table(catalog).change_id == FIRST_CHANGE_ID
