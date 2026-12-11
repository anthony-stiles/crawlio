from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial

import pytest
from crawlio.domain.catalog import (
    CHANGE_ID_PARAMETER,
    OPENX_JSON_SERDE,
    OPENX_PATHS_PARAMETER,
    CatalogError,
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionIndex,
    PartitionValues,
    StorageFormat,
    TableVersion,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema

PARQUET_INPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
PARQUET_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
PARQUET_SERDE = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
PARQUET_SERDE_PARAMETERS = {"serialization.format": "1"}
TEXT_INPUT_FORMAT = "org.apache.hadoop.mapred.TextInputFormat"
TEXT_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"
LAZY_SIMPLE_SERDE = "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe"
OPEN_CSV_SERDE = "org.apache.hadoop.hive.serde2.OpenCSVSerde"
OPENX_SERDE_PARAMETERS = {"ignore.malformed.json": "true", "case.insensitive": "false"}
TABLE_PARAMETERS = {"classification": "parquet"}
INVENTORY = TableRef.parse("example_db.inventory")
LOCATION = S3Location("example-lake", "inventory/")
SCHEMA = Schema((Column.of("id", "string"), Column.of("price", "double")))
PARTITION_KEYS = ("year", "month")
SNAPSHOT = '{"Name": "inventory", "TableType": "EXTERNAL_TABLE"}'
UPDATED_AT = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
NAIVE_UPDATED_AT = datetime(2026, 10, 27, 14, 30)

HasParameters = StorageFormat | CatalogTable | NewTable
TableBuilder = Callable[[Mapping[str, str]], CatalogTable | NewTable]
ParameterisedBuilder = Callable[[Mapping[str, str]], HasParameters]


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def storage_format(
    serde_parameters: Mapping[str, str] | None = None,
) -> StorageFormat:
    return StorageFormat(
        PARQUET_INPUT_FORMAT,
        PARQUET_OUTPUT_FORMAT,
        PARQUET_SERDE,
        PARQUET_SERDE_PARAMETERS if serde_parameters is None else serde_parameters,
    )


def text_format(
    serde_library: str, serde_parameters: Mapping[str, str] | None = None
) -> StorageFormat:
    return StorageFormat(
        TEXT_INPUT_FORMAT,
        TEXT_OUTPUT_FORMAT,
        serde_library,
        {} if serde_parameters is None else serde_parameters,
    )


def partition_index(
    keys: tuple[str, ...] = PARTITION_KEYS, name: str = "by_year_month"
) -> PartitionIndex:
    return PartitionIndex(name, keys)


def catalog_table(
    parameters: Mapping[str, str] | None = None,
    *,
    schema: Schema = SCHEMA,
    partition_keys: tuple[str, ...] = PARTITION_KEYS,
    version_id: str | None = "3",
    snapshot: str = SNAPSHOT,
) -> CatalogTable:
    return CatalogTable(
        INVENTORY,
        schema,
        partition_keys,
        LOCATION,
        storage_format(),
        TABLE_PARAMETERS if parameters is None else parameters,
        version_id,
        snapshot,
    )


def new_table(
    parameters: Mapping[str, str] | None = None,
    *,
    schema: Schema = SCHEMA,
    partition_keys: tuple[str, ...] = PARTITION_KEYS,
    index: PartitionIndex | None = None,
) -> NewTable:
    return NewTable(
        INVENTORY,
        schema,
        partition_keys,
        LOCATION,
        storage_format(),
        TABLE_PARAMETERS if parameters is None else parameters,
        index,
    )


def catalog_partition(
    values: PartitionValues = ("2026", "10"),
) -> CatalogPartition:
    return CatalogPartition(values, S3Location("example-lake", "inventory/2026/10/"))


def table_version(
    version_id: str = "3", updated_at: datetime = UPDATED_AT
) -> TableVersion:
    return TableVersion(version_id, updated_at, SNAPSHOT)


def parameters_of(subject: HasParameters) -> Mapping[str, str]:
    if isinstance(subject, StorageFormat):
        return subject.serde_parameters

    return subject.parameters


TABLE_BUILDERS = [
    pytest.param(catalog_table, id="catalog-table"),
    pytest.param(new_table, id="new-table"),
]
PARAMETERISED_BUILDERS = [
    pytest.param(storage_format, id="storage-format"),
    *TABLE_BUILDERS,
]
DIFFERING_CATALOG_TABLES = [
    pytest.param(
        replace(catalog_table(), ref=TableRef.parse("example_db.rates")), id="ref"
    ),
    pytest.param(
        replace(catalog_table(), schema=Schema((Column.of("id", "string"),))),
        id="schema",
    ),
    pytest.param(catalog_table(partition_keys=("year",)), id="partition-keys"),
    pytest.param(
        replace(catalog_table(), location=S3Location("example-lake", "rates/")),
        id="location",
    ),
    pytest.param(
        replace(
            catalog_table(),
            storage_format=storage_format({"serialization.format": "2"}),
        ),
        id="serde-parameters",
    ),
    pytest.param(catalog_table({"classification": "csv"}), id="parameters"),
    pytest.param(catalog_table(version_id="4"), id="version-id"),
    pytest.param(catalog_table(version_id=None), id="missing-version-id"),
    pytest.param(catalog_table(snapshot='{"Name": "rates"}'), id="snapshot"),
]
DIFFERING_NEW_TABLES = [
    pytest.param(new_table(), id="no-index"),
    pytest.param(new_table(index=partition_index(("year",))), id="index-keys"),
    pytest.param(new_table(index=partition_index(name="by_month")), id="index-name"),
]
FROZEN_CASES = [
    pytest.param(storage_format, "input_format", id="storage-format"),
    pytest.param(partition_index, "name", id="partition-index"),
    pytest.param(catalog_table, "snapshot", id="catalog-table"),
    pytest.param(new_table, "location", id="new-table"),
    pytest.param(catalog_partition, "values", id="catalog-partition"),
    pytest.param(table_version, "version_id", id="table-version"),
]
NON_OPENX_BUILDERS = [
    pytest.param(storage_format, id="parquet"),
    pytest.param(partial(text_format, LAZY_SIMPLE_SERDE), id="lazy-simple"),
    pytest.param(partial(text_format, OPEN_CSV_SERDE), id="open-csv"),
]
NON_OPENX_SERDE_PARAMETERS = [
    pytest.param({}, id="no-parameters"),
    pytest.param({"serialization.format": "1"}, id="other-parameters"),
    pytest.param({"paths": "legacy,id"}, id="paths-parameter"),
]
TOP_LEVEL_PATHS = [
    pytest.param(
        Schema(
            (
                Column.of("zone", "string"),
                Column.of("id", "string"),
                Column.of("price", "double"),
            )
        ),
        "zone,id,price",
        id="column-order",
    ),
    pytest.param(Schema((Column.of("id", "string"),)), "id", id="single-column"),
    pytest.param(
        Schema(
            (
                Column.of("id", "string"),
                Column.of("address", "struct<street:string,city:string>"),
                Column.of("tags", "array<struct<name:string,score:int>>"),
                Column.of("price", "double"),
            )
        ),
        "id,address,tags,price",
        id="nested-columns-contribute-only-their-name",
    ),
]


class TestStorageFormat:
    def test_serde_parameters_default_to_an_empty_immutable_mapping(self) -> None:
        storage = StorageFormat(
            PARQUET_INPUT_FORMAT, PARQUET_OUTPUT_FORMAT, PARQUET_SERDE
        )

        assert dict(storage.serde_parameters) == {}
        assert not isinstance(storage.serde_parameters, MutableMapping)


class TestOpenXConstants:
    def test_name_the_openx_json_serde_and_its_paths_parameter(self) -> None:
        assert OPENX_JSON_SERDE == "org.openx.data.jsonserde.JsonSerDe"
        assert OPENX_PATHS_PARAMETER == "paths"


class TestStorageFormatForOpenXSchema:
    @pytest.mark.parametrize(("schema", "expected_paths"), TOP_LEVEL_PATHS)
    def test_paths_are_the_top_level_column_names_in_column_order(
        self, schema: Schema, expected_paths: str
    ) -> None:
        storage = text_format(OPENX_JSON_SERDE)

        derived = storage.for_schema(schema)

        assert derived.serde_parameters["paths"] == expected_paths

    def test_keeps_every_other_serde_parameter_verbatim(self) -> None:
        storage = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS)

        derived = storage.for_schema(SCHEMA)

        assert dict(derived.serde_parameters) == {
            **OPENX_SERDE_PARAMETERS,
            "paths": "id,price",
        }

    def test_replaces_a_stale_paths_parameter(self) -> None:
        storage = text_format(
            OPENX_JSON_SERDE, {**OPENX_SERDE_PARAMETERS, "paths": "legacy,id"}
        )

        derived = storage.for_schema(SCHEMA)

        assert dict(derived.serde_parameters) == {
            **OPENX_SERDE_PARAMETERS,
            "paths": "id,price",
        }

    def test_keeps_the_input_format_output_format_and_library(self) -> None:
        storage = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS)

        derived = storage.for_schema(SCHEMA)

        assert derived.input_format == TEXT_INPUT_FORMAT
        assert derived.output_format == TEXT_OUTPUT_FORMAT
        assert derived.serde_library == OPENX_JSON_SERDE

    def test_leaves_the_original_storage_format_unchanged(self) -> None:
        storage = text_format(OPENX_JSON_SERDE, {"paths": "legacy,id"})

        storage.for_schema(SCHEMA)

        assert storage == text_format(OPENX_JSON_SERDE, {"paths": "legacy,id"})
        assert dict(storage.serde_parameters) == {"paths": "legacy,id"}

    def test_derives_the_same_storage_format_again_for_the_same_schema(self) -> None:
        derived = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS).for_schema(
            SCHEMA
        )

        assert derived.for_schema(SCHEMA) == derived

    def test_derived_serde_parameters_are_immutable(self) -> None:
        derived = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS).for_schema(
            SCHEMA
        )

        assert not isinstance(derived.serde_parameters, MutableMapping)

    def test_equal_storage_formats_derive_equal_hash_alike_results(self) -> None:
        first = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS).for_schema(SCHEMA)
        second = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS).for_schema(
            SCHEMA
        )

        assert first == second
        assert hash(first) == hash(second)

    def test_different_schemas_derive_different_storage_formats(self) -> None:
        storage = text_format(OPENX_JSON_SERDE, OPENX_SERDE_PARAMETERS)

        first = storage.for_schema(SCHEMA)
        second = storage.for_schema(Schema((Column.of("id", "string"),)))

        assert first != second


