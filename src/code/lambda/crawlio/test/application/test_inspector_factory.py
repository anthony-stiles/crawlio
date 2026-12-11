import gzip
from dataclasses import replace
from datetime import datetime

import pytest
from crawlio.application.inspector_factory import (
    InspectorFactory,
    InspectorFactoryError,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount, RecordCountQuality
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.schema import Column, Schema
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.formats.parquet import FooterDecoder, ParquetFooter
from crawlio.ports.byte_source import ByteSource

from .application_fixtures import (
    INVENTORY_SCHEMA,
    Lake,
    csv_bytes,
    json_lines_bytes,
    parquet_bytes,
    table_contract,
)

HOURLY_VALUES = ("2026", "10", "28", "15")
INVENTORY_WITH_BIGINT_QUANTITY = INVENTORY_SCHEMA.with_columns(
    (Column.of("quantity", "bigint"),)
)
SMALL_LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=200)
TINY_HEAD_LIMITS = InspectionLimits(text_head_bytes=4)
SMALL_DECOMPRESSED_LIMITS = InspectionLimits(exact_count_max_bytes=100)
OVERFLOWING_HEAD_LIMITS = InspectionLimits(
    text_head_bytes=200, exact_count_max_bytes=100
)
MINIMUM_TAIL_LIMITS = InspectionLimits(parquet_tail_bytes=8)
INVENTORY_HEADER = ["id", "name"]
INVENTORY_ROWS = [["1", "a"], ["2", "b"], ["3", "c"]]
MANY_INVENTORY_ROWS = [[str(number), f"name{number}"] for number in range(100)]
MANY_INVENTORY_DOCUMENTS = [
    {"id": number, "name": f"name{number}"} for number in range(100)
]


class FixedFooterDecoder:
    def __init__(self, footer: ParquetFooter) -> None:
        self._footer = footer

    def decode(self, footer: bytes) -> ParquetFooter:
        return self._footer


class RecordingSource:
    def __init__(self, source: ByteSource) -> None:
        self._source = source
        self.read_lengths: list[int] = []

    @property
    def key(self) -> str:
        return self._source.key

    @property
    def size(self) -> int:
        return self._source.size

    @property
    def etag(self) -> str:
        return self._source.etag

    @property
    def last_modified(self) -> datetime | None:
        return self._source.last_modified

    def read_range(self, offset: int, length: int) -> bytes:
        self.read_lengths.append(length)

        return self._source.read_range(offset, length)


def parquet_contract() -> TableContract:
    return table_contract("inventory")


def csv_contract(file_format: CsvFormat) -> TableContract:
    return table_contract(
        "inventory", file_format=file_format, baseline=INVENTORY_SCHEMA
    )


def json_contract(file_format: JsonFormat) -> TableContract:
    return table_contract("customers", file_format=file_format)


GZIP_INVENTORY_CASES = [
    pytest.param(
        csv_contract(CsvFormat(compression=Compression.GZIP)),
        gzip.compress(csv_bytes(MANY_INVENTORY_ROWS, header=INVENTORY_HEADER)),
        id="csv",
    ),
    pytest.param(
        json_contract(JsonFormat(compression=Compression.GZIP)),
        gzip.compress(json_lines_bytes(MANY_INVENTORY_DOCUMENTS)),
        id="json",
    ),
]


def inspect_with(
    factory: InspectorFactory,
    lake: Lake,
    contract: TableContract,
    file_name: str,
    data: bytes,
) -> InspectionResult:
    version = lake.put_in_partition(contract, HOURLY_VALUES, file_name, data)

    return factory.for_contract(contract).inspect(lake.objects.open(version))


def inspect_object(
    contract: TableContract,
    file_name: str,
    data: bytes,
    decoder: FooterDecoder | None = None,
) -> InspectionResult:
    factory = InspectorFactory(PyArrowFooterDecoder() if decoder is None else decoder)

    return inspect_with(factory, Lake.create(), contract, file_name, data)


class TestInspectorFactoryForParquet:
    def test_given_a_parquet_contract_the_inspector_reads_the_footer_schema_and_row_count(
        self,
    ) -> None:
        data = parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]})

        result = inspect_object(parquet_contract(), "part-0.parquet", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))

    def test_given_a_parquet_contract_the_inspector_decodes_with_the_decoder_the_factory_was_built_with(
        self,
    ) -> None:
        footer = ParquetFooter(Schema((Column.of("sentinel", "string"),)), 42)
        data = parquet_bytes({"id": [1], "name": ["a"]})

        result = inspect_object(
            parquet_contract(), "part-0.parquet", data, FixedFooterDecoder(footer)
        )

        assert result == InspectionResult(footer.schema, RecordCount.exact(42))

    def test_given_a_parquet_contract_with_a_baseline_the_schema_still_comes_from_the_footer(
        self,
    ) -> None:
        contract = table_contract(
            file_format=ParquetFormat(), baseline=INVENTORY_SCHEMA
        )
        data = parquet_bytes({"id": [1], "name": ["a"], "quantity": [5]})

        result = inspect_object(contract, "part-0.parquet", data)

        assert result == InspectionResult(
            INVENTORY_WITH_BIGINT_QUANTITY, RecordCount.exact(1)
        )


