from dataclasses import replace

import pytest
from crawlio.domain.catalog import (
    OWNER_PARAMETER,
    NewTable,
    PartitionIndex,
    StorageFormat,
)
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import PartitionKey, PartitionLayout, S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.storage_formats import StorageFormats

from ..application.application_fixtures import (
    DAILY_LAYOUT,
    DEPLOYMENT,
    HOURLY_LAYOUT,
    INVENTORY_SCHEMA,
    PARTITION_INDEX_NAME,
    REGION_LAYOUT,
    SHADOW_DATABASE,
    UNPARTITIONED_LAYOUT,
    table_contract,
)

PARQUET_INPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
PARQUET_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
PARQUET_SERDE = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
TEXT_INPUT_FORMAT = "org.apache.hadoop.mapred.TextInputFormat"
TEXT_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"
LAZY_SIMPLE_SERDE = "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe"
OPEN_CSV_SERDE = "org.apache.hadoop.hive.serde2.OpenCSVSerde"
JSON_SERDE = "org.openx.data.jsonserde.JsonSerDe"

RATES_SCHEMA = Schema((Column.of("currency", "string"), Column.of("rate", "double")))

COMMA_DELIMITED_STORAGE = StorageFormat(
    TEXT_INPUT_FORMAT,
    TEXT_OUTPUT_FORMAT,
    LAZY_SIMPLE_SERDE,
    {"field.delim": ",", "serialization.format": ","},
)


def formats() -> StorageFormats:
    return StorageFormats()


def csv_contract(file_format: CsvFormat) -> TableContract:
    return table_contract("rates", file_format=file_format, baseline=RATES_SCHEMA)


def json_contract(file_format: JsonFormat) -> TableContract:
    return table_contract("customers", file_format=file_format)


def new_table_for(
    contract: TableContract, schema: Schema = INVENTORY_SCHEMA
) -> NewTable:
    return formats().new_table(contract, schema)


class TestParquetStorageFormat:
    def test_given_a_parquet_format_the_storage_format_uses_the_hive_parquet_classes(
        self,
    ) -> None:
        storage_format = formats().for_format(ParquetFormat())

        assert storage_format == StorageFormat(
            PARQUET_INPUT_FORMAT,
            PARQUET_OUTPUT_FORMAT,
            PARQUET_SERDE,
            {"serialization.format": "1"},
        )


class TestDelimitedCsvStorageFormat:
    @pytest.mark.parametrize(
        "delimiter",
        [
            pytest.param(",", id="comma"),
            pytest.param("|", id="pipe"),
            pytest.param("\t", id="tab"),
            pytest.param(";", id="semicolon"),
        ],
    )
    def test_given_a_csv_format_without_a_quote_character_the_storage_format_uses_lazy_simple_serde_with_the_delimiter(
        self, delimiter: str
    ) -> None:
        storage_format = formats().for_format(CsvFormat(delimiter=delimiter))

        assert storage_format == StorageFormat(
            TEXT_INPUT_FORMAT,
            TEXT_OUTPUT_FORMAT,
            LAZY_SIMPLE_SERDE,
            {"field.delim": delimiter, "serialization.format": delimiter},
        )

    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(CsvFormat(header_lines=0), id="headerless"),
            pytest.param(CsvFormat(compression=Compression.GZIP), id="gzip"),
            pytest.param(
                CsvFormat(header_lines=0, compression=Compression.GZIP),
                id="headerless-gzip",
            ),
        ],
    )
    def test_given_a_csv_format_with_another_header_or_compression_the_storage_format_is_unchanged(
        self, file_format: CsvFormat
    ) -> None:
        storage_format = formats().for_format(file_format)

        assert storage_format == COMMA_DELIMITED_STORAGE


