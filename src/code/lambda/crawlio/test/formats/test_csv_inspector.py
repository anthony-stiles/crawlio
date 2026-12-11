import contextlib
import csv
import gzip
import io
import re
import tracemalloc
import zlib
from collections.abc import Callable

import pytest
from crawlio.adapters.memory.byte_source import InMemoryByteSource, RangeRead
from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import Compression, CsvFormat, InspectionLimits
from crawlio.domain.hive_types import HiveType, PrimitiveType
from crawlio.domain.identity import ETAG_GENERATION_PREFIX
from crawlio.domain.schema import Column, Schema
from crawlio.formats.csv import CsvInspector
from crawlio.formats.inspection import FileInspector, InspectionError, InspectionResult
from crawlio.ports.byte_source import ObjectGenerationChanged
from hypothesis import example, given, settings
from hypothesis import strategies as st

KEY = "lake/rates/part-0.csv"
ETAG = "etag-first"
REPLACEMENT_ETAG = "etag-second"
FIRST_GENERATION = f"{ETAG_GENERATION_PREFIX}{ETAG}"

HEADER = "comp_cd,rate\n"
ROW = "ABCD,12.50\n"
SHORT_HEADER = "id,rate\n"
SHORT_ROW = "AB,123456\n"
BYTE_ORDER_MARK = b"\xef\xbb\xbf"

CONTRACT = Schema((Column.of("comp_cd", "string"), Column.of("rate", "double")))
LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=200)

PLAIN = CsvFormat()
QUOTED = CsvFormat(quote_char='"')
HEADERLESS = CsvFormat(header_lines=0)
GZIPPED = CsvFormat(compression=Compression.GZIP)
HEADERLESS_GZIPPED = CsvFormat(header_lines=0, compression=Compression.GZIP)

SMALL_TEXT = (HEADER + ROW * 3).encode()
LARGE_TEXT = (SHORT_HEADER + SHORT_ROW * 1000).encode()
ZIP_BOMB_MEMORY_CEILING_BYTES = 4 * 1024 * 1024
GENEROUS_LIMITS = InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=4096)

GENERATED_FIELDS = st.text(alphabet=' ab,;|\t"\n\r', max_size=6)
GENERATED_RECORDS = st.lists(
    st.lists(GENERATED_FIELDS, min_size=1, max_size=3), max_size=8
)


def expected_schema(*columns: tuple[str, str]) -> Schema:
    return Schema(tuple(Column.of(name, type_text) for name, type_text in columns))


def source_of(data: bytes) -> InMemoryByteSource:
    return InMemoryByteSource(KEY, data, ETAG)


def inspector_for(
    file_format: CsvFormat = PLAIN,
    limits: InspectionLimits = LIMITS,
    columns: Schema = CONTRACT,
) -> CsvInspector:
    return CsvInspector(file_format=file_format, columns=columns, limits=limits)


def inspect_bytes(
    data: bytes,
    file_format: CsvFormat = PLAIN,
    limits: InspectionLimits = LIMITS,
) -> InspectionResult:
    return inspector_for(file_format, limits).inspect(source_of(data))


def count_of(
    data: bytes,
    file_format: CsvFormat = PLAIN,
    limits: InspectionLimits = LIMITS,
) -> RecordCount:
    return inspect_bytes(data, file_format, limits).record_count


def head_limits(text_head_bytes: int) -> InspectionLimits:
    return InspectionLimits(text_head_bytes=text_head_bytes, exact_count_max_bytes=200)


def compressed(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


def stored(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=0, mtime=0)


def with_invalid_deflate_block(gzip_data: bytes) -> bytes:
    return gzip_data[:10] + b"\x07" + gzip_data[11:]


def measure_peak_memory(
    action: Callable[[], InspectionResult],
) -> tuple[InspectionResult, int]:
    tracemalloc.start()
    try:
        result = action()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return result, peak


def written_csv(records: list[list[str]], delimiter: str) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=delimiter, quoting=csv.QUOTE_ALL)
    writer.writerows(records)

    return buffer.getvalue().encode()


def contract_type_at(position: int) -> HiveType:
    if position < len(CONTRACT.columns):
        return CONTRACT.columns[position].type

    return PrimitiveType("string")


class TestInspectorContract:
    def test_can_be_used_wherever_a_file_inspector_is_expected(self) -> None:
        inspector: FileInspector = inspector_for()

        result = inspector.inspect(source_of(SMALL_TEXT))

        assert result.record_count == RecordCount.exact(3)


class TestReadBudget:
    @pytest.mark.parametrize("file_format", [PLAIN, QUOTED, HEADERLESS, GZIPPED])
    def test_reads_nothing_from_an_empty_object(self, file_format: CsvFormat) -> None:
        source = source_of(b"")

        result = inspector_for(file_format).inspect(source)

        assert source.reads == ()
        assert result == InspectionResult.empty(RecordCount.exact(0))

    def test_reads_a_small_object_whole_in_one_read(self) -> None:
        source = source_of(SMALL_TEXT)

        result = inspector_for().inspect(source)

        assert source.reads == (RangeRead(0, len(SMALL_TEXT)),)
        assert result.record_count == RecordCount.exact(3)

    def test_reads_the_whole_object_at_exactly_the_exact_count_limit(self) -> None:
        source = source_of((HEADER + ROW * 17).encode())

        result = inspector_for().inspect(source)

        assert source.size == LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, 200),)
        assert result.record_count == RecordCount.exact(17)

    def test_reads_only_the_head_one_byte_over_the_exact_count_limit(self) -> None:
        source = source_of((HEADER + ROW * 17 + "X").encode())

        result = inspector_for().inspect(source)

        assert source.size == LIMITS.exact_count_max_bytes + 1
        assert source.reads == (RangeRead(0, 100),)
        assert source.bytes_read == 100
        assert result.record_count == RecordCount.estimated(17)

    def test_reads_only_the_head_of_a_very_large_object(self) -> None:
        source = source_of(LARGE_TEXT)

        inspector_for().inspect(source)

        assert source.size == 10008
        assert source.reads == (RangeRead(0, 100),)

    def test_reads_a_whole_object_that_is_larger_than_the_head_window(self) -> None:
        source = source_of((SHORT_HEADER + SHORT_ROW * 14).encode())

        result = inspector_for().inspect(source)

        assert source.size == 148
        assert source.reads == (RangeRead(0, 148),)
        assert result.record_count == RecordCount.exact(14)

    @pytest.mark.parametrize(
        ("last_row", "expected_size"), [(SHORT_ROW, 258), ("AB,123456", 257)]
    )
    def test_counts_exactly_when_the_head_covers_an_object_over_the_exact_limit(
        self, last_row: str, expected_size: int
    ) -> None:
        limits = InspectionLimits(text_head_bytes=300, exact_count_max_bytes=200)
        data = (SHORT_HEADER + SHORT_ROW * 24 + last_row).encode()
        source = source_of(data)

        result = inspector_for(limits=limits).inspect(source)

        assert source.size == expected_size
        assert source.reads == (RangeRead(0, expected_size),)
        assert result.record_count == RecordCount.exact(25)


class TestExactCounts:
    def test_counts_the_records_after_the_header(self) -> None:
        assert count_of(SMALL_TEXT) == RecordCount.exact(3)

    @pytest.mark.parametrize("text", [HEADER, HEADER.rstrip("\n")])
    def test_counts_zero_records_for_a_header_only_object(self, text: str) -> None:
        result = inspect_bytes(text.encode())

        assert result.record_count == RecordCount.exact(0)
        assert result.schema == expected_schema(
            ("comp_cd", "string"), ("rate", "double")
        )

    @pytest.mark.parametrize("last_line_break", ["", "\n"])
    def test_a_trailing_line_break_does_not_add_a_record(
        self, last_line_break: str
    ) -> None:
        data = (HEADER + ROW * 2 + "ABCD,12.50" + last_line_break).encode()

        assert count_of(data) == RecordCount.exact(3)

    def test_counts_a_blank_line_in_the_middle_as_a_record(self) -> None:
        data = (HEADER + "AB,1\n\nCD,2\n").encode()

        assert count_of(data) == RecordCount.exact(3)

    def test_counts_records_regardless_of_their_field_count(self) -> None:
        data = (HEADER + "AB\nAB,1,extra,more\n").encode()

        assert count_of(data) == RecordCount.exact(2)

    def test_counts_records_ended_by_carriage_return_and_line_feed(self) -> None:
        data = b"comp_cd,rate\r\nAB,1\r\nCD,2\r\n"

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.exact(2)
        assert result.schema.names == ("comp_cd", "rate")

    def test_counts_records_ended_by_a_bare_carriage_return(self) -> None:
        data = b"comp_cd,rate\rAB,1\rCD,2\r"

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.exact(2)
        assert result.schema.names == ("comp_cd", "rate")

    def test_counts_records_after_a_leading_byte_order_mark(self) -> None:
        data = BYTE_ORDER_MARK + SMALL_TEXT

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.exact(3)
        assert result.schema.names == ("comp_cd", "rate")

    def test_a_byte_order_mark_is_not_part_of_the_first_headerless_record(
        self,
    ) -> None:
        data = BYTE_ORDER_MARK + (ROW * 2).encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.record_count == RecordCount.exact(2)
        assert result.schema == CONTRACT


class TestQuoting:
    def test_counts_a_quoted_multiline_field_as_one_record(self) -> None:
        data = (HEADER + '"A,B","1\n2"\n"C",3\n').encode()

        assert count_of(data, QUOTED) == RecordCount.exact(2)

    def test_counts_every_physical_line_when_quoting_is_disabled(self) -> None:
        data = (HEADER + '"A,B","1\n2"\n"C",3\n').encode()

        assert count_of(data, PLAIN) == RecordCount.exact(3)

    def test_doubled_quote_characters_stay_inside_a_quoted_field(self) -> None:
        data = (HEADER + '"say ""hi""\nnow",1\n"AB",2\n').encode()

        assert count_of(data, QUOTED) == RecordCount.exact(2)

    def test_honours_a_custom_quote_character(self) -> None:
        data = (HEADER + "'A\nB',1\n" + '"x\ny",3\n').encode()

        result = count_of(data, CsvFormat(quote_char="'"))

        assert result == RecordCount.exact(3)

    def test_quoted_header_names_are_unquoted(self) -> None:
        data = ('"comp_cd","rate"\n' + ROW).encode()

        result = inspect_bytes(data, QUOTED)

        assert result.schema.names == ("comp_cd", "rate")

    def test_quote_characters_are_ordinary_text_when_quoting_is_disabled(
        self,
    ) -> None:
        data = ('"comp_cd","rate"\n' + ROW).encode()

        result = inspect_bytes(data, PLAIN)

        assert result.schema.names == ('"comp_cd"', '"rate"')


class TestDelimiters:
    @pytest.mark.parametrize("delimiter", ["\t", "|", ";"])
    def test_splits_the_header_and_counts_records_by_the_delimiter(
        self, delimiter: str
    ) -> None:
        header = delimiter.join(["comp_cd", "rate"])
        row = delimiter.join(["AB,CD", "1.5"])
        data = f"{header}\n{row}\n{row}\n".encode()

        result = inspect_bytes(data, CsvFormat(delimiter=delimiter))

        assert result.schema.names == ("comp_cd", "rate")
        assert result.record_count == RecordCount.exact(2)


class TestHeaderSchema:
    def test_takes_names_from_the_header_and_types_from_the_contract_by_position(
        self,
    ) -> None:
        data = ("company,price\n" + ROW).encode()

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("company", "string"), ("price", "double")
        )

    def test_extra_header_columns_beyond_the_contract_are_strings(self) -> None:
        data = (HEADER.rstrip("\n") + ",note,flag\n" + ROW).encode()

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("comp_cd", "string"),
            ("rate", "double"),
            ("note", "string"),
            ("flag", "string"),
        )

    def test_fewer_header_columns_than_the_contract_yield_only_those_columns(
        self,
    ) -> None:
        data = b"comp_cd\nAB\n"

        result = inspect_bytes(data)

        assert result.schema == expected_schema(("comp_cd", "string"))

    def test_blank_header_names_become_their_zero_based_position(self) -> None:
        data = b"comp_cd,  ,,tail\nAB,1,2,3\n"

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("comp_cd", "string"),
            ("col1", "double"),
            ("col2", "string"),
            ("tail", "string"),
        )

    def test_strips_whitespace_around_header_names(self) -> None:
        data = b"  comp_cd \t, rate  \nAB,1\n"

        result = inspect_bytes(data)

        assert result.schema.names == ("comp_cd", "rate")

    def test_lowercases_header_names(self) -> None:
        data = b"COMP_CD,Rate\nAB,1\n"

        result = inspect_bytes(data)

        assert result.schema == CONTRACT

    def test_reads_header_names_as_utf8(self) -> None:
        data = "Société,tarif\nAB,1\n".encode()

        result = inspect_bytes(data)

        assert result.schema.names == ("société", "tarif")

    @pytest.mark.parametrize(
        "header", ["rate,rate", "comp_cd,Rate,RATE", " rate,rate ", "rate, RATE"]
    )
    def test_rejects_duplicate_header_names_ignoring_case(self, header: str) -> None:
        data = f"{header}\nAB,1\n".encode()

        with pytest.raises(InspectionError, match="rate"):
            inspect_bytes(data)

    def test_rejects_a_header_longer_than_the_head_of_a_large_object(self) -> None:
        data = ("comp_cd," + "x" * 120 + "\n" + SHORT_ROW * 30).encode()

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data)

    def test_rejects_a_header_longer_than_the_head_of_a_whole_object(self) -> None:
        data = ("comp_cd," + "x" * 120 + "\n" + SHORT_ROW * 5).encode()

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data)

    def test_accepts_a_header_that_ends_exactly_at_the_head_boundary(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 30).encode()

        result = inspect_bytes(data, limits=head_limits(len(SHORT_HEADER)))

        assert result.schema.names == ("id", "rate")

    def test_reads_the_schema_from_the_head_of_a_whole_object_read(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 14).encode()

        result = inspect_bytes(data)

        assert result.schema.names == ("id", "rate")
        assert result.record_count == RecordCount.exact(14)

    @given(
        st.lists(
            st.text(alphabet=" abAB_", min_size=1, max_size=5),
            min_size=1,
            max_size=5,
            unique_by=lambda name: name.strip().lower(),
        )
    )
    def test_names_and_types_follow_the_header_positions(
        self, names: list[str]
    ) -> None:
        data = (",".join(names) + "\n" + ROW).encode()

        result = inspect_bytes(data)

        assert result.schema.columns == tuple(
            Column(name.strip().lower() or f"col{position}", contract_type_at(position))
            for position, name in enumerate(names)
        )