class TestInspectorFactoryForCsv:
    def test_given_a_csv_contract_with_a_header_the_inspector_reads_the_baseline_columns_and_counts_data_rows_only(
        self,
    ) -> None:
        data = csv_bytes(INVENTORY_ROWS, header=INVENTORY_HEADER)

        result = inspect_object(csv_contract(CsvFormat()), "part-0.csv", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))

    def test_given_a_headerless_csv_contract_the_inspector_returns_the_baseline_and_counts_every_row(
        self,
    ) -> None:
        contract = csv_contract(CsvFormat(header_lines=0))

        result = inspect_object(contract, "part-0.csv", csv_bytes(INVENTORY_ROWS))

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))

    def test_given_a_pipe_delimited_quoted_csv_contract_the_inspector_honours_the_delimiter_and_quote_character(
        self,
    ) -> None:
        contract = csv_contract(CsvFormat(delimiter="|", quote_char='"'))
        data = csv_bytes(
            [["1", "a|b"], ["2", "c"]], header=INVENTORY_HEADER, delimiter="|"
        )

        result = inspect_object(contract, "part-0.csv", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(2))

    def test_given_a_gzip_csv_contract_the_inspector_counts_the_rows_of_the_decompressed_object(
        self,
    ) -> None:
        contract = csv_contract(CsvFormat(compression=Compression.GZIP))
        data = gzip.compress(csv_bytes(INVENTORY_ROWS, header=INVENTORY_HEADER))

        result = inspect_object(contract, "part-0.csv.gz", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))

    def test_given_an_object_within_the_default_limits_the_inspector_counts_it_exactly(
        self,
    ) -> None:
        data = csv_bytes(MANY_INVENTORY_ROWS, header=INVENTORY_HEADER)

        result = inspect_object(csv_contract(CsvFormat()), "part-0.csv", data)

        assert result.record_count == RecordCount.exact(100)

    def test_given_a_contract_with_small_inspection_limits_the_inspector_estimates_the_count_of_a_larger_object(
        self,
    ) -> None:
        contract = replace(csv_contract(CsvFormat()), inspection=SMALL_LIMITS)
        data = csv_bytes(MANY_INVENTORY_ROWS, header=INVENTORY_HEADER)

        result = inspect_object(contract, "part-0.csv", data)

        assert result.record_count.quality is RecordCountQuality.ESTIMATED
        assert result.schema == INVENTORY_SCHEMA