class TestStorageFormatForSchemaOfOtherSerdes:
    @pytest.mark.parametrize("serde_parameters", NON_OPENX_SERDE_PARAMETERS)
    @pytest.mark.parametrize("builder", NON_OPENX_BUILDERS)
    def test_is_the_same_storage_format(
        self,
        builder: Callable[[Mapping[str, str]], StorageFormat],
        serde_parameters: Mapping[str, str],
    ) -> None:
        storage = builder(serde_parameters)

        derived = storage.for_schema(SCHEMA)

        assert derived == storage


class TestPartitionIndex:
    def test_accepts_name_and_keys(self) -> None:
        index = PartitionIndex("by_year_month", ("year", "month"))

        assert index.name == "by_year_month"
        assert index.keys == ("year", "month")

    @pytest.mark.parametrize("name", ["", " ", "\t\n"])
    def test_rejects_blank_names(self, name: str) -> None:
        with pytest.raises(CatalogError):
            PartitionIndex(name, ("year",))

    def test_rejects_empty_keys(self) -> None:
        with pytest.raises(CatalogError):
            PartitionIndex("by_year_month", ())

    @pytest.mark.parametrize("keys", [("year", "year"), ("year", "month", "year")])
    def test_rejects_duplicate_keys(self, keys: tuple[str, ...]) -> None:
        with pytest.raises(CatalogError):
            PartitionIndex("by_year_month", keys)