class TestHeaderlessFiles:
    def test_the_schema_is_the_contract_and_every_record_is_counted(self) -> None:
        data = (HEADER + ROW * 3).encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.schema == CONTRACT
        assert result.record_count == RecordCount.exact(4)

    def test_the_schema_ignores_the_shape_of_the_records(self) -> None:
        data = (ROW + "A,B,C,D\n").encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.schema == CONTRACT

    def test_estimates_from_the_complete_records_of_the_head(self) -> None:
        data = (SHORT_ROW * 1000).encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.record_count == RecordCount.estimated(1000)
        assert result.schema == CONTRACT

    def test_the_count_is_unknown_when_no_record_fits_the_head(self) -> None:
        data = ("Z" * 150 + ",1\n" + SHORT_ROW * 10).encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.record_count == RecordCount.unknown()
        assert result.schema == CONTRACT


class TestEstimatedCounts:
    @pytest.mark.parametrize(
        ("unfinished_row", "expected_count"),
        [("", 1000), ("AB", 1000), ("AB,1234", 1001)],
    )
    def test_extrapolates_the_complete_head_records_over_the_data_bytes(
        self, unfinished_row: str, expected_count: int
    ) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 1000 + unfinished_row).encode()

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.estimated(expected_count)
        assert result.schema == expected_schema(("id", "string"), ("rate", "double"))

    @pytest.mark.parametrize(
        ("text_head_bytes", "expected_count"), [(18, 36), (19, 46), (20, 46)]
    )
    def test_ignores_the_bytes_after_the_last_complete_record(
        self, text_head_bytes: int, expected_count: int
    ) -> None:
        data = (SHORT_HEADER + "AAAA,1\n" + "B,2\n" + "C,3\n" * 60).encode()

        count = count_of(data, limits=head_limits(text_head_bytes))

        assert count == RecordCount.estimated(expected_count)

    @pytest.mark.parametrize(
        ("text_head_bytes", "expected_count"),
        [(22, 48), (25, 48), (27, 48), (30, 48), (31, 41)],
    )
    def test_does_not_count_a_record_cut_inside_a_quoted_multiline_field(
        self, text_head_bytes: int, expected_count: int
    ) -> None:
        data = (SHORT_HEADER + "AB,1\n" + '"C\nD",2\n' + '"EF\nGH",3\n' * 30).encode()

        count = count_of(data, QUOTED, head_limits(text_head_bytes))

        assert count == RecordCount.estimated(expected_count)

    def test_measures_records_in_bytes_rather_than_characters(self) -> None:
        data = (SHORT_HEADER + "é,1234567\n" * 600).encode()

        count = count_of(data)

        assert count == RecordCount.estimated(600)

    def test_measures_a_multibyte_header_in_bytes(self) -> None:
        data = ("éé,rate\n" + "A,1\n" * 500 + "A").encode()

        count = count_of(data)

        assert count == RecordCount.estimated(500)

    def test_counts_both_bytes_of_a_carriage_return_and_line_feed(self) -> None:
        data = ("id,rate\r\n" + "AB,123\r\n" * 500).encode()

        count = count_of(data)

        assert count == RecordCount.estimated(500)

    def test_ignores_a_multibyte_character_cut_by_the_end_of_the_head(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 9 + "Xé,12345\n" + SHORT_ROW * 30).encode()

        result = inspect_bytes(data)

        assert data[99] == 0xC3
        assert result.record_count == RecordCount.estimated(40)

    @pytest.mark.parametrize("has_header", [True, False])
    @given(
        row_count=st.integers(min_value=41, max_value=400),
        row_width=st.integers(min_value=5, max_value=12),
    )
    def test_uniform_rows_are_estimated_exactly(
        self, has_header: bool, row_count: int, row_width: int
    ) -> None:
        row = "AB," + "1" * (row_width - 4) + "\n"
        header = SHORT_HEADER if has_header else ""
        file_format = CsvFormat(header_lines=1 if has_header else 0)
        data = (header + row * row_count).encode()

        count = count_of(data, file_format)

        assert count == RecordCount.estimated(row_count)


class TestUnknownCounts:
    def test_is_unknown_when_no_data_record_fits_the_head(self) -> None:
        data = (SHORT_HEADER + ("Z" * 150 + ",1\n") * 2).encode()

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.unknown()
        assert result.schema == expected_schema(("id", "string"), ("rate", "double"))

    def test_is_unknown_when_the_head_holds_only_the_header(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 30).encode()

        result = inspect_bytes(data, limits=head_limits(len(SHORT_HEADER)))

        assert result.record_count == RecordCount.unknown()
        assert result.schema.names == ("id", "rate")

    def test_is_unknown_when_a_quoted_field_spans_the_whole_head(self) -> None:
        data = (SHORT_HEADER + '"' + "line\n" * 40 + '",1\n' + SHORT_ROW * 5).encode()

        result = inspect_bytes(data, QUOTED)

        assert result.record_count == RecordCount.unknown()


class TestTextDecoding:
    def test_rejects_invalid_utf8_in_a_record(self) -> None:
        data = HEADER.encode() + b"AB,\xff\n"

        with pytest.raises(InspectionError):
            inspect_bytes(data)

    def test_rejects_invalid_utf8_in_the_header(self) -> None:
        data = b"comp\xff_cd,rate\n" + ROW.encode()

        with pytest.raises(InspectionError):
            inspect_bytes(data)

    def test_rejects_invalid_utf8_beyond_the_head_of_a_whole_object_read(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 14).encode()[:-2] + b"\xff\n"

        with pytest.raises(InspectionError):
            inspect_bytes(data)

    def test_accepts_non_ascii_records(self) -> None:
        data = (HEADER + "Société,12.50\n" * 2).encode()

        assert count_of(data) == RecordCount.exact(2)