class TestInspectorFactoryForJsonLines:
    def test_given_a_json_lines_contract_the_inspector_infers_the_schema_and_counts_the_documents(
        self,
    ) -> None:
        data = json_lines_bytes([{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])

        result = inspect_object(json_contract(JsonFormat()), "part-0.json", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(2))

    def test_given_a_gzip_json_lines_contract_the_inspector_reads_the_decompressed_documents(
        self,
    ) -> None:
        contract = json_contract(JsonFormat(compression=Compression.GZIP))
        data = gzip.compress(
            json_lines_bytes([{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
        )

        result = inspect_object(contract, "part-0.json.gz", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(2))

    def test_given_a_json_lines_contract_with_a_baseline_the_schema_is_still_inferred_from_the_documents(
        self,
    ) -> None:
        contract = table_contract(
            "customers",
            file_format=JsonFormat(),
            baseline=Schema((Column.of("id", "bigint"),)),
        )
        data = json_lines_bytes([{"id": 1, "name": "a", "quantity": 5}])

        result = inspect_object(contract, "part-0.json", data)

        assert result == InspectionResult(
            INVENTORY_WITH_BIGINT_QUANTITY, RecordCount.exact(1)
        )

    def test_given_a_contract_with_small_inspection_limits_the_inspector_estimates_the_count_of_a_larger_object(
        self,
    ) -> None:
        contract = replace(json_contract(JsonFormat()), inspection=SMALL_LIMITS)
        data = json_lines_bytes(MANY_INVENTORY_DOCUMENTS)

        result = inspect_object(contract, "part-0.json", data)

        assert result.record_count.quality is RecordCountQuality.ESTIMATED
        assert result.schema == INVENTORY_SCHEMA

    def test_given_an_object_within_the_default_limits_the_inspector_counts_it_exactly(
        self,
    ) -> None:
        data = json_lines_bytes(MANY_INVENTORY_DOCUMENTS)

        result = inspect_object(json_contract(JsonFormat()), "part-0.json", data)

        assert result.record_count == RecordCount.exact(100)


class TestInspectorFactoryLimits:
    def test_given_a_parquet_contract_with_a_small_tail_limit_the_inspector_reads_only_that_many_bytes_first(
        self,
    ) -> None:
        contract = replace(parquet_contract(), inspection=MINIMUM_TAIL_LIMITS)
        lake = Lake.create()
        version = lake.put_in_partition(
            contract,
            HOURLY_VALUES,
            "part-0.parquet",
            parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]}),
        )
        source = RecordingSource(lake.objects.open(version))
        factory = InspectorFactory(PyArrowFooterDecoder())

        result = factory.for_contract(contract).inspect(source)

        assert source.read_lengths[0] == 8
        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))

    @pytest.mark.parametrize(
        ("contract", "data"),
        [
            pytest.param(
                csv_contract(CsvFormat()),
                csv_bytes(MANY_INVENTORY_ROWS, header=INVENTORY_HEADER),
                id="csv",
            ),
            pytest.param(
                json_contract(JsonFormat()),
                json_lines_bytes(MANY_INVENTORY_DOCUMENTS),
                id="json",
            ),
        ],
    )
    def test_given_a_text_head_limit_smaller_than_the_first_record_the_inspector_refuses_the_object(
        self, contract: TableContract, data: bytes
    ) -> None:
        limited = replace(contract, inspection=TINY_HEAD_LIMITS)

        with pytest.raises(InspectionError):
            inspect_object(limited, "part-0.dat", data)

    @pytest.mark.parametrize(("contract", "data"), GZIP_INVENTORY_CASES)
    def test_given_a_gzip_object_whose_decoded_text_fits_the_text_head_the_inspector_reports_an_exact_count_beyond_the_exact_count_limit(
        self, contract: TableContract, data: bytes
    ) -> None:
        limited = replace(contract, inspection=SMALL_DECOMPRESSED_LIMITS)

        result = inspect_object(limited, "part-0.dat.gz", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(100))

    @pytest.mark.parametrize(("contract", "data"), GZIP_INVENTORY_CASES)
    def test_given_a_gzip_object_whose_decoded_text_exceeds_the_text_head_the_inspector_reports_an_unknown_count(
        self, contract: TableContract, data: bytes
    ) -> None:
        limited = replace(contract, inspection=OVERFLOWING_HEAD_LIMITS)

        result = inspect_object(limited, "part-0.dat.gz", data)

        assert result == InspectionResult(INVENTORY_SCHEMA, RecordCount.unknown())


class TestInspectorFactoryReuse:
    def test_given_one_factory_it_builds_a_working_inspector_for_each_file_format(
        self,
    ) -> None:
        lake = Lake.create()
        factory = InspectorFactory(PyArrowFooterDecoder())

        results = [
            inspect_with(factory, lake, contract, file_name, data)
            for contract, file_name, data in [
                (
                    parquet_contract(),
                    "part-0.parquet",
                    parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]}),
                ),
                (
                    csv_contract(CsvFormat()),
                    "part-0.csv",
                    csv_bytes(INVENTORY_ROWS[:2], header=INVENTORY_HEADER),
                ),
                (
                    json_contract(JsonFormat()),
                    "part-0.json",
                    json_lines_bytes([{"id": 1, "name": "a"}]),
                ),
            ]
        ]

        assert results == [
            InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3)),
            InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(2)),
            InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(1)),
        ]

    def test_given_the_same_contract_twice_both_inspectors_give_the_same_result(
        self,
    ) -> None:
        lake = Lake.create()
        factory = InspectorFactory(PyArrowFooterDecoder())
        contract = csv_contract(CsvFormat())
        version = lake.put_in_partition(
            contract,
            HOURLY_VALUES,
            "part-0.csv",
            csv_bytes(INVENTORY_ROWS, header=INVENTORY_HEADER),
        )

        first = factory.for_contract(contract).inspect(lake.objects.open(version))
        second = factory.for_contract(contract).inspect(lake.objects.open(version))

        assert (
            first == second == InspectionResult(INVENTORY_SCHEMA, RecordCount.exact(3))
        )


class TestInspectorFactoryRefusals:
    def test_given_a_csv_contract_that_lost_its_baseline_the_factory_refuses_to_build_an_inspector(
        self,
    ) -> None:
        contract = csv_contract(CsvFormat())
        object.__setattr__(contract, "baseline", None)
        factory = InspectorFactory(PyArrowFooterDecoder())

        with pytest.raises(InspectorFactoryError):
            factory.for_contract(contract)