class TestCatalogTable:
    def test_accepts_partition_key_that_duplicates_a_column(self) -> None:
        schema = Schema((Column.of("id", "string"), Column.of("year", "int")))

        table = catalog_table(schema=schema, partition_keys=("year",))

        assert table.schema == schema
        assert table.partition_keys == ("year",)

    def test_accepts_missing_version_id(self) -> None:
        table = catalog_table(version_id=None)

        assert table.version_id is None

    @pytest.mark.parametrize(
        "snapshot", ["not json at all", ' \n{"Name": "inventory"}\n ']
    )
    def test_keeps_snapshot_verbatim(self, snapshot: str) -> None:
        table = catalog_table(snapshot=snapshot)

        assert table.snapshot == snapshot

    @pytest.mark.parametrize("other", DIFFERING_CATALOG_TABLES)
    def test_differs_from_a_table_with_any_single_field_changed(
        self, other: CatalogTable
    ) -> None:
        table = catalog_table()

        assert table != other

    @pytest.mark.parametrize("other", DIFFERING_CATALOG_TABLES)
    def test_tables_with_any_single_field_changed_stay_distinct_in_a_set(
        self, other: CatalogTable
    ) -> None:
        table = catalog_table()

        assert len({table, other}) == 2


class TestTableOwner:
    @pytest.mark.parametrize("build", TABLE_BUILDERS)
    def test_owner_is_read_from_the_crawlio_owner_parameter(
        self, build: TableBuilder
    ) -> None:
        table = build({"classification": "parquet", "crawlio.owner": "example-prod"})

        assert table.owner == "example-prod"

    @pytest.mark.parametrize("build", TABLE_BUILDERS)
    @pytest.mark.parametrize(
        "parameters",
        [
            {},
            {"classification": "parquet"},
            {"owner": "example-prod"},
            {"Crawlio.Owner": "example-prod"},
        ],
    )
    def test_owner_is_none_without_the_crawlio_owner_parameter(
        self, build: TableBuilder, parameters: Mapping[str, str]
    ) -> None:
        table = build(parameters)

        assert table.owner is None

    @pytest.mark.parametrize(
        ("parameters", "deployment", "expected"),
        [
            ({"crawlio.owner": "example-prod"}, "example-prod", True),
            ({"crawlio.owner": "other-team"}, "example-prod", False),
            ({"crawlio.owner": "Example-Prod"}, "example-prod", False),
            ({"classification": "parquet"}, "example-prod", False),
            ({}, "", False),
        ],
    )
    def test_catalog_table_is_owned_only_by_its_exact_owner(
        self, parameters: Mapping[str, str], deployment: str, expected: bool
    ) -> None:
        table = catalog_table(parameters)

        assert table.is_owned_by(deployment) is expected