class TestGzipInspection:
    def test_counts_a_small_object_exactly(self) -> None:
        data = compressed(SMALL_TEXT)
        source = source_of(data)

        result = inspector_for(GZIPPED).inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)
        assert result.record_count == RecordCount.exact(3)
        assert result.schema == CONTRACT

    def test_counts_records_exactly_up_to_the_exact_limit_of_decompressed_bytes(
        self,
    ) -> None:
        text = (HEADER + ROW * 17).encode()

        result = inspect_bytes(compressed(text), GZIPPED)

        assert len(text) == LIMITS.exact_count_max_bytes
        assert result.record_count == RecordCount.exact(17)

    def test_counts_unknown_one_decompressed_byte_over_the_exact_limit(self) -> None:
        text = (HEADER + ROW * 17 + "X").encode()
        source = source_of(compressed(text))

        result = inspector_for(GZIPPED).inspect(source)

        assert len(text) == LIMITS.exact_count_max_bytes + 1
        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.unknown()

    def test_a_large_decompressed_stream_is_unknown_with_the_schema_from_the_header(
        self,
    ) -> None:
        text = ("company,price\n" + ROW * 100).encode()
        source = source_of(compressed(text))

        result = inspector_for(GZIPPED).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema == expected_schema(
            ("company", "string"), ("price", "double")
        )

    def test_reads_only_the_head_of_a_compressed_object_over_the_exact_limit(
        self,
    ) -> None:
        source = source_of(stored((HEADER + ROW * 20).encode()))

        result = inspector_for(GZIPPED).inspect(source)

        assert source.size == 256
        assert source.reads == (RangeRead(0, 100),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema == CONTRACT

    def test_is_unknown_when_the_head_ends_at_a_gzip_member_boundary(self) -> None:
        first_member = stored((HEADER + ROW * 5 + "AB,12.50\n").encode())
        second_member = stored((ROW * 10).encode())
        source = source_of(first_member + second_member)

        result = inspector_for(GZIPPED).inspect(source)

        assert len(first_member) == LIMITS.text_head_bytes
        assert source.reads == (RangeRead(0, 100),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema == CONTRACT

    @pytest.mark.parametrize(
        ("row_count", "expected_count"),
        [(18, RecordCount.exact(18)), (21, RecordCount.exact(21))],
    )
    def test_reads_a_whole_compressed_object_covered_by_the_head_over_the_exact_limit(
        self, row_count: int, expected_count: RecordCount
    ) -> None:
        limits = InspectionLimits(text_head_bytes=300, exact_count_max_bytes=200)
        source = source_of(stored((SHORT_HEADER + SHORT_ROW * row_count).encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert source.size > limits.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == expected_count

    @pytest.mark.parametrize(
        ("members", "expected_count"),
        [
            ((HEADER + ROW * 2, ROW * 3), 5),
            ((HEADER + "ABCD,12", ".50\n" + ROW), 2),
        ],
    )
    def test_counts_records_across_gzip_members(
        self, members: tuple[str, str], expected_count: int
    ) -> None:
        data = b"".join(compressed(member.encode()) for member in members)

        result = inspect_bytes(data, GZIPPED)

        assert result.record_count == RecordCount.exact(expected_count)
        assert result.schema == CONTRACT

    def test_drops_a_leading_byte_order_mark_after_decompression(self) -> None:
        data = compressed(BYTE_ORDER_MARK + SMALL_TEXT)

        result = inspect_bytes(data, GZIPPED)

        assert result.schema.names == ("comp_cd", "rate")
        assert result.record_count == RecordCount.exact(3)

    def test_counts_every_record_of_a_headerless_object(self) -> None:
        data = compressed((ROW * 3).encode())

        result = inspect_bytes(data, HEADERLESS_GZIPPED)

        assert result.record_count == RecordCount.exact(3)
        assert result.schema == CONTRACT

    @pytest.mark.parametrize(
        "data",
        [
            SMALL_TEXT,
            b"\x1f\x8bthis is not a deflate stream at all",
            with_invalid_deflate_block(stored(SMALL_TEXT)),
            with_invalid_deflate_block(stored((HEADER + ROW * 20).encode())),
        ],
        ids=["plain-text", "bad-gzip-header", "bad-block-small", "bad-block-head"],
    )
    def test_rejects_data_that_is_not_a_valid_gzip_stream(self, data: bytes) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)

    def test_rejects_invalid_utf8_after_decompression(self) -> None:
        data = compressed(HEADER.encode() + b"AB,\xff\n")

        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)

    @given(GENERATED_RECORDS)
    def test_counts_generated_records_inside_gzip_exactly(
        self, records: list[list[str]]
    ) -> None:
        data = compressed(HEADER.encode() + written_csv(records, ","))
        file_format = CsvFormat(quote_char='"', compression=Compression.GZIP)

        count = count_of(data, file_format, GENEROUS_LIMITS)

        assert count == RecordCount.exact(len(records))


class TestZipBombGuard:
    def test_inspects_a_highly_compressible_stream_without_materializing_it(
        self,
    ) -> None:
        stream = SHORT_HEADER.encode() + SHORT_ROW.encode() * 3_000_000
        source = source_of(gzip.compress(stream, mtime=0))
        limits = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=200_000)
        inspector = inspector_for(GZIPPED, limits)

        result, peak_memory = measure_peak_memory(lambda: inspector.inspect(source))

        assert len(stream) > 100 * limits.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema.names == ("id", "rate")
        assert peak_memory < ZIP_BOMB_MEMORY_CEILING_BYTES


class TestChangedObject:
    @pytest.mark.parametrize(
        ("data", "file_format"),
        [
            (SMALL_TEXT, PLAIN),
            (LARGE_TEXT, PLAIN),
            (compressed(SMALL_TEXT), GZIPPED),
            (stored((HEADER + ROW * 20).encode()), GZIPPED),
        ],
        ids=["small", "large", "small-gzip", "large-gzip"],
    )
    def test_propagates_a_changed_object_generation_unchanged(
        self, data: bytes, file_format: CsvFormat
    ) -> None:
        source = source_of(data)
        source.overwrite(data, REPLACEMENT_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            inspector_for(file_format).inspect(source)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == FIRST_GENERATION


class TestGeneratedRecords:
    @given(
        records=GENERATED_RECORDS,
        delimiter=st.sampled_from([",", ";", "|", "\t"]),
    )
    def test_counts_quoted_records_exactly_whatever_they_contain(
        self, records: list[list[str]], delimiter: str
    ) -> None:
        header = delimiter.join(["comp_cd", "rate"]) + "\n"
        data = header.encode() + written_csv(records, delimiter)
        source = source_of(data)
        file_format = CsvFormat(delimiter=delimiter, quote_char='"')

        result = inspector_for(file_format, GENEROUS_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)
        assert result.record_count == RecordCount.exact(len(records))
        assert result.schema == CONTRACT


CSV_FIELD_SIZE_LIMIT = 131_072
OVERSIZE_FIELD = "x" * (CSV_FIELD_SIZE_LIMIT + 1)
WIDE_LIMITS = InspectionLimits(
    text_head_bytes=2 * len(OVERSIZE_FIELD),
    exact_count_max_bytes=2 * len(OVERSIZE_FIELD),
)
WIDE_HEAD_LIMITS = InspectionLimits(
    text_head_bytes=len(OVERSIZE_FIELD) + 20, exact_count_max_bytes=1000
)
OVERSIZE_FIELD_CASES = [
    pytest.param(
        (HEADER + f"AB,{OVERSIZE_FIELD}\n").encode(),
        PLAIN,
        WIDE_LIMITS,
        "line 2",
        id="record",
    ),
    pytest.param(
        f"{OVERSIZE_FIELD},rate\nAB,1\n".encode(),
        PLAIN,
        WIDE_LIMITS,
        "line 1",
        id="header",
    ),
    pytest.param(
        (HEADER + f'"{OVERSIZE_FIELD}",1\n').encode(),
        QUOTED,
        WIDE_LIMITS,
        "line 2",
        id="quoted-record",
    ),
    pytest.param(
        compressed((HEADER + f"AB,{OVERSIZE_FIELD}\n").encode()),
        GZIPPED,
        WIDE_LIMITS,
        "line 2",
        id="gzip-record",
    ),
    pytest.param(
        (HEADER + f"AB,{OVERSIZE_FIELD}\n" + ROW * 100).encode(),
        PLAIN,
        WIDE_HEAD_LIMITS,
        "line 2",
        id="head-read",
    ),
]
BLANK_HEADER_OBJECTS = [
    pytest.param(b"\nAAA,1.5\n", id="line-feed"),
    pytest.param(b"\r\nAAA,1.5\r\n", id="carriage-return-line-feed"),
    pytest.param(b"\rAAA,1.5\r", id="carriage-return"),
    pytest.param(b"\n", id="only-a-line-feed"),
    pytest.param(b"\r\n", id="only-a-carriage-return-line-feed"),
    pytest.param(BYTE_ORDER_MARK + b"\nAAA,1.5\n", id="byte-order-mark"),
]
LINE_ENDINGS = ["\n", "\r\n", "\r"]
ONE_BYTE_HEAD_LIMITS = InspectionLimits(text_head_bytes=1, exact_count_max_bytes=10)
SINGLE_BYTE_LIMITS = InspectionLimits(text_head_bytes=1, exact_count_max_bytes=1)
MANY_MEMBER_LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=20_000)

PROPERTY_FORMATS = [PLAIN, QUOTED, HEADERLESS, GZIPPED, HEADERLESS_GZIPPED]
PROPERTY_LIMITS = [
    LIMITS,
    head_limits(7),
    SINGLE_BYTE_LIMITS,
    InspectionLimits(text_head_bytes=300, exact_count_max_bytes=20),
    InspectionLimits(text_head_bytes=300, exact_count_max_bytes=1),
]
GENERATED_TEXT = st.text(alphabet=" ab1,;|\t\"'\n\r\x00é", max_size=200).map(str.encode)
GENERATED_OBJECTS = st.one_of(
    st.binary(max_size=200),
    GENERATED_TEXT,
    GENERATED_TEXT.map(compressed),
    st.tuples(
        st.sampled_from([b"\xef", b"\xef\xbb", BYTE_ORDER_MARK]), GENERATED_TEXT
    ).map(b"".join),
)


def expected_reads(
    data: bytes, file_format: CsvFormat, limits: InspectionLimits
) -> tuple[RangeRead, ...]:
    if not data:
        return ()
    if len(data) <= limits.exact_count_max_bytes:
        return (RangeRead(0, len(data)),)

    first_read = RangeRead(0, min(len(data), limits.text_head_bytes))
    first_bytes = data[: first_read.length]
    starts_with_mark = BYTE_ORDER_MARK.startswith(
        first_bytes
    ) or first_bytes.startswith(BYTE_ORDER_MARK)
    if (
        file_format.compression is Compression.GZIP
        or not starts_with_mark
        or first_read.length == len(data)
    ):
        return (first_read,)

    return (
        first_read,
        RangeRead(
            first_read.length,
            min(len(BYTE_ORDER_MARK), len(data) - first_read.length),
        ),
    )


class TestBlankHeaderRecord:
    @pytest.mark.parametrize("data", BLANK_HEADER_OBJECTS)
    def test_rejects_a_blank_header_record(self, data: bytes) -> None:
        with pytest.raises(InspectionError, match="header"):
            inspect_bytes(data)

    def test_rejects_a_blank_header_record_in_the_head_of_a_large_object(self) -> None:
        data = b"\n" + (SHORT_ROW * 30).encode()

        with pytest.raises(InspectionError, match="header"):
            inspect_bytes(data)

    def test_rejects_a_blank_header_record_inside_gzip(self) -> None:
        data = compressed(b"\n" + (ROW * 3).encode())

        with pytest.raises(InspectionError, match="header"):
            inspect_bytes(data, GZIPPED)

    def test_a_blank_first_line_is_an_ordinary_record_without_a_header(self) -> None:
        data = b"\n" + ROW.encode()

        result = inspect_bytes(data, HEADERLESS)

        assert result.record_count == RecordCount.exact(2)
        assert result.schema == CONTRACT

    @pytest.mark.parametrize("delimiter", [",", ";", "|", "\t"])
    def test_a_header_of_only_delimiters_names_every_column_by_position(
        self, delimiter: str
    ) -> None:
        data = f"{delimiter * 2}\nAAA{delimiter}1{delimiter}2\n".encode()

        result = inspect_bytes(data, CsvFormat(delimiter=delimiter))

        assert result.schema == expected_schema(
            ("col0", "string"), ("col1", "double"), ("col2", "string")
        )
        assert result.record_count == RecordCount.exact(1)


class TestLineTerminators:
    def test_counts_records_ended_by_mixed_line_endings(self) -> None:
        data = b"comp_cd,rate\nAB,1\r\nCD,2\rEF,3\n"

        assert count_of(data) == RecordCount.exact(3)

    @pytest.mark.parametrize("line_ending", LINE_ENDINGS)
    def test_counts_zero_records_for_a_header_only_object(
        self, line_ending: str
    ) -> None:
        data = f"comp_cd,rate{line_ending}".encode()

        result = inspect_bytes(data)

        assert result.record_count == RecordCount.exact(0)
        assert result.schema.names == ("comp_cd", "rate")

    @pytest.mark.parametrize("line_ending", LINE_ENDINGS)
    def test_counts_a_quoted_field_holding_a_line_break_as_one_record(
        self, line_ending: str
    ) -> None:
        rows = ["comp_cd,rate", '"A,B","1\r\n2"', '"C",3', ""]
        data = line_ending.join(rows).encode()

        assert count_of(data, QUOTED) == RecordCount.exact(2)

    @pytest.mark.parametrize("line_ending", LINE_ENDINGS)
    def test_counts_a_blank_line_at_the_end_of_the_object_as_a_record(
        self, line_ending: str
    ) -> None:
        data = line_ending.join(["comp_cd,rate", "ABCD,12.50", "", ""]).encode()

        assert count_of(data) == RecordCount.exact(2)

    @given(
        line_ending=st.sampled_from(LINE_ENDINGS),
        row_count=st.integers(min_value=30, max_value=80),
        text_head_bytes=st.integers(min_value=17, max_value=120),
    )
    @example(line_ending="\r\n", row_count=30, text_head_bytes=96)
    def test_uniform_rows_are_estimated_exactly_wherever_the_head_is_cut(
        self, line_ending: str, row_count: int, text_head_bytes: int
    ) -> None:
        header = "id,rate" + line_ending
        row = "AB,123" + line_ending
        data = (header + row * row_count).encode()

        count = count_of(data, limits=head_limits(text_head_bytes))

        assert count == RecordCount.estimated(row_count)


class TestByteOrderMarkEstimates:
    @pytest.mark.parametrize("has_header", [True, False])
    def test_the_byte_order_mark_is_not_part_of_the_extrapolated_bytes(
        self, has_header: bool
    ) -> None:
        header = SHORT_HEADER if has_header else ""
        file_format = CsvFormat(header_lines=1 if has_header else 0)
        data = BYTE_ORDER_MARK + (header + "A,1\n" * 1000).encode()

        count = count_of(data, file_format)

        assert count == RecordCount.estimated(1000)


class TestHeaderNamesInDepth:
    def test_keeps_a_quoted_delimiter_inside_a_header_name(self) -> None:
        data = ('"comp, cd",rate\n' + ROW).encode()

        result = inspect_bytes(data, QUOTED)

        assert result.schema == expected_schema(
            ("comp, cd", "string"), ("rate", "double")
        )

    def test_keeps_a_quoted_line_break_inside_a_header_name(self) -> None:
        data = ('"comp\ncd",rate\n' + ROW).encode()

        result = inspect_bytes(data, QUOTED)

        assert result.schema.names == ("comp\ncd", "rate")
        assert result.record_count == RecordCount.exact(1)

    def test_a_multiline_header_counts_every_one_of_its_bytes_in_estimates(
        self,
    ) -> None:
        data = ('"comp\ncd",rate\n' + SHORT_ROW * 1000).encode()

        count = count_of(data, QUOTED)

        assert count == RecordCount.estimated(1000)

    def test_rejects_a_header_cut_inside_a_quoted_multiline_name(self) -> None:
        data = ('"comp\ncd",rate\n' + SHORT_ROW * 30).encode()

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, QUOTED, head_limits(10))

    def test_accepts_a_quoted_multiline_header_ending_at_the_head_boundary(
        self,
    ) -> None:
        header = '"comp\ncd",rate\n'
        data = (header + SHORT_ROW * 30).encode()

        result = inspect_bytes(data, QUOTED, head_limits(len(header)))

        assert result.schema.names == ("comp\ncd", "rate")
        assert result.record_count == RecordCount.unknown()

    def test_reads_header_names_quoted_with_a_custom_quote_character(self) -> None:
        data = ("'comp, cd',rate\n" + ROW).encode()

        result = inspect_bytes(data, CsvFormat(quote_char="'"))

        assert result.schema.names == ("comp, cd", "rate")

    def test_keeps_inner_spaces_and_lowercases_header_names(self) -> None:
        data = b"  Comp CD , Unit  Rate\nAB,1\n"

        result = inspect_bytes(data)

        assert result.schema.names == ("comp cd", "unit  rate")

    def test_takes_types_from_the_contract_position_rather_than_the_name(self) -> None:
        data = b"rate,comp_cd\nAB,1\n"

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("rate", "string"), ("comp_cd", "double")
        )

    def test_every_header_column_is_a_string_when_the_contract_has_no_columns(
        self,
    ) -> None:
        inspector = inspector_for(columns=Schema(()))

        result = inspector.inspect(source_of(SMALL_TEXT))

        assert result.schema == expected_schema(
            ("comp_cd", "string"), ("rate", "string")
        )

    @pytest.mark.parametrize(
        ("header", "duplicate"), [(",col0", "col0"), ("col1,", "col1")]
    )
    def test_rejects_a_blank_name_that_collides_with_a_positional_name(
        self, header: str, duplicate: str
    ) -> None:
        data = f"{header}\nAB,1\n".encode()

        with pytest.raises(InspectionError, match=duplicate):
            inspect_bytes(data)


class TestOversizeFields:
    @pytest.mark.parametrize(
        ("data", "file_format", "limits", "line_label"), OVERSIZE_FIELD_CASES
    )
    def test_rejects_a_field_longer_than_the_csv_field_size_limit(
        self,
        data: bytes,
        file_format: CsvFormat,
        limits: InspectionLimits,
        line_label: str,
    ) -> None:
        with pytest.raises(
            InspectionError, match=rf"{line_label}.*field.*{CSV_FIELD_SIZE_LIMIT}"
        ):
            inspector_for(file_format, limits).inspect(source_of(data))


class TestTinyHeads:
    def test_rejects_a_header_when_the_head_is_one_byte(self) -> None:
        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(SMALL_TEXT, limits=ONE_BYTE_HEAD_LIMITS)

    def test_the_count_is_unknown_for_a_headerless_object_and_a_one_byte_head(
        self,
    ) -> None:
        source = source_of(SMALL_TEXT)

        result = inspector_for(HEADERLESS, ONE_BYTE_HEAD_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, 1),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema == CONTRACT

    def test_a_one_byte_object_is_a_complete_header(self) -> None:
        result = inspector_for(limits=SINGLE_BYTE_LIMITS).inspect(source_of(b"A"))

        assert result.schema == expected_schema(("a", "string"))
        assert result.record_count == RecordCount.exact(0)

    def test_a_one_byte_object_is_a_complete_headerless_record(self) -> None:
        inspector = inspector_for(HEADERLESS, SINGLE_BYTE_LIMITS)

        result = inspector.inspect(source_of(b"A"))

        assert result.schema == CONTRACT
        assert result.record_count == RecordCount.exact(1)

    def test_rejects_a_header_cut_by_a_one_byte_head_of_a_two_byte_object(
        self,
    ) -> None:
        inspector = inspector_for(limits=SINGLE_BYTE_LIMITS)

        with pytest.raises(InspectionError, match="text head bytes"):
            inspector.inspect(source_of(b"AB"))