class TestQuotedCsvStorageFormat:
    @pytest.mark.parametrize(
        ("delimiter", "quote_char"),
        [
            pytest.param(",", '"', id="comma-double-quote"),
            pytest.param(";", "'", id="semicolon-single-quote"),
            pytest.param("\t", '"', id="tab-double-quote"),
        ],
    )
    def test_given_a_csv_format_with_a_quote_character_the_storage_format_uses_open_csv_serde_with_separator_and_quote(
        self, delimiter: str, quote_char: str
    ) -> None:
        storage_format = formats().for_format(
            CsvFormat(delimiter=delimiter, quote_char=quote_char)
        )

        assert storage_format == StorageFormat(
            TEXT_INPUT_FORMAT,
            TEXT_OUTPUT_FORMAT,
            OPEN_CSV_SERDE,
            {"separatorChar": delimiter, "quoteChar": quote_char},
        )

    def test_given_a_headerless_gzip_csv_format_with_a_quote_character_the_storage_format_still_uses_open_csv_serde(
        self,
    ) -> None:
        file_format = CsvFormat(
            quote_char='"', header_lines=0, compression=Compression.GZIP
        )

        storage_format = formats().for_format(file_format)

        assert storage_format == StorageFormat(
            TEXT_INPUT_FORMAT,
            TEXT_OUTPUT_FORMAT,
            OPEN_CSV_SERDE,
            {"separatorChar": ",", "quoteChar": '"'},
        )


class TestJsonStorageFormat:
    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(JsonFormat(), id="plain"),
            pytest.param(JsonFormat(compression=Compression.GZIP), id="gzip"),
        ],
    )
    def test_given_a_json_format_the_storage_format_uses_the_openx_serde_without_parameters(
        self, file_format: JsonFormat
    ) -> None:
        storage_format = formats().for_format(file_format)

        assert storage_format == StorageFormat(
            TEXT_INPUT_FORMAT, TEXT_OUTPUT_FORMAT, JSON_SERDE
        )
        assert dict(storage_format.serde_parameters) == {}


class TestTableParameters:
    def test_given_a_parquet_contract_its_parameters_declare_parquet_without_compression(
        self,
    ) -> None:
        parameters = formats().table_parameters(table_contract())

        assert parameters == {
            "classification": "parquet",
            "compressionType": "none",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
        }

    def test_given_a_plain_json_lines_contract_its_parameters_declare_json_without_compression(
        self,
    ) -> None:
        parameters = formats().table_parameters(json_contract(JsonFormat()))

        assert parameters == {
            "classification": "json",
            "compressionType": "none",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
        }

    def test_given_a_gzip_json_lines_contract_its_parameters_declare_classification_json_and_compression_type_gzip(
        self,
    ) -> None:
        contract = json_contract(JsonFormat(compression=Compression.GZIP))

        parameters = formats().table_parameters(contract)

        assert parameters == {
            "classification": "json",
            "compressionType": "gzip",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
        }

    def test_given_a_csv_contract_with_a_header_its_parameters_skip_one_header_line(
        self,
    ) -> None:
        parameters = formats().table_parameters(csv_contract(CsvFormat()))

        assert parameters == {
            "classification": "csv",
            "compressionType": "none",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
            "skip.header.line.count": "1",
        }

    def test_given_a_headerless_csv_contract_its_parameters_do_not_skip_header_lines(
        self,
    ) -> None:
        parameters = formats().table_parameters(csv_contract(CsvFormat(header_lines=0)))

        assert parameters == {
            "classification": "csv",
            "compressionType": "none",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
        }

    def test_given_a_gzip_csv_contract_with_a_header_its_parameters_declare_gzip_and_skip_the_header(
        self,
    ) -> None:
        contract = csv_contract(CsvFormat(compression=Compression.GZIP))

        parameters = formats().table_parameters(contract)

        assert parameters == {
            "classification": "csv",
            "compressionType": "gzip",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
            "skip.header.line.count": "1",
        }

    def test_given_a_quoted_csv_contract_its_classification_stays_csv(self) -> None:
        contract = csv_contract(CsvFormat(quote_char='"'))

        parameters = formats().table_parameters(contract)

        assert parameters["classification"] == "csv"

    def test_given_a_contract_of_another_deployment_the_owner_parameter_names_that_deployment(
        self,
    ) -> None:
        contract = replace(table_contract(), deployment="example-eu")

        parameters = formats().table_parameters(contract)

        assert parameters[OWNER_PARAMETER] == "example-eu"

    def test_given_a_shadow_contract_the_owner_parameter_is_still_the_deployment(
        self,
    ) -> None:
        contract = table_contract(mode=TableMode.SHADOW, database=SHADOW_DATABASE)

        parameters = formats().table_parameters(contract)

        assert parameters[OWNER_PARAMETER] == DEPLOYMENT

    @pytest.mark.parametrize(
        ("file_format", "expected_skip"),
        [
            pytest.param(CsvFormat(quote_char='"'), "1", id="quoted-with-header"),
            pytest.param(CsvFormat(delimiter="\t"), "1", id="tab-with-header"),
            pytest.param(
                CsvFormat(quote_char='"', header_lines=0), None, id="quoted-headerless"
            ),
            pytest.param(
                CsvFormat(delimiter="|", header_lines=0, compression=Compression.GZIP),
                None,
                id="pipe-headerless-gzip",
            ),
        ],
    )
    def test_given_a_csv_contract_with_any_delimiter_or_quote_the_header_is_skipped_only_when_the_file_has_one(
        self, file_format: CsvFormat, expected_skip: str | None
    ) -> None:
        parameters = formats().table_parameters(csv_contract(file_format))

        assert parameters.get("skip.header.line.count") == expected_skip

    def test_given_parameters_that_were_modified_by_a_caller_the_next_call_is_unaffected(
        self,
    ) -> None:
        contract = table_contract()
        first = formats().table_parameters(contract)
        first["classification"] = "tampered"
        first["extra"] = "value"

        second = formats().table_parameters(contract)

        assert second == {
            "classification": "parquet",
            "compressionType": "none",
            "typeOfData": "file",
            OWNER_PARAMETER: DEPLOYMENT,
        }