class TestTableChangeId:
    def test_change_id_parameter_is_crawlio_change_id(self) -> None:
        assert CHANGE_ID_PARAMETER == "crawlio.changeId"

    def test_change_id_is_read_from_the_crawlio_change_id_parameter(self) -> None:
        table = catalog_table(
            {"classification": "parquet", "crawlio.changeId": "change-1"}
        )

        assert table.change_id == "change-1"

    @pytest.mark.parametrize(
        "parameters",
        [
            {},
            {"classification": "parquet"},
            {"changeId": "change-1"},
            {"crawlio.changeid": "change-1"},
            {"Crawlio.ChangeId": "change-1"},
            {"crawlio.owner": "example-prod"},
        ],
    )
    def test_change_id_is_none_without_the_crawlio_change_id_parameter(
        self, parameters: Mapping[str, str]
    ) -> None:
        table = catalog_table(parameters)

        assert table.change_id is None

    @pytest.mark.parametrize("stamp", ["", " ", " change-1 "])
    def test_change_id_is_the_parameter_value_verbatim_even_when_blank(
        self, stamp: str
    ) -> None:
        table = catalog_table({"crawlio.changeId": stamp})

        assert table.change_id == stamp
        table = catalog_table(
            {"crawlio.owner": "example-prod", "crawlio.changeId": "change-1"}
        )

        assert table.owner == "example-prod"
        assert table.change_id == "change-1"
        assert table.is_owned_by("example-prod") is True

    def test_owner_is_none_when_only_the_stamp_is_present(self) -> None:
        table = catalog_table({"crawlio.changeId": "example-prod"})

        assert table.change_id == "example-prod"
        assert table.owner is None
        assert table.is_owned_by("example-prod") is False

    def test_stamp_leaves_every_other_parameter_verbatim(self) -> None:
        parameters = {
            "classification": "parquet",
            "crawlio.owner": "example-prod",
            "crawlio.changeId": "change-1",
            "EXTERNAL": "TRUE",
        }

        table = catalog_table(parameters)

        assert table.change_id == "change-1"
        assert dict(table.parameters) == parameters