class TestHeadTextDecoding:
    def test_rejects_invalid_utf8_in_the_header_of_a_head_read(self) -> None:
        data = b"comp\xff_cd,rate\n" + (SHORT_ROW * 30).encode()
        source = source_of(data)

        with pytest.raises(InspectionError):
            inspector_for().inspect(source)

        assert source.reads == (RangeRead(0, 100),)

    def test_rejects_invalid_utf8_in_a_complete_record_of_the_head(self) -> None:
        data = (SHORT_HEADER + SHORT_ROW * 3).encode() + b"A\xff,123456\n"
        source = source_of(data + (SHORT_ROW * 30).encode())

        with pytest.raises(InspectionError):
            inspector_for().inspect(source)

        assert source.reads == (RangeRead(0, 100),)


class TestGzipEdgeCases:
    @pytest.mark.parametrize("file_format", [GZIPPED, HEADERLESS_GZIPPED])
    @pytest.mark.parametrize("member_count", [1, 3])
    def test_content_that_decompresses_to_nothing_is_an_empty_object(
        self, file_format: CsvFormat, member_count: int
    ) -> None:
        source = source_of(compressed(b"") * member_count)

        result = inspector_for(file_format).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult.empty(RecordCount.exact(0))

    @pytest.mark.parametrize(
        "members",
        [
            (SMALL_TEXT, b""),
            (b"", SMALL_TEXT),
            (b"", SMALL_TEXT, b"", b""),
        ],
        ids=["trailing-empty", "leading-empty", "interleaved-empty"],
    )
    def test_ignores_empty_members_around_the_content(
        self, members: tuple[bytes, ...]
    ) -> None:
        data = b"".join(compressed(member) for member in members)

        result = inspect_bytes(data, GZIPPED)

        assert result.record_count == RecordCount.exact(3)
        assert result.schema.names == ("comp_cd", "rate")

    def test_counts_zero_records_for_a_header_only_object(self) -> None:
        result = inspect_bytes(compressed(HEADER.encode()), GZIPPED)

        assert result.record_count == RecordCount.exact(0)
        assert result.schema.names == ("comp_cd", "rate")

    @pytest.mark.parametrize("kept_bytes", [10, 15, -8, -1])
    def test_rejects_a_truncated_object_that_is_read_whole(
        self, kept_bytes: int
    ) -> None:
        data = compressed(SMALL_TEXT)[:kept_bytes]

        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)

    def test_rejects_trailing_garbage_after_a_complete_member(self) -> None:
        data = compressed(SMALL_TEXT) + b"not gzip"

        with pytest.raises(InspectionError):
            inspect_bytes(data, GZIPPED)

    def test_rejects_plain_text_in_a_large_object_declared_gzip(self) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(LARGE_TEXT, GZIPPED)

    @pytest.mark.parametrize("file_format", [PLAIN, HEADERLESS])
    def test_rejects_gzip_bytes_declared_uncompressed(
        self, file_format: CsvFormat
    ) -> None:
        with pytest.raises(InspectionError):
            inspect_bytes(compressed(SMALL_TEXT), file_format)

    @pytest.mark.parametrize("text_head_bytes", [1, 5])
    def test_rejects_a_header_when_the_head_is_too_small_to_inflate_anything(
        self, text_head_bytes: int
    ) -> None:
        data = stored((HEADER + ROW * 20).encode())

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, GZIPPED, head_limits(text_head_bytes))

    @pytest.mark.parametrize("text_head_bytes", [1, 5])
    def test_the_count_is_unknown_when_the_head_is_too_small_to_inflate_anything(
        self, text_head_bytes: int
    ) -> None:
        source = source_of(stored((HEADER + ROW * 20).encode()))

        result = inspector_for(
            HEADERLESS_GZIPPED, head_limits(text_head_bytes)
        ).inspect(source)

        assert source.reads == (RangeRead(0, text_head_bytes),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema == CONTRACT

    def test_rejects_a_header_longer_than_the_head(self) -> None:
        text = "comp_cd," + "x" * 120 + "\n" + SHORT_ROW * 5
        data = compressed(text.encode())

        with pytest.raises(InspectionError, match="text head bytes"):
            inspect_bytes(data, GZIPPED)

    def test_reads_the_header_after_a_byte_order_mark_from_the_head_of_a_large_object(
        self,
    ) -> None:
        source = source_of(stored(BYTE_ORDER_MARK + (HEADER + ROW * 20).encode()))

        result = inspector_for(GZIPPED).inspect(source)

        assert source.size > LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, 100),)
        assert result.schema.names == ("comp_cd", "rate")
        assert result.record_count == RecordCount.unknown()

    def test_is_unknown_when_many_small_members_together_exceed_the_exact_limit(
        self,
    ) -> None:
        member = compressed(SHORT_ROW.encode() * 100)
        data = compressed(SHORT_HEADER.encode()) + member * 300
        source = source_of(data)

        result = inspector_for(GZIPPED, MANY_MEMBER_LIMITS).inspect(source)

        assert source.size <= MANY_MEMBER_LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.unknown()
        assert result.schema.names == ("id", "rate")


class TestQuoteCharacters:
    @given(
        records=GENERATED_RECORDS,
        delimiter=st.sampled_from([",", ";", "|", "\t"]),
    )
    def test_counts_single_quoted_records_exactly_whatever_they_contain(
        self, records: list[list[str]], delimiter: str
    ) -> None:
        header = delimiter.join(["comp_cd", "rate"]) + "\n"
        buffer = io.StringIO(newline="")
        csv.writer(
            buffer, delimiter=delimiter, quotechar="'", quoting=csv.QUOTE_ALL
        ).writerows(records)
        data = header.encode() + buffer.getvalue().encode()
        file_format = CsvFormat(delimiter=delimiter, quote_char="'")

        result = inspector_for(file_format, GENEROUS_LIMITS).inspect(source_of(data))

        assert result.record_count == RecordCount.exact(len(records))
        assert result.schema == CONTRACT


class TestInspectorReuse:
    def test_inspects_independent_objects_in_sequence(self) -> None:
        inspector = inspector_for()

        first = inspector.inspect(source_of(SMALL_TEXT))
        second = inspector.inspect(source_of(b""))
        third = inspector.inspect(source_of(b"id,rate\nAB,1\n"))

        assert first.record_count == RecordCount.exact(3)
        assert second.record_count == RecordCount.exact(0)
        assert third.schema.names == ("id", "rate")
        assert third.record_count == RecordCount.exact(1)

    def test_inspects_again_after_rejecting_an_object(self) -> None:
        inspector = inspector_for()
        with pytest.raises(InspectionError):
            inspector.inspect(source_of(b"rate,rate\nAB,1\n"))

        result = inspector.inspect(source_of(SMALL_TEXT))

        assert result.record_count == RecordCount.exact(3)


class TestArbitraryObjects:
    @given(
        data=GENERATED_OBJECTS,
        file_format=st.sampled_from(PROPERTY_FORMATS),
        limits=st.sampled_from(PROPERTY_LIMITS),
    )
    def test_reads_once_and_only_ever_fails_with_an_inspection_error(
        self, data: bytes, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        source = source_of(data)

        with contextlib.suppress(InspectionError):
            inspector_for(file_format, limits).inspect(source)

        assert source.reads == expected_reads(data, file_format, limits)


MINIMAL_BUDGET_HEAD_BYTES = 100
MINIMAL_BUDGET = InspectionLimits(
    text_head_bytes=MINIMAL_BUDGET_HEAD_BYTES, exact_count_max_bytes=1
)


class TestMinimalExactCountBudget:
    @pytest.mark.parametrize(
        "file_format", [PLAIN, QUOTED, HEADERLESS, GZIPPED, HEADERLESS_GZIPPED]
    )
    def test_counts_an_empty_object_exactly_without_reading_it(
        self, file_format: CsvFormat
    ) -> None:
        source = source_of(b"")

        result = inspector_for(file_format, MINIMAL_BUDGET).inspect(source)

        assert source.reads == ()
        assert result == InspectionResult.empty(RecordCount.exact(0))

    def test_estimates_the_count_of_a_large_object_from_the_head(self) -> None:
        source = source_of(LARGE_TEXT)

        result = inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(
            expected_schema(("id", "string"), ("rate", "double")),
            RecordCount.estimated(1000),
        )

    def test_estimates_the_count_of_a_large_headerless_object_from_the_head(
        self,
    ) -> None:
        source = source_of((SHORT_ROW * 1000).encode())

        result = inspector_for(HEADERLESS, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(CONTRACT, RecordCount.estimated(1000))

    def test_the_count_is_unknown_when_the_head_holds_no_data_record(self) -> None:
        data = (SHORT_HEADER + ("Z" * 150 + ",1\n") * 2).encode()
        source = source_of(data)

        result = inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(
            expected_schema(("id", "string"), ("rate", "double")),
            RecordCount.unknown(),
        )

    def test_the_count_is_unknown_when_the_head_holds_no_headerless_record(
        self,
    ) -> None:
        data = ("Z" * 150 + ",1\n" + SHORT_ROW * 10).encode()
        source = source_of(data)

        result = inspector_for(HEADERLESS, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(CONTRACT, RecordCount.unknown())

    def test_rejects_a_head_without_a_complete_header(self) -> None:
        data = ("Z" * 150 + ",rate\n" + SHORT_ROW * 10).encode()

        with pytest.raises(InspectionError, match="text head bytes"):
            inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source_of(data))

    def test_cannot_count_a_small_gzip_object_with_content(self) -> None:
        source = source_of(compressed(SMALL_TEXT))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            expected_schema(("comp_cd", "string"), ("rate", "double")),
            RecordCount.exact(3),
        )

    def test_reads_the_head_of_a_large_gzip_object_and_cannot_count_it(self) -> None:
        source = source_of(stored(LARGE_TEXT))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.size > MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(
            expected_schema(("id", "string"), ("rate", "double")),
            RecordCount.unknown(),
        )

    def test_reads_the_head_of_a_large_headerless_gzip_object_and_cannot_count_it(
        self,
    ) -> None:
        source = source_of(stored((SHORT_ROW * 1000).encode()))

        result = inspector_for(HEADERLESS_GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.size > MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, MINIMAL_BUDGET_HEAD_BYTES),)
        assert result == InspectionResult(CONTRACT, RecordCount.unknown())

    @pytest.mark.parametrize(
        ("content", "expected_count"),
        [
            pytest.param(b"a", RecordCount.exact(1), id="one-decompressed-byte"),
            pytest.param(b"a\n", RecordCount.exact(1), id="two-decompressed-bytes"),
        ],
    )
    def test_counts_a_headerless_gzip_object_exactly_only_up_to_one_decompressed_byte(
        self, content: bytes, expected_count: RecordCount
    ) -> None:
        source = source_of(compressed(content))

        result = inspector_for(HEADERLESS_GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, expected_count)


class TestMinimalExactCountBudgetWithinTheHead:
    @pytest.mark.parametrize(
        ("file_format", "data"),
        [
            pytest.param(
                PLAIN, SMALL_TEXT, id="13-byte-header-then-three-11-byte-rows"
            ),
            pytest.param(
                QUOTED, SMALL_TEXT, id="quoted-13-byte-header-then-three-11-byte-rows"
            ),
            pytest.param(
                HEADERLESS, (ROW * 3).encode(), id="three-11-byte-headerless-rows"
            ),
        ],
    )
    def test_counts_a_plain_object_covered_by_the_head_exactly(
        self, file_format: CsvFormat, data: bytes
    ) -> None:
        source = source_of(data)

        result = inspector_for(file_format, MINIMAL_BUDGET).inspect(source)

        assert source.size > MINIMAL_BUDGET.exact_count_max_bytes
        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(3))

    def test_counts_zero_records_exactly_for_a_plain_header_only_object(self) -> None:
        source = source_of(HEADER.encode())

        result = inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, len(HEADER)),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(0))

    def test_cannot_count_a_header_only_gzip_object(self) -> None:
        source = source_of(compressed(HEADER.encode()))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(0))


class TestGzipObjectsWithEmptyContent:
    @pytest.mark.parametrize("file_format", [GZIPPED, HEADERLESS_GZIPPED])
    @pytest.mark.parametrize("member_count", [1, 3])
    @pytest.mark.parametrize(
        "limits",
        [
            pytest.param(MINIMAL_BUDGET, id="minimal-budget"),
            pytest.param(InspectionLimits(), id="default-budget"),
        ],
    )
    def test_counts_zero_records_exactly_whatever_the_budget(
        self, file_format: CsvFormat, member_count: int, limits: InspectionLimits
    ) -> None:
        source = source_of(compressed(b"") * member_count)

        result = inspector_for(file_format, limits).inspect(source)

        assert 0 < source.size < limits.text_head_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult.empty(RecordCount.exact(0))


SMALL_BUDGET_LIMITS = [
    pytest.param(InspectionLimits(exact_count_max_bytes=1), id="default-head"),
    pytest.param(
        InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=1),
        id="4096-byte-head",
    ),
    pytest.param(
        InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=50),
        id="4096-byte-head-and-50-byte-budget",
    ),
]
WIDE_HEADER_NAMES = tuple(f"column_{number:02d}" for number in range(30))
WIDE_HEADER_TEXT = ",".join(WIDE_HEADER_NAMES) + "\n" + ROW * 2