class TestTableSchema:
    def test_given_a_layout_without_partition_keys_the_observed_schema_is_returned_unchanged(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("region", "string"),
                Column.of("arrivalyear", "string"),
                Column.of("id", "bigint"),
            )
        )

        schema = formats().table_schema(
            table_contract(layout=UNPARTITIONED_LAYOUT), observed
        )

        assert schema == observed

    def test_given_observed_columns_named_like_partition_keys_they_are_dropped_and_the_others_keep_their_order(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("arrivalhour", "int"),
                Column.of("quantity", "int"),
                Column.of("arrivalyear", "string"),
                Column.of("id", "bigint"),
                Column.of("arrivalday", "string"),
                Column.of("name", "string"),
            )
        )

        schema = formats().table_schema(table_contract(layout=HOURLY_LAYOUT), observed)

        assert schema == Schema(
            (
                Column.of("quantity", "int"),
                Column.of("id", "bigint"),
                Column.of("name", "string"),
            )
        )

    @pytest.mark.parametrize(
        "observed_name",
        [
            pytest.param("region", id="lowercase"),
            pytest.param("REGION", id="uppercase"),
            pytest.param("Region", id="capitalised"),
        ],
    )
    def test_given_a_partition_key_declared_with_capital_letters_the_observed_column_is_dropped_whatever_its_spelling(
        self, observed_name: str
    ) -> None:
        layout = PartitionLayout((PartitionKey("Region", "Region={value}"),))
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of(observed_name, "string"),
                Column.of("name", "string"),
            )
        )

        schema = formats().table_schema(table_contract(layout=layout), observed)

        assert schema == INVENTORY_SCHEMA

    def test_given_columns_whose_names_merely_contain_a_partition_key_they_are_kept(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("region_name", "string"),
                Column.of("regional", "string"),
                Column.of("subregion", "string"),
                Column.of("region", "string"),
            )
        )

        schema = formats().table_schema(table_contract(layout=REGION_LAYOUT), observed)

        assert schema.names == ("region_name", "regional", "subregion")

    def test_given_a_schema_that_was_already_projected_a_second_projection_changes_nothing(
        self,
    ) -> None:
        contract = table_contract(layout=REGION_LAYOUT)
        observed = Schema(
            (
                Column.of("id", "bigint", "primary key"),
                Column.of("region", "string"),
                Column.of("tags", "array<string>"),
            )
        )
        projected = formats().table_schema(contract, observed)

        projected_again = formats().table_schema(contract, projected)

        assert projected_again == projected
        assert projected.names == ("id", "tags")


