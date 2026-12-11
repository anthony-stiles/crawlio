import pytest
from crawlio.application.partition_contents import PartitionContents
from crawlio.domain.contract import TableContract
from crawlio.domain.file_format import Compression, CsvFormat, JsonFormat
from crawlio.domain.layout import LayoutMismatch, S3Location

from .application_fixtures import (
    BUCKET,
    INVENTORY_SCHEMA,
    UNPARTITIONED_LAYOUT,
    Lake,
    table_contract,
)

INVENTORY = table_contract(exclude=("**/*.crc",))
RATES = table_contract("rates")
CUSTOMERS = table_contract("customers")
CSV_CUSTOMERS = table_contract(
    "customers",
    file_format=CsvFormat(compression=Compression.GZIP),
    baseline=INVENTORY_SCHEMA,
    exclude=("**/*.crc",),
)
JSON_RATES = table_contract(
    "rates", file_format=JsonFormat(compression=Compression.GZIP), exclude=("**/*.crc",)
)
UNPARTITIONED_RATES = table_contract("rates", layout=UNPARTITIONED_LAYOUT)
VALUES = ("2026", "10", "27", "14")
OTHER_VALUES = ("2026", "10", "27", "15")
DIRECTORY = S3Location(
    BUCKET,
    "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
RATES_DIRECTORY = S3Location(
    BUCKET,
    "lake/rates/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
CUSTOMERS_DIRECTORY = S3Location(
    BUCKET,
    "lake/customers/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
PARENT_DIRECTORY = S3Location(
    BUCKET, "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/"
)
NON_DATA_FILE_NAMES = [
    pytest.param("_SUCCESS", id="success-marker"),
    pytest.param(".tmp/part-9.parquet", id="hidden-directory"),
    pytest.param("part-9.parquet_$folder$", id="folder-marker"),
    pytest.param("", id="directory-marker"),
    pytest.param("part-9.parquet.crc", id="excluded-by-the-contract"),
    pytest.param("nested/part-9.parquet", id="nested-deeper"),
    pytest.param("arrivalMinute=05/part-9.parquet", id="deeper-partition-level"),
    pytest.param("a/b/part-9.parquet", id="deeply-nested"),
]
FORMAT_DATA_FILE_NAMES = [
    pytest.param(CSV_CUSTOMERS, "part-0.csv", id="csv"),
    pytest.param(CSV_CUSTOMERS, "part-0.csv.gz", id="gzip-csv"),
    pytest.param(CSV_CUSTOMERS, "part-00000", id="csv-without-extension"),
    pytest.param(CSV_CUSTOMERS, "part-0.parquet", id="csv-table-with-a-parquet-name"),
    pytest.param(JSON_RATES, "part-0.json", id="json"),
    pytest.param(JSON_RATES, "part-0.json.gz", id="gzip-json"),
    pytest.param(JSON_RATES, "part-0.jsonl.gz", id="gzip-json-lines"),
    pytest.param(JSON_RATES, "part-00000", id="json-without-extension"),
]
FORMAT_NON_DATA_FILE_NAMES = [
    pytest.param(CSV_CUSTOMERS, "_SUCCESS", id="csv-success-marker"),
    pytest.param(CSV_CUSTOMERS, ".part-0.csv.gz", id="csv-hidden-file"),
    pytest.param(CSV_CUSTOMERS, "part-0.csv.gz.crc", id="csv-excluded-by-the-contract"),
    pytest.param(CSV_CUSTOMERS, "nested/part-0.csv.gz", id="csv-nested-deeper"),
    pytest.param(JSON_RATES, "_SUCCESS", id="json-success-marker"),
    pytest.param(JSON_RATES, "part-0.json.gz_$folder$", id="json-folder-marker"),
    pytest.param(JSON_RATES, "part-0.json.gz.crc", id="json-excluded-by-the-contract"),
    pytest.param(JSON_RATES, "nested/part-0.json.gz", id="json-nested-deeper"),
]


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


@pytest.fixture
def contents(lake: Lake) -> PartitionContents:
    return PartitionContents(lake.objects, lake.registry(INVENTORY, RATES, CUSTOMERS))


class TestPartitionContentsDataObjects:
    def test_lists_the_data_objects_of_the_partition_in_listing_order(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        second = lake.put_in_partition(INVENTORY, VALUES, "part-1.parquet", b"two")
        first = lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"one")

        data_objects = contents.data_objects(INVENTORY, DIRECTORY)

        assert data_objects == (first, second)

    def test_returns_nothing_for_a_partition_without_objects(
        self, contents: PartitionContents
    ) -> None:
        data_objects = contents.data_objects(INVENTORY, DIRECTORY)

        assert data_objects == ()

    @pytest.mark.parametrize("file_name", NON_DATA_FILE_NAMES)
    def test_leaves_out_objects_that_are_not_data(
        self, lake: Lake, contents: PartitionContents, file_name: str
    ) -> None:
        data = lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"data")
        lake.put_in_partition(INVENTORY, VALUES, file_name, b"not data")

        data_objects = contents.data_objects(INVENTORY, DIRECTORY)

        assert data_objects == (data,)

    def test_does_not_count_objects_of_other_partitions(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        data = lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"one")
        lake.put_in_partition(INVENTORY, OTHER_VALUES, "part-0.parquet", b"two")

        data_objects = contents.data_objects(INVENTORY, DIRECTORY)

        assert data_objects == (data,)

    def test_does_not_count_child_partitions_of_a_parent_directory(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"one")
        lake.put_in_partition(INVENTORY, OTHER_VALUES, "part-0.parquet", b"two")

        data_objects = contents.data_objects(INVENTORY, PARENT_DIRECTORY)

        assert data_objects == ()

    def test_does_not_count_objects_of_another_table(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(RATES, VALUES, "part-0.parquet", b"rates")

        data_objects = contents.data_objects(INVENTORY, RATES_DIRECTORY)

        assert data_objects == ()

    def test_does_not_count_objects_of_another_table_with_an_equally_long_location(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(CUSTOMERS, VALUES, "part-0.parquet", b"customers")

        data_objects = contents.data_objects(RATES, CUSTOMERS_DIRECTORY)

        assert data_objects == ()

    def test_counts_the_objects_of_the_requested_table_only(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        inventory_object = lake.put_in_partition(
            INVENTORY, VALUES, "part-0.parquet", b"inventory"
        )
        rates_object = lake.put_in_partition(RATES, VALUES, "part-0.parquet", b"rates")

        assert contents.data_objects(INVENTORY, DIRECTORY) == (inventory_object,)
        assert contents.data_objects(RATES, RATES_DIRECTORY) == (rates_object,)


class TestPartitionContentsHasData:
    def test_has_data_when_a_data_object_exists(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"data")

        assert contents.has_data(INVENTORY, DIRECTORY)

    def test_has_no_data_when_the_directory_is_empty(
        self, contents: PartitionContents
    ) -> None:
        assert not contents.has_data(INVENTORY, DIRECTORY)

    @pytest.mark.parametrize("file_name", NON_DATA_FILE_NAMES)
    def test_has_no_data_when_only_objects_that_are_not_data_exist(
        self, lake: Lake, contents: PartitionContents, file_name: str
    ) -> None:
        lake.put_in_partition(INVENTORY, VALUES, file_name, b"not data")

        assert not contents.has_data(INVENTORY, DIRECTORY)

    def test_has_no_data_once_the_only_data_object_is_deleted(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(INVENTORY, VALUES, "_SUCCESS", b"")
        data = lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"data")

        lake.objects.delete(data.key)

        assert not contents.has_data(INVENTORY, DIRECTORY)

    def test_has_no_data_for_a_parent_directory_of_populated_partitions(
        self, lake: Lake, contents: PartitionContents
    ) -> None:
        lake.put_in_partition(INVENTORY, VALUES, "part-0.parquet", b"data")

        assert not contents.has_data(INVENTORY, PARENT_DIRECTORY)


class TestPartitionContentsFileFormats:
    @pytest.mark.parametrize(("contract", "file_name"), FORMAT_DATA_FILE_NAMES)
    def test_counts_a_data_object_of_a_csv_or_json_table_whatever_its_extension(
        self, lake: Lake, contract: TableContract, file_name: str
    ) -> None:
        formatted_contents = PartitionContents(lake.objects, lake.registry(contract))
        directory = PartitionContents.directory_of(contract, VALUES)
        data = lake.put_in_partition(contract, VALUES, file_name, b"data")

        data_objects = formatted_contents.data_objects(contract, directory)

        assert data_objects == (data,)
        assert formatted_contents.has_data(contract, directory)

    @pytest.mark.parametrize(("contract", "file_name"), FORMAT_NON_DATA_FILE_NAMES)
    def test_leaves_out_objects_that_are_not_data_in_a_csv_or_json_table(
        self, lake: Lake, contract: TableContract, file_name: str
    ) -> None:
        formatted_contents = PartitionContents(lake.objects, lake.registry(contract))
        directory = PartitionContents.directory_of(contract, VALUES)
        lake.put_in_partition(contract, VALUES, file_name, b"not data")

        data_objects = formatted_contents.data_objects(contract, directory)

        assert data_objects == ()
        assert not formatted_contents.has_data(contract, directory)


class TestPartitionContentsUnpartitionedTable:
    def test_uses_the_table_location_as_the_only_directory(self) -> None:
        directory = PartitionContents.directory_of(UNPARTITIONED_RATES, ())

        assert directory == UNPARTITIONED_RATES.location

    def test_counts_the_objects_at_the_table_root_but_not_nested_ones(
        self, lake: Lake
    ) -> None:
        unpartitioned_contents = PartitionContents(
            lake.objects, lake.registry(UNPARTITIONED_RATES)
        )
        root_object = lake.put_in_partition(
            UNPARTITIONED_RATES, (), "part-0.parquet", b"root"
        )
        lake.put_in_partition(UNPARTITIONED_RATES, (), "nested/part-1.parquet", b"deep")

        data_objects = unpartitioned_contents.data_objects(
            UNPARTITIONED_RATES, UNPARTITIONED_RATES.location
        )

        assert data_objects == (root_object,)


class TestPartitionContentsDirectory:
    def test_renders_the_partition_directory_below_the_table_location(self) -> None:
        directory = PartitionContents.directory_of(INVENTORY, VALUES)

        assert directory == DIRECTORY

    def test_rejects_values_that_do_not_fit_the_layout(self) -> None:
        with pytest.raises(LayoutMismatch):
            PartitionContents.directory_of(INVENTORY, ("2026", "10"))