class TestNewTable:
    @pytest.mark.parametrize(
        "index",
        [
            partition_index(("year", "month")),
            partition_index(("year",)),
            partition_index(("month",)),
            partition_index(("month", "year")),
        ],
    )
    def test_accepts_index_over_all_or_some_partition_keys(
        self, index: PartitionIndex
    ) -> None:
        table = new_table(index=index)

        assert table.partition_index == index

    def test_accepts_table_without_index(self) -> None:
        table = NewTable(
            INVENTORY, SCHEMA, PARTITION_KEYS, LOCATION, storage_format(), {}
        )

        assert table.partition_index is None

    @pytest.mark.parametrize("partition_keys", [("year", "id"), ("price",)])
    def test_rejects_partition_key_named_like_a_column(
        self, partition_keys: tuple[str, ...]
    ) -> None:
        with pytest.raises(CatalogError):
            new_table(partition_keys=partition_keys)

    @pytest.mark.parametrize("partition_keys", [("Price",), ("year", "ID")])
    def test_rejects_partition_key_that_differs_from_a_column_only_by_case(
        self, partition_keys: tuple[str, ...]
    ) -> None:
        with pytest.raises(CatalogError):
            new_table(partition_keys=partition_keys)

    def test_accepts_unpartitioned_table(self) -> None:
        table = new_table(partition_keys=())

        assert table.partition_keys == ()
        assert table.partition_index is None

    @pytest.mark.parametrize("keys", [("year", "year"), ("year", "month", "year")])
    def test_rejects_duplicate_partition_keys(self, keys: tuple[str, ...]) -> None:
        with pytest.raises(CatalogError):
            new_table(partition_keys=keys)

    @pytest.mark.parametrize("index_keys", [("day",), ("year", "day"), ("id",)])
    def test_rejects_index_key_that_is_not_a_partition_key(
        self, index_keys: tuple[str, ...]
    ) -> None:
        with pytest.raises(CatalogError):
            new_table(index=partition_index(index_keys))

    def test_tables_with_equal_indexes_are_equal_and_hashable(self) -> None:
        first = new_table(index=partition_index())
        second = new_table(index=partition_index())

        assert first == second
        assert hash(first) == hash(second)

    @pytest.mark.parametrize("other", DIFFERING_NEW_TABLES)
    def test_differs_from_a_table_with_another_index(self, other: NewTable) -> None:
        table = new_table(index=partition_index())

        assert table != other


class TestCatalogPartition:
    def test_accepts_values_and_location(self) -> None:
        location = S3Location("example-lake", "inventory/2026/10/")

        partition = CatalogPartition(("2026", "10"), location)

        assert partition.values == ("2026", "10")
        assert partition.location == location

    def test_rejects_empty_values(self) -> None:
        with pytest.raises(CatalogError):
            catalog_partition(())


class TestTableVersion:
    @pytest.mark.parametrize(
        "updated_at",
        [
            UPDATED_AT,
            datetime(2026, 10, 27, 14, 30, tzinfo=timezone(timedelta(hours=-4))),
        ],
    )
    def test_accepts_timezone_aware_timestamps(self, updated_at: datetime) -> None:
        version = table_version(updated_at=updated_at)

        assert version.updated_at == updated_at

    @pytest.mark.parametrize("version_id", ["", " ", "\t\n"])
    def test_rejects_blank_version_ids(self, version_id: str) -> None:
        with pytest.raises(CatalogError):
            table_version(version_id=version_id)

    def test_rejects_naive_timestamps(self) -> None:
        with pytest.raises(CatalogError):
            table_version(updated_at=NAIVE_UPDATED_AT)


class TestImmutableParameters:
    @pytest.mark.parametrize("build", PARAMETERISED_BUILDERS)
    def test_is_not_affected_by_later_changes_to_the_source_mapping(
        self, build: ParameterisedBuilder
    ) -> None:
        source = {"classification": "parquet"}
        subject = build(source)

        source["classification"] = "csv"
        source["compressionType"] = "gzip"

        assert dict(parameters_of(subject)) == {"classification": "parquet"}

    @pytest.mark.parametrize("build", PARAMETERISED_BUILDERS)
    def test_exposes_a_read_only_mapping(self, build: ParameterisedBuilder) -> None:
        subject = build({"classification": "parquet"})

        assert not isinstance(parameters_of(subject), MutableMapping)

    @pytest.mark.parametrize("build", PARAMETERISED_BUILDERS)
    def test_objects_built_from_equal_mappings_are_equal_and_hashable(
        self, build: ParameterisedBuilder
    ) -> None:
        first = build({"classification": "parquet", "compressionType": "snappy"})
        second = build({"compressionType": "snappy", "classification": "parquet"})

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    @pytest.mark.parametrize("build", PARAMETERISED_BUILDERS)
    @pytest.mark.parametrize(
        "other",
        [
            {"classification": "csv"},
            {"typeOfData": "parquet"},
            {"classification": "parquet", "compressionType": "snappy"},
            {},
        ],
    )
    def test_objects_built_from_different_mappings_are_distinct_set_members(
        self, build: ParameterisedBuilder, other: Mapping[str, str]
    ) -> None:
        subject = build({"classification": "parquet"})

        assert subject != build(other)
        assert len({subject, build(other)}) == 2


class TestValueObjects:
    @pytest.mark.parametrize(("build", "field_name"), FROZEN_CASES)
    def test_cannot_be_modified(
        self, build: Callable[[], object], field_name: str
    ) -> None:
        instance = build()

        with pytest.raises(FrozenInstanceError):
            assign(instance, field_name, "changed")