class TestNewTableIdentity:
    def test_given_a_contract_the_new_table_is_named_after_its_database_and_name(
        self,
    ) -> None:
        new_table = new_table_for(table_contract("inventory"))

        assert new_table.ref == TableRef("example_db", "inventory")

    def test_given_a_shadow_contract_the_new_table_lives_in_the_shadow_database(
        self,
    ) -> None:
        contract = table_contract(mode=TableMode.SHADOW, database=SHADOW_DATABASE)

        new_table = new_table_for(contract)

        assert new_table.ref == TableRef(SHADOW_DATABASE, "inventory")

    def test_given_a_contract_the_new_table_is_located_at_the_contract_location(
        self,
    ) -> None:
        new_table = new_table_for(table_contract("rates", baseline=RATES_SCHEMA))

        assert new_table.location == S3Location("example-lake", "lake/rates/")

    def test_given_an_hourly_layout_the_partition_keys_follow_the_layout_order(
        self,
    ) -> None:
        new_table = new_table_for(table_contract(layout=HOURLY_LAYOUT))

        assert new_table.partition_keys == (
            "arrivalyear",
            "arrivalmonth",
            "arrivalday",
            "arrivalhour",
        )

    def test_given_a_daily_layout_the_partition_keys_are_the_first_three_layout_keys(
        self,
    ) -> None:
        new_table = new_table_for(table_contract(layout=DAILY_LAYOUT))

        assert new_table.partition_keys == (
            "arrivalyear",
            "arrivalmonth",
            "arrivalday",
        )

    def test_given_an_unpartitioned_layout_the_new_table_has_no_partition_keys(
        self,
    ) -> None:
        new_table = new_table_for(table_contract(layout=UNPARTITIONED_LAYOUT))

        assert new_table.partition_keys == ()


class TestNewTableSchema:
    def test_given_an_observed_schema_without_partition_columns_the_new_table_keeps_it_as_is(
        self,
    ) -> None:
        new_table = new_table_for(
            table_contract(layout=REGION_LAYOUT), INVENTORY_SCHEMA
        )

        assert new_table.schema == INVENTORY_SCHEMA

    def test_given_a_layout_whose_key_also_appears_in_the_observed_schema_the_new_table_drops_that_column_and_keeps_it_as_a_partition_key(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("region", "string"),
                Column.of("name", "string"),
            )
        )

        new_table = new_table_for(table_contract(layout=REGION_LAYOUT), observed)

        assert new_table.schema == INVENTORY_SCHEMA
        assert new_table.partition_keys == ("region",)

    def test_given_several_partition_columns_in_the_observed_schema_the_new_table_drops_them_all_and_keeps_the_other_columns_in_order(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("arrivalyear", "string"),
                Column.of("id", "bigint"),
                Column.of("arrivalhour", "int"),
                Column.of("name", "string"),
                Column.of("arrivalmonth", "string"),
                Column.of("quantity", "int"),
            )
        )

        new_table = new_table_for(table_contract(layout=HOURLY_LAYOUT), observed)

        assert new_table.schema == Schema(
            (
                Column.of("id", "bigint"),
                Column.of("name", "string"),
                Column.of("quantity", "int"),
            )
        )
        assert new_table.partition_keys == (
            "arrivalyear",
            "arrivalmonth",
            "arrivalday",
            "arrivalhour",
        )

    def test_given_commented_and_nested_columns_beside_a_partition_column_the_new_table_keeps_them_unchanged(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint", "primary key"),
                Column.of("region", "string"),
                Column.of("tags", "array<string>"),
            )
        )

        new_table = new_table_for(table_contract(layout=REGION_LAYOUT), observed)

        assert new_table.schema == Schema(
            (
                Column.of("id", "bigint", "primary key"),
                Column.of("tags", "array<string>"),
            )
        )

    def test_given_a_partition_key_declared_with_capital_letters_the_matching_observed_column_is_still_dropped(
        self,
    ) -> None:
        layout = PartitionLayout((PartitionKey("Region", "Region={value}"),))
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("region", "string"),
                Column.of("name", "string"),
            )
        )

        new_table = new_table_for(table_contract(layout=layout), observed)

        assert new_table.schema == INVENTORY_SCHEMA

    def test_given_an_unpartitioned_layout_a_column_named_like_a_partition_key_is_kept(
        self,
    ) -> None:
        observed = Schema((Column.of("id", "bigint"), Column.of("region", "string")))

        new_table = new_table_for(table_contract(layout=UNPARTITIONED_LAYOUT), observed)

        assert new_table.schema == observed

    def test_given_an_observed_schema_with_only_partition_columns_the_new_table_schema_is_empty(
        self,
    ) -> None:
        observed = Schema((Column.of("region", "string"),))

        new_table = new_table_for(table_contract(layout=REGION_LAYOUT), observed)

        assert new_table.schema == Schema(())