class TestGzipWindowBeyondTheExactBudget:
    @pytest.mark.parametrize("limits", SMALL_BUDGET_LIMITS)
    def test_infers_the_schema_from_the_decompressed_head_and_cannot_count(
        self, limits: InspectionLimits
    ) -> None:
        source = source_of(compressed((HEADER + ROW * 10).encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert source.size < limits.text_head_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(10))

    @pytest.mark.parametrize("limits", SMALL_BUDGET_LIMITS)
    def test_reads_a_header_longer_than_the_exact_budget_from_the_decompressed_head(
        self, limits: InspectionLimits
    ) -> None:
        source = source_of(compressed(WIDE_HEADER_TEXT.encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert len(WIDE_HEADER_TEXT) > limits.exact_count_max_bytes + 1
        assert source.reads == (RangeRead(0, source.size),)
        assert result.schema.names == WIDE_HEADER_NAMES
        assert result.record_count == RecordCount.exact(2)

    @pytest.mark.parametrize("limits", SMALL_BUDGET_LIMITS)
    def test_cannot_count_a_headerless_object_but_keeps_the_contract_schema(
        self, limits: InspectionLimits
    ) -> None:
        source = source_of(compressed((ROW * 10).encode()))

        result = inspector_for(HEADERLESS_GZIPPED, limits).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(10))

    @pytest.mark.parametrize(
        ("extra_text", "expected_count"),
        [
            pytest.param(
                "", RecordCount.exact(5), id="decompressed-size-equals-the-budget"
            ),
            pytest.param(
                "X",
                RecordCount.exact(6),
                id="decompressed-size-one-byte-over-the-budget",
            ),
        ],
    )
    def test_counts_exactly_only_while_the_decompressed_text_fits_the_budget(
        self, extra_text: str, expected_count: RecordCount
    ) -> None:
        text = SHORT_HEADER + SHORT_ROW * 5
        limits = InspectionLimits(text_head_bytes=4096, exact_count_max_bytes=len(text))
        source = source_of(compressed((text + extra_text).encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result.schema.names == ("id", "rate")
        assert result.record_count == expected_count


UNICODE_ONLY_WHITESPACE = [
    pytest.param(chr(code_point), id=f"U+{code_point:04X}")
    for code_point in (
        0x1C,
        0x1D,
        0x1E,
        0x1F,
        0x85,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
]
BLANK_UNICODE_FIELDS = [
    *UNICODE_ONLY_WHITESPACE,
    pytest.param("\u00a0\u3000", id="two-different-spaces"),
    pytest.param("\u2003 \t", id="em-space-then-ascii-whitespace"),
    pytest.param(" \u00a0 ", id="no-break-space-between-ascii-spaces"),
]
INVISIBLE_NON_WHITESPACE = [
    pytest.param("\u200b", id="zero-width-space"),
    pytest.param("\u2060", id="word-joiner"),
    pytest.param("\u180e", id="mongolian-vowel-separator"),
]


class TestUnicodeWhitespaceHeaderNames:
    @pytest.mark.parametrize("blank_field", BLANK_UNICODE_FIELDS)
    def test_names_a_field_of_only_whitespace_by_its_position(
        self, blank_field: str
    ) -> None:
        data = f"comp_cd,{blank_field},tail\nAB,1,2\n".encode()

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("comp_cd", "string"), ("col1", "double"), ("tail", "string")
        )

    def test_names_every_blank_field_by_its_own_position(self) -> None:
        data = "\u00a0,\u3000,rate\nAB,1,2\n".encode()

        result = inspect_bytes(data)

        assert result.schema == expected_schema(
            ("col0", "string"), ("col1", "double"), ("rate", "string")
        )

    @pytest.mark.parametrize(
        ("header", "duplicate"),
        [("\u00a0,col0", "col0"), ("col1,\u3000", "col1")],
    )
    def test_rejects_a_blank_name_that_collides_with_a_positional_name(
        self, header: str, duplicate: str
    ) -> None:
        data = f"{header}\nAB,1\n".encode()

        with pytest.raises(InspectionError, match=duplicate):
            inspect_bytes(data)

    @pytest.mark.parametrize(
        ("field", "expected_name"),
        [
            pytest.param("\u00a0id", "id", id="leading-no-break-space"),
            pytest.param("id\u3000", "id", id="trailing-ideographic-space"),
            pytest.param("\u00a0id\u3000", "id", id="both-sides"),
            pytest.param("\u00a0ID", "id", id="lowercased-after-the-space"),
            pytest.param("\u00a0\u3000id", "id", id="two-different-spaces"),
            pytest.param("\u2028\x1cid\x1f\u2029", "id", id="separator-characters"),
            pytest.param(" \t\u00a0id\u00a0 \t", "id", id="mixed-with-ascii"),
            pytest.param("a\u00a0b", "a\u00a0b", id="inner-no-break-space-stays"),
            pytest.param(
                "\u00a0one\u3000two\u00a0", "one\u3000two", id="inner-space-stays"
            ),
        ],
    )
    def test_strips_whitespace_around_a_header_name(
        self, field: str, expected_name: str
    ) -> None:
        data = f"{field},rate\nAB,1\n".encode()

        result = inspect_bytes(data)

        assert result.schema.names == (expected_name, "rate")

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param("id,\u00a0ID", id="no-break-space-and-case"),
            pytest.param("\u3000id,rate,ID\u00a0", id="padding-on-both-copies"),
            pytest.param("id\u2003,Id", id="em-space"),
        ],
    )
    def test_rejects_names_that_differ_only_by_whitespace_padding_and_case(
        self, header: str
    ) -> None:
        data = f"{header}\nAB,1\n".encode()

        with pytest.raises(InspectionError, match="duplicate"):
            inspect_bytes(data)

    @pytest.mark.parametrize(
        "name",
        [pytest.param("café", id="accented-letter"), *INVISIBLE_NON_WHITESPACE],
    )
    def test_keeps_a_non_ascii_name_that_is_not_whitespace(self, name: str) -> None:
        data = f"{name},rate\nAB,1\n".encode()

        result = inspect_bytes(data)

        assert result.schema == expected_schema((name, "string"), ("rate", "double"))


class TestAsciiBlankHeaderNames:
    @pytest.mark.parametrize(
        "blank_field",
        [
            pytest.param("\t", id="tab"),
            pytest.param("\x0b", id="vertical-tab"),
            pytest.param("\x0c", id="form-feed"),
            pytest.param(" \t\x0b\x0c ", id="every-ascii-whitespace-but-line-breaks"),
            pytest.param('"\n"', id="quoted-line-feed"),
            pytest.param('"\r\n"', id="quoted-carriage-return-line-feed"),
        ],
    )
    def test_names_a_field_of_only_ascii_whitespace_by_its_position(
        self, blank_field: str
    ) -> None:
        data = f"comp_cd,{blank_field},tail\nAB,1,2\n".encode()

        result = inspect_bytes(data, QUOTED)

        assert result.schema == expected_schema(
            ("comp_cd", "string"), ("col1", "double"), ("tail", "string")
        )


ACCENTED_AT_FIELD_LIMIT = "\u00e9" * CSV_FIELD_SIZE_LIMIT
ACCENTED_OVERSIZE_FIELD = "\u00e9" * (CSV_FIELD_SIZE_LIMIT + 1)
AT_FIELD_LIMIT = "x" * CSV_FIELD_SIZE_LIMIT
ROOMY_LIMITS = InspectionLimits(
    text_head_bytes=1_000_000, exact_count_max_bytes=1_000_000
)
CUT_BY_HEAD_LIMITS = InspectionLimits(
    text_head_bytes=140_000, exact_count_max_bytes=1000
)
FIELD_AT_THE_LIMIT_CASES = [
    pytest.param(
        (HEADER + f"AB,{AT_FIELD_LIMIT}\n").encode(),
        PLAIN,
        (7, 4),
        id="record",
    ),
    pytest.param(
        f"{AT_FIELD_LIMIT},rate\nAB,1\n".encode(),
        PLAIN,
        (CSV_FIELD_SIZE_LIMIT, 4),
        id="header",
    ),
    pytest.param(
        f"AB,{AT_FIELD_LIMIT}\n".encode(),
        HEADERLESS,
        (7, 4),
        id="headerless-record",
    ),
    pytest.param(
        (HEADER + f'"{AT_FIELD_LIMIT}",1\n').encode(),
        QUOTED,
        (7, 4),
        id="quoted-record",
    ),
    pytest.param(
        (HEADER + f"AB,{AT_FIELD_LIMIT}").encode(),
        PLAIN,
        (7, 4),
        id="final-record-without-line-feed",
    ),
    pytest.param(
        (HEADER + f"AB,{ACCENTED_AT_FIELD_LIMIT}\n").encode(),
        PLAIN,
        (7, 4),
        id="multibyte-characters",
    ),
    pytest.param(
        compressed((HEADER + f"AB,{AT_FIELD_LIMIT}\n").encode()),
        GZIPPED,
        (7, 4),
        id="gzip-record",
    ),
]
FIELD_BEYOND_THE_LIMIT_CASES = [
    pytest.param(
        f"AB,{OVERSIZE_FIELD}\n".encode(),
        HEADERLESS,
        ROOMY_LIMITS,
        "line 1",
        id="headerless-record",
    ),
    pytest.param(
        (HEADER + f"AB,{ACCENTED_OVERSIZE_FIELD}\n").encode(),
        PLAIN,
        ROOMY_LIMITS,
        "line 2",
        id="multibyte-characters",
    ),
    pytest.param(
        (HEADER + f"AB,{OVERSIZE_FIELD}").encode(),
        PLAIN,
        ROOMY_LIMITS,
        "line 2",
        id="final-record-without-line-feed",
    ),
    pytest.param(
        (HEADER + f"AB,{'x' * 200_000}\n" + ROW * 100).encode(),
        PLAIN,
        CUT_BY_HEAD_LIMITS,
        "line 2",
        id="record-cut-by-the-head",
    ),
]


def name_lengths_of(result: InspectionResult) -> tuple[int, ...]:
    return tuple(len(name) for name in result.schema.names)


class TestFieldSizeLimitBoundary:
    @pytest.mark.parametrize(
        ("data", "file_format", "expected_name_lengths"), FIELD_AT_THE_LIMIT_CASES
    )
    def test_accepts_a_field_of_exactly_the_csv_field_size_limit(
        self,
        data: bytes,
        file_format: CsvFormat,
        expected_name_lengths: tuple[int, ...],
    ) -> None:
        result = inspector_for(file_format, ROOMY_LIMITS).inspect(source_of(data))

        assert name_lengths_of(result) == expected_name_lengths
        assert result.record_count == RecordCount.exact(1)

    @pytest.mark.parametrize(
        ("data", "file_format", "limits", "line_label"), FIELD_BEYOND_THE_LIMIT_CASES
    )
    def test_rejects_a_field_one_character_beyond_the_csv_field_size_limit(
        self,
        data: bytes,
        file_format: CsvFormat,
        limits: InspectionLimits,
        line_label: str,
    ) -> None:
        with pytest.raises(
            InspectionError,
            match=rf"{line_label}.*field larger than field limit \({CSV_FIELD_SIZE_LIMIT}\)",
        ):
            inspector_for(file_format, limits).inspect(source_of(data))

    def test_leaves_the_process_wide_csv_field_size_limit_untouched(self) -> None:
        inspect_bytes((HEADER + f"AB,{AT_FIELD_LIMIT}\n").encode(), PLAIN, ROOMY_LIMITS)

        assert csv.field_size_limit() == CSV_FIELD_SIZE_LIMIT


OVERSIZE_LINE = "x" * 99 + "\n"
MULTI_LINE_OVERSIZE_RECORD = '"' + OVERSIZE_LINE * 1_400 + '",1\n'
QUOTED_HEADERLESS = CsvFormat(header_lines=0, quote_char='"')
PHYSICAL_LINE_BREAK = re.compile(r"\r\n|\r|\n")
RECORD_START_LINE_CASES = [
    pytest.param("comp_cd,rate\n", 1, 2, id="after-the-header"),
    pytest.param("comp_cd,rate\nAB,1\nCD,2\n", 1, 4, id="after-two-records"),
    pytest.param('comp_cd,rate\n"A\nB\nC",1\n', 1, 5, id="after-a-multi-line-record"),
    pytest.param("", 1, 1, id="as-the-header"),
    pytest.param("", 0, 1, id="as-the-first-headerless-record"),
    pytest.param("AB,1\nCD,2\n", 0, 3, id="after-two-headerless-records"),
]


def oversize_field_message(line_label: str) -> str:
    return (
        rf"^{re.escape(KEY)} is not valid CSV at {line_label}: "
        rf"field larger than field limit \({CSV_FIELD_SIZE_LIMIT}\)$"
    )


def encoded(text: str, compression: Compression) -> bytes:
    if compression is Compression.GZIP:
        return compressed(text.encode())

    return text.encode()


class TestCsvErrorLineNumbers:
    @pytest.mark.parametrize("compression", [Compression.NONE, Compression.GZIP])
    @pytest.mark.parametrize("line_ending", LINE_ENDINGS)
    @pytest.mark.parametrize(
        ("preceding_text", "header_lines", "start_line"), RECORD_START_LINE_CASES
    )
    def test_names_the_line_where_a_multi_line_record_starts(
        self,
        preceding_text: str,
        header_lines: int,
        start_line: int,
        line_ending: str,
        compression: Compression,
    ) -> None:
        text = (preceding_text + MULTI_LINE_OVERSIZE_RECORD).replace("\n", line_ending)
        file_format = CsvFormat(
            header_lines=header_lines, quote_char='"', compression=compression
        )

        with pytest.raises(
            InspectionError, match=oversize_field_message(f"line {start_line}")
        ):
            inspector_for(file_format, ROOMY_LIMITS).inspect(
                source_of(encoded(text, compression))
            )

    @pytest.mark.parametrize("line_ending", LINE_ENDINGS)
    def test_names_the_line_where_a_record_starts_when_the_head_cuts_the_record(
        self, line_ending: str
    ) -> None:
        text = (HEADER + MULTI_LINE_OVERSIZE_RECORD).replace("\n", line_ending)

        with pytest.raises(InspectionError, match=oversize_field_message("line 2")):
            inspector_for(QUOTED, CUT_BY_HEAD_LIMITS).inspect(source_of(text.encode()))

    @pytest.mark.parametrize(
        ("data", "file_format", "limits", "line_label"),
        [*OVERSIZE_FIELD_CASES, *FIELD_BEYOND_THE_LIMIT_CASES],
    )
    def test_keeps_naming_the_line_of_a_single_line_record(
        self,
        data: bytes,
        file_format: CsvFormat,
        limits: InspectionLimits,
        line_label: str,
    ) -> None:
        with pytest.raises(InspectionError, match=oversize_field_message(line_label)):
            inspector_for(file_format, limits).inspect(source_of(data))

    @settings(max_examples=50)
    @given(GENERATED_RECORDS)
    def test_counts_every_physical_line_break_before_the_record_once(
        self, records: list[list[str]]
    ) -> None:
        preceding_text = written_csv(records, ",").decode()
        start_line = len(PHYSICAL_LINE_BREAK.findall(preceding_text)) + 1
        data = (preceding_text + MULTI_LINE_OVERSIZE_RECORD).encode()

        with pytest.raises(
            InspectionError, match=oversize_field_message(f"line {start_line}")
        ):
            inspector_for(QUOTED_HEADERLESS, ROOMY_LIMITS).inspect(source_of(data))


UNUSUAL_SEPARATOR_CHARACTERS = [
    pytest.param("\u0000", id="nul"),
    pytest.param("\x0b", id="vertical-tab"),
    pytest.param("\x0c", id="form-feed"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
]
UNUSUAL_DELIMITERS = [
    *UNUSUAL_SEPARATOR_CHARACTERS,
    pytest.param("\xa0", id="no-break-space"),
    pytest.param("\ufeff", id="zero-width-no-break-space"),
    pytest.param("\u200b", id="zero-width-space"),
]
UNUSUAL_QUOTE_CHARACTERS = [
    pytest.param("\u0000", id="nul"),
    pytest.param("\x0b", id="vertical-tab"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
]
IN_FIELD_SEPARATOR_CHARACTERS = [
    pytest.param("\x0b", id="vertical-tab"),
    pytest.param("\x0c", id="form-feed"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
]


class TestUnusualDelimitersAndQuotes:
    @pytest.mark.parametrize("delimiter", UNUSUAL_DELIMITERS)
    def test_splits_the_header_and_counts_records_by_an_unusual_delimiter(
        self, delimiter: str
    ) -> None:
        data = f"comp_cd{delimiter}rate\nAB{delimiter}1\nCD{delimiter}2\n".encode()

        result = inspect_bytes(data, CsvFormat(delimiter=delimiter))

        assert result.schema.names == ("comp_cd", "rate")
        assert result.record_count == RecordCount.exact(2)

    @pytest.mark.parametrize("quote_char", UNUSUAL_QUOTE_CHARACTERS)
    def test_keeps_a_line_break_inside_a_field_quoted_by_an_unusual_character(
        self, quote_char: str
    ) -> None:
        data = f"comp_cd,rate\n{quote_char}A\nB{quote_char},1\nCD,2\n".encode()

        result = inspect_bytes(data, CsvFormat(quote_char=quote_char))

        assert result.schema.names == ("comp_cd", "rate")
        assert result.record_count == RecordCount.exact(2)

    @pytest.mark.parametrize("separator", IN_FIELD_SEPARATOR_CHARACTERS)
    @pytest.mark.parametrize(
        ("file_format", "prefix"),
        [
            pytest.param(PLAIN, HEADER, id="plain"),
            pytest.param(HEADERLESS, "", id="headerless"),
        ],
    )
    def test_does_not_split_a_record_at_a_unicode_or_control_separator_inside_a_field(
        self, separator: str, file_format: CsvFormat, prefix: str
    ) -> None:
        data = f"{prefix}AB,1{separator}2\nCD,3\n".encode()

        result = inspect_bytes(data, file_format)

        assert result.record_count == RecordCount.exact(2)

    @pytest.mark.parametrize("separator", IN_FIELD_SEPARATOR_CHARACTERS)
    def test_does_not_split_a_gzip_record_at_a_unicode_or_control_separator_inside_a_field(
        self, separator: str
    ) -> None:
        data = compressed(f"{HEADER}AB,1{separator}2\nCD,3\n".encode())

        result = inspect_bytes(data, GZIPPED)

        assert result.record_count == RecordCount.exact(2)


GZIP_HEAD_AND_BUDGET = [
    pytest.param(40, 4096, id="budget-above-the-head"),
    pytest.param(4096, 40, id="head-above-the-budget"),
    pytest.param(40, 40, id="budget-equals-the-head"),
]
GZIP_HEAD_BOUNDARY_COUNTS = {
    (40, 4096): RecordCount.exact(2),
    (4096, 40): RecordCount.unknown(),
    (40, 40): RecordCount.unknown(),
}


class TestGzipHeaderAtTheHeadBoundary:
    @pytest.mark.parametrize(
        ("text_head_bytes", "exact_count_max_bytes"), GZIP_HEAD_AND_BUDGET
    )
    def test_reads_a_header_line_ending_exactly_at_the_head(
        self, text_head_bytes: int, exact_count_max_bytes: int
    ) -> None:
        wide_name = "x" * (text_head_bytes - len("id,\n"))
        limits = InspectionLimits(
            text_head_bytes=text_head_bytes, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(compressed(f"id,{wide_name}\nA,1\nB,2\n".encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert result.schema.names == ("id", wide_name)
        assert (
            result.record_count
            == GZIP_HEAD_BOUNDARY_COUNTS[(text_head_bytes, exact_count_max_bytes)]
        )

    @pytest.mark.parametrize(
        ("text_head_bytes", "exact_count_max_bytes"), GZIP_HEAD_AND_BUDGET
    )
    def test_rejects_a_header_line_one_byte_beyond_the_head(
        self, text_head_bytes: int, exact_count_max_bytes: int
    ) -> None:
        wide_name = "x" * (text_head_bytes - len("id,\n") + 1)
        limits = InspectionLimits(
            text_head_bytes=text_head_bytes, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(compressed(f"id,{wide_name}\nA,1\nB,2\n".encode()))

        with pytest.raises(
            InspectionError,
            match=rf"no complete header within {text_head_bytes} text head bytes",
        ):
            inspector_for(GZIPPED, limits).inspect(source)


FORMATS_BY_NAME = {
    "plain": PLAIN,
    "quoted": QUOTED,
    "headerless": HEADERLESS,
    "gzip": GZIPPED,
    "headerless-gzip": HEADERLESS_GZIPPED,
}
PLAIN_FORMAT_NAMES = ("plain", "quoted", "headerless")
GZIP_FORMAT_NAMES = ("gzip", "headerless-gzip")
EMPTY_OBJECTS = [
    ("zero-byte", b"", (*PLAIN_FORMAT_NAMES, *GZIP_FORMAT_NAMES)),
    ("byte-order-mark-only", BYTE_ORDER_MARK, PLAIN_FORMAT_NAMES),
    ("one-empty-gzip-member", compressed(b""), GZIP_FORMAT_NAMES),
    ("three-empty-gzip-members", compressed(b"") * 3, GZIP_FORMAT_NAMES),
    ("gzip-byte-order-mark-only", compressed(BYTE_ORDER_MARK), GZIP_FORMAT_NAMES),
]
EMPTY_OBJECT_CASES = [
    pytest.param(data, FORMATS_BY_NAME[format_name], id=f"{object_name}-{format_name}")
    for object_name, data, format_names in EMPTY_OBJECTS
    for format_name in format_names
]
EMPTY_EVIDENCE_LIMITS = [
    pytest.param(InspectionLimits(), id="default-limits"),
    pytest.param(MINIMAL_BUDGET, id="minimal-exact-count-budget"),
]
ZERO_BYTE_FORMATS = [
    pytest.param(file_format, id=name) for name, file_format in FORMATS_BY_NAME.items()
]
HEADER_ONLY_CASES = [
    pytest.param(PLAIN, b"sku,price", id="plain-without-a-line-break"),
    pytest.param(PLAIN, b"sku,price\n", id="plain-line-feed"),
    pytest.param(PLAIN, b"sku,price\r\n", id="plain-carriage-return-line-feed"),
    pytest.param(QUOTED, b"sku,price\r\n", id="quoted-carriage-return-line-feed"),
    pytest.param(GZIPPED, compressed(b"sku,price"), id="gzip-without-a-line-break"),
    pytest.param(GZIPPED, compressed(b"sku,price\n"), id="gzip-line-feed"),
    pytest.param(
        GZIPPED, compressed(b"sku,price\r\n"), id="gzip-carriage-return-line-feed"
    ),
]
EXTRA_NAME_HEADER_CASES = [
    pytest.param(PLAIN, b"sku,price,note,batch\n", id="plain"),
    pytest.param(GZIPPED, compressed(b"sku,price,note,batch\n"), id="gzip"),
]
HEADERLESS_RECORD_CASES = [
    pytest.param(HEADERLESS, b"widget,12.50", 1, id="one-record-without-a-line-break"),
    pytest.param(HEADERLESS, b"widget,12.50\n", 1, id="one-record"),
    pytest.param(HEADERLESS, b"widget,12.50\nbolt,0.75\n", 2, id="two-records"),
    pytest.param(HEADERLESS, b"\n", 1, id="one-blank-record"),
    pytest.param(
        HEADERLESS, BYTE_ORDER_MARK + b"widget,12.50\n", 1, id="after-a-byte-order-mark"
    ),
    pytest.param(
        HEADERLESS_GZIPPED, compressed(b"widget,12.50\n"), 1, id="gzip-one-record"
    ),
    pytest.param(HEADERLESS_GZIPPED, compressed(b"\n"), 1, id="gzip-one-blank-record"),
]
PARSE_FAILURE_CASES = [
    pytest.param(
        b"sku,pr\xffice\n", PLAIN, LIMITS, id="invalid-utf8-in-a-header-only-object"
    ),
    pytest.param(b"sku,price\n", GZIPPED, LIMITS, id="plain-text-under-a-gzip-format"),
    pytest.param(
        compressed(b"sku,price\n")[:-4],
        GZIPPED,
        LIMITS,
        id="truncated-gzip-read-whole",
    ),
    pytest.param(
        b"sku," + b"x" * 120 + b"\n" + b"a,1\n" * 30,
        PLAIN,
        LIMITS,
        id="header-incomplete-within-the-head-of-a-large-object",
    ),
    pytest.param(b"\n" + b"a,1\n" * 5, PLAIN, LIMITS, id="blank-header-record"),
    pytest.param(
        b"sku,price\n" + f'"{OVERSIZE_FIELD}",1\n'.encode(),
        QUOTED,
        WIDE_LIMITS,
        id="quoted-field-over-the-field-limit",
    ),
]


class TestEmptyObjectEvidence:
    @pytest.mark.parametrize("limits", EMPTY_EVIDENCE_LIMITS)
    @pytest.mark.parametrize(("data", "file_format"), EMPTY_OBJECT_CASES)
    def test_an_object_without_any_text_is_empty_with_an_exact_zero_count(
        self, data: bytes, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        result = inspector_for(file_format, limits).inspect(source_of(data))

        assert result == InspectionResult.empty(RecordCount.exact(0))
        assert result.is_empty

    @pytest.mark.parametrize("limits", EMPTY_EVIDENCE_LIMITS)
    @pytest.mark.parametrize("file_format", ZERO_BYTE_FORMATS)
    def test_reads_nothing_from_a_zero_byte_object(
        self, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        source = source_of(b"")

        inspector_for(file_format, limits).inspect(source)

        assert source.reads == ()


class TestHeaderOnlyObjectsAreNotEmpty:
    @pytest.mark.parametrize(("file_format", "data"), HEADER_ONLY_CASES)
    def test_carries_the_header_names_with_an_exact_zero_count(
        self, file_format: CsvFormat, data: bytes
    ) -> None:
        result = inspect_bytes(data, file_format)

        assert result == InspectionResult(
            expected_schema(("sku", "string"), ("price", "double")),
            RecordCount.exact(0),
        )
        assert not result.is_empty

    @pytest.mark.parametrize(("file_format", "data"), EXTRA_NAME_HEADER_CASES)
    def test_types_header_names_beyond_the_contract_as_strings(
        self, file_format: CsvFormat, data: bytes
    ) -> None:
        result = inspect_bytes(data, file_format)

        assert result == InspectionResult(
            expected_schema(
                ("sku", "string"),
                ("price", "double"),
                ("note", "string"),
                ("batch", "string"),
            ),
            RecordCount.exact(0),
        )
        assert not result.is_empty


class TestHeaderlessObjectsWithRecordsAreNotEmpty:
    @pytest.mark.parametrize(
        ("file_format", "data", "record_count"), HEADERLESS_RECORD_CASES
    )
    def test_carries_the_contract_columns_and_counts_every_record(
        self, file_format: CsvFormat, data: bytes, record_count: int
    ) -> None:
        result = inspect_bytes(data, file_format)

        assert result == InspectionResult(CONTRACT, RecordCount.exact(record_count))
        assert not result.is_empty


class TestParseFailuresAreNeverEmpty:
    @pytest.mark.parametrize(("data", "file_format", "limits"), PARSE_FAILURE_CASES)
    def test_raises_an_inspection_error_instead_of_returning_a_result(
        self, data: bytes, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        with pytest.raises(InspectionError):
            inspector_for(file_format, limits).inspect(source_of(data))


TRUNCATION_LIMITS = InspectionLimits(text_head_bytes=100, exact_count_max_bytes=100)
PADDED_HEADER = b"sku,price\n" + b" " * 200
RECORDS_AFTER_A_HEADER = b"sku,price\n" + b"widget,12.50\n" * 20
HEADERLESS_RECORDS = b"widget,12.50\n" * 20
TRUNCATED_GZIP_CASES = [
    pytest.param(
        compressed(b"sku,price\n" + b" " * 91)[:-8],
        GZIPPED,
        id="header-padded-to-one-byte-past-the-limit-without-a-trailer",
    ),
    pytest.param(
        compressed(PADDED_HEADER)[:-8],
        GZIPPED,
        id="header-then-padding-without-a-trailer",
    ),
    pytest.param(
        compressed(RECORDS_AFTER_A_HEADER)[:-8],
        GZIPPED,
        id="header-and-records-without-a-trailer",
    ),
    pytest.param(
        compressed(RECORDS_AFTER_A_HEADER)[:-1],
        GZIPPED,
        id="header-and-records-missing-the-last-trailer-byte",
    ),
    pytest.param(
        compressed(HEADERLESS_RECORDS)[:-8],
        HEADERLESS_GZIPPED,
        id="headerless-records-without-a-trailer",
    ),
    pytest.param(
        compressed(b"sku,price\n") + compressed(HEADERLESS_RECORDS)[:-8],
        GZIPPED,
        id="last-member-without-a-trailer",
    ),
    pytest.param(
        compressed(RECORDS_AFTER_A_HEADER) + compressed(b"bolt,0.75\n")[:-8],
        GZIPPED,
        id="short-last-member-without-a-trailer-after-a-member-over-the-limit",
    ),
]
COMPLETE_GZIP_OVER_THE_LIMIT_CASES = [
    pytest.param(compressed(RECORDS_AFTER_A_HEADER), GZIPPED, id="header-and-records"),
    pytest.param(compressed(HEADERLESS_RECORDS), HEADERLESS_GZIPPED, id="headerless"),
]


class TestTruncatedGzipReadWhole:
    @pytest.mark.parametrize(("data", "file_format"), TRUNCATED_GZIP_CASES)
    def test_rejects_a_truncated_stream_whatever_the_size_of_its_decoded_text(
        self, data: bytes, file_format: CsvFormat
    ) -> None:
        source = source_of(data)

        with pytest.raises(InspectionError, match="truncated gzip stream"):
            inspector_for(file_format, TRUNCATION_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)

    @pytest.mark.parametrize(
        ("data", "file_format"), COMPLETE_GZIP_OVER_THE_LIMIT_CASES
    )
    def test_accepts_a_complete_stream_whose_decoded_text_exceeds_the_limits(
        self, data: bytes, file_format: CsvFormat
    ) -> None:
        source = source_of(data)

        result = inspector_for(file_format, TRUNCATION_LIMITS).inspect(source)

        assert source.size <= TRUNCATION_LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, source.size),)
        assert result.record_count == RecordCount.unknown()
        assert not result.is_empty

    def test_accepts_the_cut_head_of_a_large_object_without_further_reads(self) -> None:
        rows = "".join(f"item{number},{number}.5\n" for number in range(200))
        source = source_of(compressed(("sku,price\n" + rows).encode()))

        result = inspector_for(GZIPPED, TRUNCATION_LIMITS).inspect(source)

        assert source.size > TRUNCATION_LIMITS.exact_count_max_bytes
        assert source.reads == (RangeRead(0, TRUNCATION_LIMITS.text_head_bytes),)
        assert result == InspectionResult(
            expected_schema(("sku", "string"), ("price", "double")),
            RecordCount.unknown(),
        )


CUT_GZIP_LIMITS = InspectionLimits(text_head_bytes=20, exact_count_max_bytes=1)
CUT_PREFIX_WITH_HEADER_CASES = [
    pytest.param(
        compressed(b"") * 3, GZIPPED, CUT_GZIP_LIMITS, id="three-empty-gzip-members"
    ),
]
CUT_PREFIX_WITHOUT_HEADER_CASES = [
    pytest.param(
        compressed(b"") * 3,
        HEADERLESS_GZIPPED,
        CUT_GZIP_LIMITS,
        id="headerless-three-empty-gzip-members",
    ),
]


class TestCutPrefixIsNeverEmptyEvidence:
    @pytest.mark.parametrize(
        ("data", "file_format", "limits"), CUT_PREFIX_WITH_HEADER_CASES
    )
    def test_rejects_a_head_that_ends_before_any_text(
        self, data: bytes, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        source = source_of(data)

        with pytest.raises(InspectionError, match="no complete header"):
            inspector_for(file_format, limits).inspect(source)

        assert source.size > limits.text_head_bytes
        assert source.reads == (RangeRead(0, limits.text_head_bytes),)

    @pytest.mark.parametrize(
        ("data", "file_format", "limits"), CUT_PREFIX_WITHOUT_HEADER_CASES
    )
    def test_keeps_the_contract_columns_with_an_unknown_count_when_no_header_is_expected(
        self, data: bytes, file_format: CsvFormat, limits: InspectionLimits
    ) -> None:
        source = source_of(data)

        result = inspector_for(file_format, limits).inspect(source)

        assert source.reads == (RangeRead(0, limits.text_head_bytes),)
        assert result == InspectionResult(CONTRACT, RecordCount.unknown())
        assert not result.is_empty


GZIP_TEXT_BOUNDARY = SHORT_HEADER + SHORT_ROW * 10
GZIP_COUNT_BOUNDARY_CASES = [
    pytest.param(
        108, 1, RecordCount.exact(10), id="text-equals-the-head-over-a-one-byte-budget"
    ),
    pytest.param(
        200, 1, RecordCount.exact(10), id="text-inside-the-head-over-a-one-byte-budget"
    ),
    pytest.param(
        108,
        107,
        RecordCount.exact(10),
        id="text-equals-the-head-one-byte-over-the-budget",
    ),
    pytest.param(
        107,
        1,
        RecordCount.unknown(),
        id="text-one-byte-past-the-head-over-a-one-byte-budget",
    ),
    pytest.param(
        107,
        107,
        RecordCount.unknown(),
        id="text-one-byte-past-the-head-and-the-budget",
    ),
    pytest.param(
        107,
        108,
        RecordCount.exact(10),
        id="text-one-byte-past-the-head-equals-the-budget",
    ),
    pytest.param(
        50, 108, RecordCount.exact(10), id="text-far-past-the-head-equals-the-budget"
    ),
]


class TestGzipCountWhenTheWholeDecodedTextIsInHand:
    def test_counts_zero_records_exactly_for_a_header_only_object_under_a_one_byte_budget(
        self,
    ) -> None:
        source = source_of(compressed(b"sku\n"))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            expected_schema(("sku", "string")), RecordCount.exact(0)
        )

    @pytest.mark.parametrize(
        ("text_head_bytes", "exact_count_max_bytes", "expected_count"),
        GZIP_COUNT_BOUNDARY_CASES,
    )
    def test_counts_exactly_when_the_text_fits_the_head_and_keeps_the_budget_rule_beyond_it(
        self,
        text_head_bytes: int,
        exact_count_max_bytes: int,
        expected_count: RecordCount,
    ) -> None:
        limits = InspectionLimits(
            text_head_bytes=text_head_bytes, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(compressed(GZIP_TEXT_BOUNDARY.encode()))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            expected_schema(("id", "string"), ("rate", "double")), expected_count
        )

    @pytest.mark.parametrize(
        ("members", "expected_count"),
        [
            ((HEADER + ROW * 2, ROW * 3), 5),
            ((HEADER + "ABCD,12", ".50\n" + ROW), 2),
        ],
    )
    def test_counts_records_across_gzip_members_under_a_one_byte_budget(
        self, members: tuple[str, str], expected_count: int
    ) -> None:
        source = source_of(b"".join(compressed(member.encode()) for member in members))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.size < MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(CONTRACT, RecordCount.exact(expected_count))


EMPTY_MEMBER_COUNT = 120_000
SKU_SCHEMA = expected_schema(("sku", "string"))
HEAD_WIDTH_COLUMN = "c" * 99
HEAD_WIDTH_HEADER_SCHEMA = expected_schema((HEAD_WIDTH_COLUMN, "string"))
HEAD_WIDTH_HEADER_OBJECT = (HEAD_WIDTH_COLUMN + "\n" + "1\n" * 400).encode()
GZIP_MARK_COUNT_CASES = [
    pytest.param(b"", 98, RecordCount.exact(1), id="no-mark-text-inside-the-head"),
    pytest.param(b"", 100, RecordCount.exact(1), id="no-mark-text-equals-the-head"),
    pytest.param(
        b"", 101, RecordCount.unknown(), id="no-mark-text-one-byte-past-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK, 98, RecordCount.exact(1), id="mark-text-inside-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK, 100, RecordCount.exact(1), id="mark-text-equals-the-head"
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        101,
        RecordCount.unknown(),
        id="mark-text-one-byte-past-the-head",
    ),
]
PLAIN_MARK_WHOLE_OBJECT_CASES = [
    pytest.param(b"", 100, id="no-mark-text-equals-the-head"),
    pytest.param(BYTE_ORDER_MARK, 98, id="mark-text-inside-the-head"),
    pytest.param(BYTE_ORDER_MARK, 100, id="mark-text-equals-the-head"),
]
MARK_PREFIXES = [
    pytest.param(b"", id="no-mark"),
    pytest.param(BYTE_ORDER_MARK, id="mark"),
]


def padded_sku_text(length: int) -> bytes:
    return b"sku\n1".ljust(length)


class TestGzipDrainingWithManyMembers:
    def test_holds_a_small_share_of_the_object_while_draining_many_empty_members(
        self,
    ) -> None:
        data = (
            compressed(b"sku\n")
            + compressed(b"") * EMPTY_MEMBER_COUNT
            + compressed(b"1\n")
        )
        source = source_of(data)
        limits = InspectionLimits(
            text_head_bytes=MINIMAL_BUDGET_HEAD_BYTES, exact_count_max_bytes=source.size
        )

        result, peak_bytes = measure_peak_memory(
            lambda: inspector_for(GZIPPED, limits).inspect(source)
        )

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(SKU_SCHEMA, RecordCount.exact(1))
        assert peak_bytes < source.size // 2


class TestByteOrderMarkDoesNotCountAgainstTheHead:
    @pytest.mark.parametrize(
        ("prefix", "text_length", "expected_count"), GZIP_MARK_COUNT_CASES
    )
    def test_counts_a_gzip_object_exactly_when_its_text_fits_the_head_with_or_without_a_mark(
        self, prefix: bytes, text_length: int, expected_count: RecordCount
    ) -> None:
        source = source_of(compressed(prefix + padded_sku_text(text_length)))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(SKU_SCHEMA, expected_count)

    @pytest.mark.parametrize("prefix", MARK_PREFIXES)
    def test_finds_a_header_filling_the_head_of_a_gzip_object_after_the_mark(
        self, prefix: bytes
    ) -> None:
        source = source_of(compressed(prefix + HEAD_WIDTH_HEADER_OBJECT))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.size <= MINIMAL_BUDGET_HEAD_BYTES
        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(
            HEAD_WIDTH_HEADER_SCHEMA, RecordCount.unknown()
        )

    @pytest.mark.parametrize("prefix", MARK_PREFIXES)
    def test_finds_a_header_filling_the_head_of_a_large_plain_object_after_the_mark(
        self, prefix: bytes
    ) -> None:
        source = source_of(prefix + HEAD_WIDTH_HEADER_OBJECT)

        result = inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source)

        assert source.bytes_read == MINIMAL_BUDGET_HEAD_BYTES + len(prefix)
        assert result == InspectionResult(
            HEAD_WIDTH_HEADER_SCHEMA, RecordCount.unknown()
        )

    @pytest.mark.parametrize(("prefix", "text_length"), PLAIN_MARK_WHOLE_OBJECT_CASES)
    def test_reads_and_counts_exactly_a_plain_object_whose_text_fits_the_head(
        self, prefix: bytes, text_length: int
    ) -> None:
        source = source_of(prefix + padded_sku_text(text_length))

        result = inspector_for(PLAIN, MINIMAL_BUDGET).inspect(source)

        assert source.bytes_read == source.size
        assert result == InspectionResult(SKU_SCHEMA, RecordCount.exact(1))


TWO_BYTE_HEAD_LIMITS = InspectionLimits(text_head_bytes=2, exact_count_max_bytes=1)
UNCOMPRESSED_FORMATS = [
    pytest.param(PLAIN, id="plain"),
    pytest.param(QUOTED, id="quoted"),
    pytest.param(HEADERLESS, id="headerless"),
]
MARK_ONLY_READS = [
    pytest.param(
        SINGLE_BYTE_LIMITS, (RangeRead(0, 1), RangeRead(1, 2)), id="one-byte-head"
    ),
    pytest.param(
        TWO_BYTE_HEAD_LIMITS, (RangeRead(0, 2), RangeRead(2, 1)), id="two-byte-head"
    ),
]
MARKED_HEADER_CASES = [
    pytest.param(
        BYTE_ORDER_MARK + b"A",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 2)),
        "a",
        id="one-letter-header-two-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"A",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        "a",
        id="one-letter-header-one-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"AB",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        "ab",
        id="two-letter-header-two-byte-head",
    ),
]
CUT_BEHIND_MARK_CASES = [
    pytest.param(
        BYTE_ORDER_MARK + b"AB",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        id="one-byte-head",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"ABC",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        id="two-byte-head",
    ),
]
TINY_HEAD_LIMITS = [
    pytest.param(SINGLE_BYTE_LIMITS, id="one-byte-head"),
    pytest.param(TWO_BYTE_HEAD_LIMITS, id="two-byte-head"),
]
LONGER_HEAD_LIMITS = [
    pytest.param(
        InspectionLimits(text_head_bytes=head, exact_count_max_bytes=1),
        id=f"{head}-byte-head",
    )
    for head in (3, 4)
]


def reads_of_inspecting(
    data: bytes, file_format: CsvFormat, limits: InspectionLimits
) -> tuple[RangeRead, ...]:
    source = source_of(data)
    with contextlib.suppress(InspectionError):
        inspector_for(file_format, limits).inspect(source)

    return source.reads


class TestByteOrderMarkBehindATinyHead:
    @pytest.mark.parametrize("file_format", UNCOMPRESSED_FORMATS)
    @pytest.mark.parametrize(("limits", "expected_reads"), MARK_ONLY_READS)
    def test_reads_a_mark_only_object_whole_with_one_follow_up_read(
        self,
        file_format: CsvFormat,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
    ) -> None:
        source = source_of(BYTE_ORDER_MARK)

        result = inspector_for(file_format, limits).inspect(source)

        assert source.reads == expected_reads
        assert result == InspectionResult.empty(RecordCount.exact(0))

    @pytest.mark.parametrize(
        ("data", "limits", "expected_reads", "column"), MARKED_HEADER_CASES
    )
    def test_finds_the_header_behind_the_mark_with_one_follow_up_read(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
        column: str,
    ) -> None:
        source = source_of(data)

        result = inspector_for(PLAIN, limits).inspect(source)

        assert source.reads == expected_reads
        assert result == InspectionResult(
            expected_schema((column, "string")), RecordCount.exact(0)
        )

    def test_counts_the_only_record_of_a_headerless_object_behind_the_mark(
        self,
    ) -> None:
        source = source_of(BYTE_ORDER_MARK + b"A")

        result = inspector_for(HEADERLESS, TWO_BYTE_HEAD_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, 2), RangeRead(2, 2))
        assert result == InspectionResult(CONTRACT, RecordCount.exact(1))

    @pytest.mark.parametrize(
        ("data", "limits", "expected_reads"), CUT_BEHIND_MARK_CASES
    )
    def test_gives_the_header_its_full_allowance_but_reads_no_more_than_the_mark_beyond_it(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
    ) -> None:
        source = source_of(data)

        with pytest.raises(
            InspectionError,
            match=rf"no complete header within {limits.text_head_bytes} text head bytes",
        ):
            inspector_for(PLAIN, limits).inspect(source)

        assert source.reads == expected_reads
        assert source.bytes_read == len(BYTE_ORDER_MARK) + limits.text_head_bytes

    @pytest.mark.parametrize("limits", TINY_HEAD_LIMITS)
    def test_reads_an_object_without_a_mark_once(
        self, limits: InspectionLimits
    ) -> None:
        reads = reads_of_inspecting(SMALL_TEXT, PLAIN, limits)

        assert reads == (RangeRead(0, limits.text_head_bytes),)

    @pytest.mark.parametrize("limits", LONGER_HEAD_LIMITS)
    def test_still_follows_a_whole_mark_in_a_longer_head_with_one_read(
        self, limits: InspectionLimits
    ) -> None:
        reads = reads_of_inspecting(BYTE_ORDER_MARK + SMALL_TEXT, PLAIN, limits)

        assert reads == (
            RangeRead(0, limits.text_head_bytes),
            RangeRead(limits.text_head_bytes, len(BYTE_ORDER_MARK)),
        )


GZIP_MARK_BUDGET_CASES = [
    pytest.param(b"", 198, RecordCount.unknown(), id="no-mark-budget-one-byte-short"),
    pytest.param(b"", 199, RecordCount.exact(1), id="no-mark-budget-equals-the-text"),
    pytest.param(
        BYTE_ORDER_MARK, 150, RecordCount.unknown(), id="mark-budget-far-short"
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        200,
        RecordCount.unknown(),
        id="mark-budget-equals-the-text-without-the-mark",
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        201,
        RecordCount.unknown(),
        id="mark-budget-one-byte-short",
    ),
    pytest.param(
        BYTE_ORDER_MARK,
        202,
        RecordCount.exact(1),
        id="mark-budget-equals-the-decoded-stream",
    ),
    pytest.param(
        BYTE_ORDER_MARK, 1_000, RecordCount.exact(1), id="mark-budget-far-beyond"
    ),
]


class TestGzipExactCountBudgetIncludesTheMark:
    @pytest.mark.parametrize(
        ("prefix", "exact_count_max_bytes", "expected_count"), GZIP_MARK_BUDGET_CASES
    )
    def test_counts_exactly_only_when_the_decoded_stream_with_its_mark_fits_the_budget(
        self, prefix: bytes, exact_count_max_bytes: int, expected_count: RecordCount
    ) -> None:
        limits = InspectionLimits(
            text_head_bytes=100, exact_count_max_bytes=exact_count_max_bytes
        )
        source = source_of(compressed(prefix + padded_sku_text(199)))

        result = inspector_for(GZIPPED, limits).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(SKU_SCHEMA, expected_count)


NOT_A_MARK_CASES = [
    pytest.param(
        b"\xef\xbc\xa1", SINGLE_BYTE_LIMITS, id="fullwidth-letter-one-byte-head"
    ),
    pytest.param(
        b"\xef\xbc\xa1\xff\n", SINGLE_BYTE_LIMITS, id="invalid-byte-beyond-the-head"
    ),
    pytest.param(b"\xef\xbbA", SINGLE_BYTE_LIMITS, id="partial-mark-then-letter"),
    pytest.param(b"\xef\xbb\xbe\n", TWO_BYTE_HEAD_LIMITS, id="two-byte-head"),
    pytest.param(
        b"\xef\xbb\xbe\xff\n",
        TWO_BYTE_HEAD_LIMITS,
        id="invalid-byte-beyond-a-two-byte-head",
    ),
]
COMPLETED_MARK_CASES = [
    pytest.param(
        BYTE_ORDER_MARK + b"\xc3\xa9",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        RecordCount.exact(1),
        id="whole-object-behind-the-mark",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"\xef\xbc\xa1",
        SINGLE_BYTE_LIMITS,
        (RangeRead(0, 1), RangeRead(1, 3)),
        RecordCount.unknown(),
        id="cut-letter-behind-the-mark",
    ),
    pytest.param(
        BYTE_ORDER_MARK + b"\xc3\xa9\xff",
        TWO_BYTE_HEAD_LIMITS,
        (RangeRead(0, 2), RangeRead(2, 3)),
        RecordCount.unknown(),
        id="invalid-byte-beyond-the-follow-up",
    ),
]


class TestFollowUpBytesThatDoNotCompleteTheMark:
    @pytest.mark.parametrize(("data", "limits"), NOT_A_MARK_CASES)
    def test_counts_by_the_original_head_alone(
        self, data: bytes, limits: InspectionLimits
    ) -> None:
        result = inspect_bytes(data, HEADERLESS, limits)

        assert result == InspectionResult(CONTRACT, RecordCount.unknown())

    @pytest.mark.parametrize(("data", "limits"), NOT_A_MARK_CASES)
    def test_reads_the_head_and_at_most_one_follow_up_within_the_mark_allowance(
        self, data: bytes, limits: InspectionLimits
    ) -> None:
        reads = reads_of_inspecting(data, HEADERLESS, limits)

        assert reads[0] == RangeRead(0, limits.text_head_bytes)
        assert len(reads) <= 2
        assert sum(read.length for read in reads) <= min(
            len(data), len(BYTE_ORDER_MARK) + limits.text_head_bytes
        )

    @pytest.mark.parametrize(
        ("data", "limits", "expected_reads", "expected_count"), COMPLETED_MARK_CASES
    )
    def test_keeps_the_follow_up_that_completes_the_mark(
        self,
        data: bytes,
        limits: InspectionLimits,
        expected_reads: tuple[RangeRead, ...],
        expected_count: RecordCount,
    ) -> None:
        source = source_of(data)

        result = inspector_for(HEADERLESS, limits).inspect(source)

        assert source.reads == expected_reads
        assert result == InspectionResult(CONTRACT, expected_count)


GZIP_WINDOW_HEAD_BYTES = 128
GZIP_WINDOW_LIMITS = InspectionLimits(
    text_head_bytes=GZIP_WINDOW_HEAD_BYTES, exact_count_max_bytes=1
)
GZIP_MEMBER_HEADER = compressed(b"")[:10]
INVALID_DEFLATE_BLOCK = b"\x07"
NOT_GZIP_TAIL = b"x" * 200
FULLWIDTH_LETTER_LINE = b"\xef\xbc\xa1\n"
PAST_THE_HEAD_LENGTHS = [
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 1, id="member-ends-one-byte-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 2, id="member-ends-two-bytes-past-the-head"),
    pytest.param(
        GZIP_WINDOW_HEAD_BYTES + 3, id="member-ends-three-bytes-past-the-head"
    ),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 4, id="member-ends-four-bytes-past-the-head"),
]
CORRUPT_BLOCK_LENGTHS = [
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 2, id="block-ends-two-bytes-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 3, id="block-ends-three-bytes-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 4, id="block-ends-four-bytes-past-the-head"),
]
INSIDE_THE_WINDOW_LENGTHS = [
    pytest.param(100, id="member-ends-inside-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES, id="member-ends-at-the-head"),
]
HEADER_PAST_THE_HEAD_LENGTHS = [
    pytest.param(GZIP_WINDOW_HEAD_BYTES, id="line-break-one-byte-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 1, id="line-break-two-bytes-past-the-head"),
    pytest.param(GZIP_WINDOW_HEAD_BYTES + 2, id="line-break-three-bytes-past-the-head"),
]


def corrupt_deflate_block_after(member_text: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    deflated = compressor.compress(member_text) + compressor.flush(zlib.Z_SYNC_FLUSH)

    return GZIP_MEMBER_HEADER + deflated + INVALID_DEFLATE_BLOCK + NOT_GZIP_TAIL


class TestGzipBytesBeyondTheWindowWithoutAMark:
    @pytest.mark.parametrize("text_length", PAST_THE_HEAD_LENGTHS)
    def test_ignores_trailing_garbage_beyond_the_head_window(
        self, text_length: int
    ) -> None:
        text = FULLWIDTH_LETTER_LINE.ljust(text_length, b"a")
        source = source_of(compressed(text) + NOT_GZIP_TAIL)

        result = inspector_for(HEADERLESS_GZIPPED, GZIP_WINDOW_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(CONTRACT, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", CORRUPT_BLOCK_LENGTHS)
    def test_ignores_a_corrupt_deflate_block_beyond_the_head_window(
        self, text_length: int
    ) -> None:
        text = FULLWIDTH_LETTER_LINE.ljust(text_length, b"a")
        source = source_of(corrupt_deflate_block_after(text))

        result = inspector_for(HEADERLESS_GZIPPED, GZIP_WINDOW_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(CONTRACT, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", INSIDE_THE_WINDOW_LENGTHS)
    def test_still_rejects_trailing_garbage_that_the_head_window_reaches(
        self, text_length: int
    ) -> None:
        text = FULLWIDTH_LETTER_LINE.ljust(text_length, b"a")

        with pytest.raises(InspectionError, match="not a valid gzip stream"):
            inspect_bytes(
                compressed(text) + NOT_GZIP_TAIL,
                HEADERLESS_GZIPPED,
                GZIP_WINDOW_LIMITS,
            )

    @pytest.mark.parametrize("header_length", HEADER_PAST_THE_HEAD_LENGTHS)
    def test_does_not_complete_a_header_with_a_line_break_beyond_the_head_window(
        self, header_length: int
    ) -> None:
        text = (b"c" * header_length + b"\n").ljust(200, b"1")
        source = source_of(compressed(text) + NOT_GZIP_TAIL)

        with pytest.raises(
            InspectionError,
            match=rf"no complete header within {GZIP_WINDOW_HEAD_BYTES} text head bytes",
        ):
            inspector_for(GZIPPED, GZIP_WINDOW_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)

    @pytest.mark.parametrize("text_length", [102, 103, 104])
    def test_cannot_count_a_whole_gzip_object_whose_text_runs_past_the_head(
        self, text_length: int
    ) -> None:
        source = source_of(compressed(padded_sku_text(text_length)))

        result = inspector_for(GZIPPED, MINIMAL_BUDGET).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)
        assert result == InspectionResult(SKU_SCHEMA, RecordCount.unknown())

    @pytest.mark.parametrize("text_length", [GZIP_WINDOW_HEAD_BYTES + 1, 400])
    def test_still_rejects_trailing_garbage_when_the_whole_object_is_read(
        self, text_length: int
    ) -> None:
        text = FULLWIDTH_LETTER_LINE.ljust(text_length, b"a")
        source = source_of(compressed(text) + NOT_GZIP_TAIL)
        limits = InspectionLimits(
            text_head_bytes=GZIP_WINDOW_HEAD_BYTES, exact_count_max_bytes=source.size
        )

        with pytest.raises(InspectionError, match="not a valid gzip stream"):
            inspector_for(HEADERLESS_GZIPPED, limits).inspect(source)

        assert source.reads == (RangeRead(0, source.size),)

    def test_still_gives_the_header_behind_a_real_mark_its_full_allowance(self) -> None:
        column = "c" * (GZIP_WINDOW_HEAD_BYTES - 1)
        text = BYTE_ORDER_MARK + (column + "\n").encode().ljust(200, b"1")
        source = source_of(compressed(text) + NOT_GZIP_TAIL)

        result = inspector_for(GZIPPED, GZIP_WINDOW_LIMITS).inspect(source)

        assert source.reads == (RangeRead(0, GZIP_WINDOW_HEAD_BYTES),)
        assert result == InspectionResult(
            expected_schema((column, "string")), RecordCount.unknown()
        )