class TestNewTableStorage:
    @pytest.mark.parametrize(
        ("contract", "expected_storage"),
        [
            pytest.param(
                table_contract(),
                StorageFormat(
                    PARQUET_INPUT_FORMAT,
                    PARQUET_OUTPUT_FORMAT,
                    PARQUET_SERDE,
                    {"serialization.format": "1"},
                ),
                id="parquet",
            ),
            pytest.param(csv_contract(CsvFormat()), COMMA_DELIMITED_STORAGE, id="csv"),
            pytest.param(
                csv_contract(CsvFormat(delimiter="|", quote_char='"')),
                StorageFormat(
                    TEXT_INPUT_FORMAT,
                    TEXT_OUTPUT_FORMAT,
                    OPEN_CSV_SERDE,
                    {"separatorChar": "|", "quoteChar": '"'},
                ),
                id="quoted-csv",
            ),
            pytest.param(
                json_contract(JsonFormat(compression=Compression.GZIP)),
                StorageFormat(
                    TEXT_INPUT_FORMAT,
                    TEXT_OUTPUT_FORMAT,
                    JSON_SERDE,
                    {"paths": "id,name"},
                ),
                id="gzip-json",
            ),
        ],
    )
    def test_given_a_contract_the_new_table_stores_with_the_storage_format_of_its_file_format(
        self, contract: TableContract, expected_storage: StorageFormat
    ) -> None:
        new_table = new_table_for(contract)

        assert new_table.storage_format == expected_storage

    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(ParquetFormat(), id="parquet"),
            pytest.param(CsvFormat(), id="csv"),
            pytest.param(JsonFormat(compression=Compression.GZIP), id="gzip-json"),
        ],
    )
    def test_given_a_contract_the_new_table_carries_the_table_parameters_of_the_contract(
        self, file_format: FileFormat
    ) -> None:
        contract = table_contract(file_format=file_format, baseline=RATES_SCHEMA)

        new_table = new_table_for(contract)

        assert new_table.parameters == formats().table_parameters(contract)

    def test_given_a_contract_the_new_table_is_owned_by_the_contract_deployment(
        self,
    ) -> None:
        new_table = new_table_for(table_contract())

        assert new_table.owner == DEPLOYMENT


class TestNewTableOpenxPaths:
    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(JsonFormat(), id="plain"),
            pytest.param(JsonFormat(compression=Compression.GZIP), id="gzip"),
        ],
    )
    def test_given_a_json_contract_the_new_table_lists_its_columns_as_the_serde_paths(
        self, file_format: JsonFormat
    ) -> None:
        new_table = new_table_for(json_contract(file_format), RATES_SCHEMA)

        assert new_table.storage_format == StorageFormat(
            TEXT_INPUT_FORMAT,
            TEXT_OUTPUT_FORMAT,
            JSON_SERDE,
            {"paths": "currency,rate"},
        )

    def test_given_columns_out_of_alphabetical_order_the_paths_keep_the_column_order(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("quantity", "int"),
                Column.of("id", "bigint"),
                Column.of("name", "string"),
            )
        )

        new_table = new_table_for(json_contract(JsonFormat()), observed)

        assert dict(new_table.storage_format.serde_parameters) == {
            "paths": "quantity,id,name"
        }

    def test_given_observed_partition_columns_the_paths_leave_them_out(self) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("arrivalyear", "string"),
                Column.of("name", "string"),
                Column.of("arrivalhour", "string"),
            )
        )

        new_table = new_table_for(json_contract(JsonFormat()), observed)

        assert new_table.schema.names == ("id", "name")
        assert dict(new_table.storage_format.serde_parameters) == {"paths": "id,name"}

    def test_given_an_unpartitioned_layout_the_paths_list_every_observed_column(
        self,
    ) -> None:
        contract = table_contract(
            "customers", file_format=JsonFormat(), layout=UNPARTITIONED_LAYOUT
        )
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("arrivalyear", "string"),
                Column.of("name", "string"),
            )
        )

        new_table = new_table_for(contract, observed)

        assert dict(new_table.storage_format.serde_parameters) == {
            "paths": "id,arrivalyear,name"
        }

    def test_given_nested_columns_the_paths_name_only_the_top_level_columns(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("details", "struct<size:int,color:string>"),
                Column.of("tags", "array<string>"),
            )
        )

        new_table = new_table_for(json_contract(JsonFormat()), observed)

        assert dict(new_table.storage_format.serde_parameters) == {
            "paths": "id,details,tags"
        }

    def test_given_a_json_contract_the_paths_stay_out_of_the_table_parameters(
        self,
    ) -> None:
        contract = json_contract(JsonFormat())

        new_table = new_table_for(contract)

        assert "paths" not in new_table.parameters
        assert new_table.parameters == formats().table_parameters(contract)

    def test_given_tables_created_for_two_schemas_each_carries_its_own_paths(
        self,
    ) -> None:
        contract = json_contract(JsonFormat())

        rates = new_table_for(contract, RATES_SCHEMA)
        inventory = new_table_for(contract, INVENTORY_SCHEMA)

        assert rates.storage_format.serde_parameters["paths"] == "currency,rate"
        assert inventory.storage_format.serde_parameters["paths"] == "id,name"
        assert dict(formats().for_format(contract.file_format).serde_parameters) == {}

    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(ParquetFormat(), id="parquet"),
            pytest.param(CsvFormat(), id="csv"),
            pytest.param(CsvFormat(delimiter="|", quote_char='"'), id="quoted-csv"),
        ],
    )
    def test_given_a_parquet_or_csv_contract_the_storage_format_has_no_paths(
        self, file_format: FileFormat
    ) -> None:
        contract = table_contract(
            "rates", file_format=file_format, baseline=RATES_SCHEMA
        )

        new_table = new_table_for(contract, RATES_SCHEMA)

        assert new_table.storage_format == formats().for_format(file_format)
        assert "paths" not in new_table.storage_format.serde_parameters


class TestNewTablePartitionIndex:
    def test_given_a_named_index_and_a_partitioned_layout_the_new_table_indexes_all_partition_keys_in_order(
        self,
    ) -> None:
        new_table = new_table_for(table_contract(layout=HOURLY_LAYOUT))

        assert new_table.partition_index == PartitionIndex(
            PARTITION_INDEX_NAME,
            ("arrivalyear", "arrivalmonth", "arrivalday", "arrivalhour"),
        )

    def test_given_a_daily_layout_the_index_covers_only_the_daily_keys(self) -> None:
        new_table = new_table_for(table_contract(layout=DAILY_LAYOUT))

        assert new_table.partition_index == PartitionIndex(
            PARTITION_INDEX_NAME, ("arrivalyear", "arrivalmonth", "arrivalday")
        )

    def test_given_a_custom_index_name_the_new_table_uses_it(self) -> None:
        contract = table_contract(
            layout=REGION_LAYOUT, partition_index_name="by_region"
        )

        new_table = new_table_for(contract)

        assert new_table.partition_index == PartitionIndex("by_region", ("region",))

    def test_given_a_contract_without_an_index_name_the_new_table_has_no_index(
        self,
    ) -> None:
        contract = table_contract(layout=HOURLY_LAYOUT, partition_index_name=None)

        new_table = new_table_for(contract)

        assert new_table.partition_index is None

    def test_given_an_unpartitioned_layout_the_new_table_has_no_index_even_when_the_contract_names_one(
        self,
    ) -> None:
        contract = table_contract(
            layout=UNPARTITIONED_LAYOUT, partition_index_name=PARTITION_INDEX_NAME
        )

        new_table = new_table_for(contract)

        assert new_table.partition_index is None


class TestNewTableAsAWhole:
    def test_given_a_parquet_contract_the_new_table_combines_identity_schema_storage_parameters_and_index(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("arrivalyear", "string"),
                Column.of("name", "string"),
            )
        )

        new_table = new_table_for(table_contract("inventory"), observed)

        assert new_table == NewTable(
            ref=TableRef("example_db", "inventory"),
            schema=INVENTORY_SCHEMA,
            partition_keys=(
                "arrivalyear",
                "arrivalmonth",
                "arrivalday",
                "arrivalhour",
            ),
            location=S3Location("example-lake", "lake/inventory/"),
            storage_format=StorageFormat(
                PARQUET_INPUT_FORMAT,
                PARQUET_OUTPUT_FORMAT,
                PARQUET_SERDE,
                {"serialization.format": "1"},
            ),
            parameters={
                "classification": "parquet",
                "compressionType": "none",
                "typeOfData": "file",
                OWNER_PARAMETER: DEPLOYMENT,
            },
            partition_index=PartitionIndex(
                PARTITION_INDEX_NAME,
                ("arrivalyear", "arrivalmonth", "arrivalday", "arrivalhour"),
            ),
        )
