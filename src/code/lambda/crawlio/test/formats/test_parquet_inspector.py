import struct
from dataclasses import FrozenInstanceError, dataclass

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from crawlio.adapters.memory.byte_source import InMemoryByteSource, RangeRead
from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import InspectionLimits
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    HiveType,
    HiveTypeParser,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.identity import ETAG_GENERATION_PREFIX
from crawlio.domain.schema import Column, Schema
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import FileInspector, InspectionError, InspectionResult
from crawlio.formats.parquet import FooterDecoder, ParquetFooter, ParquetInspector
from crawlio.ports.byte_source import ObjectGenerationChanged
from hypothesis import given
from hypothesis import strategies as st

KEY = "lake/orders/part-0.parquet"
ETAG = "etag-first"
REPLACEMENT_ETAG = "etag-second"
FIRST_GENERATION = f"{ETAG_GENERATION_PREFIX}{ETAG}"
MAGIC = b"PAR1"
TRAILER_BYTES = 8
FILLER = b"data-page-bytes-" * 8
FOOTER = b"footer-bytes-0123456789"
SMALL_TAIL_BYTES = 16
DEFAULT_TAIL_BYTES = 65536
BULKY_FILLER = bytes(100_000)
LARGEST_FOOTER_IN_A_HUNDRED_BYTE_FILE = bytes(range(88))
DECODED_FOOTER = ParquetFooter(
    Schema((Column.of("order_id", "bigint"), Column.of("status", "string"))), 42
)


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def length_field(length: int) -> bytes:
    return struct.pack("<I", length)


def parquet_bytes(filler: bytes, footer: bytes) -> bytes:
    return MAGIC + filler + footer + length_field(len(footer)) + MAGIC


def parquet_bytes_declaring(footer_length: int, size: int) -> bytes:
    filler = bytes(size - len(MAGIC) - 4 - len(MAGIC))

    return MAGIC + filler + length_field(footer_length) + MAGIC


def source_of(data: bytes) -> InMemoryByteSource:
    return InMemoryByteSource(KEY, data, ETAG)


def inspector_for(decoder: FooterDecoder, tail_bytes: int) -> ParquetInspector:
    return ParquetInspector(decoder, InspectionLimits(parquet_tail_bytes=tail_bytes))


class RecordingFooterDecoder:
    def __init__(self, footer: ParquetFooter) -> None:
        self._footer = footer
        self.received: list[bytes] = []

    def decode(self, footer: bytes) -> ParquetFooter:
        self.received.append(footer)

        return self._footer


class FailingFooterDecoder:
    def __init__(self, error: InspectionError) -> None:
        self._error = error

    def decode(self, footer: bytes) -> ParquetFooter:
        raise self._error


class SourceOverwrittenAfterFirstRead(InMemoryByteSource):
    def read_range(self, offset: int, length: int) -> bytes:
        content = super().read_range(offset, length)
        self.overwrite(b"replacement", REPLACEMENT_ETAG)

        return content


class SourceFailingOnReadNumber(InMemoryByteSource):
    def __init__(self, data: bytes, failing_read_number: int, error: Exception) -> None:
        super().__init__(KEY, data, ETAG)
        self._failing_read_number = failing_read_number
        self._error = error

    def read_range(self, offset: int, length: int) -> bytes:
        if len(self.reads) + 1 == self._failing_read_number:
            raise self._error

        return super().read_range(offset, length)


@dataclass(frozen=True, slots=True)
class ParquetLayout:
    filler: bytes
    footer: bytes
    tail_bytes: int

    @property
    def data(self) -> bytes:
        return parquet_bytes(self.filler, self.footer)

    @property
    def footer_and_trailer_bytes(self) -> int:
        return len(self.footer) + TRAILER_BYTES


@st.composite
def parquet_layouts(draw: st.DrawFn) -> ParquetLayout:
    filler = draw(st.binary(max_size=200))
    footer = draw(st.binary(min_size=1, max_size=200))
    tail_bytes = draw(st.integers(min_value=TRAILER_BYTES, max_value=450))

    return ParquetLayout(filler, footer, tail_bytes)


def parquet_file_bytes(table: pa.Table, store_schema: bool = True) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, store_schema=store_schema)

    return bytes(sink.getvalue().to_pybytes())


def footer_length_of(data: bytes) -> int:
    return int.from_bytes(data[-TRAILER_BYTES : -len(MAGIC)], "little")


def integer_table(rows: int) -> pa.Table:
    return pa.table({"id": pa.array(range(rows), type=pa.int64())})


def wide_table(column_count: int) -> pa.Table:
    return pa.table(
        {
            f"column_{index:03d}": pa.array([1, 2, 3], type=pa.int32())
            for index in range(column_count)
        }
    )


INVENTORY_ARROW_SCHEMA = pa.schema(
    [
        ("sku", pa.string()),
        ("quantity", pa.int64()),
        ("details", pa.struct([("weight", pa.float64())])),
    ]
)
INVENTORY_SCHEMA = Schema(
    (
        Column.of("sku", "string"),
        Column.of("quantity", "bigint"),
        Column.of("details", "struct<weight:double>"),
    )
)
INVENTORY_ROWS = [{"sku": "a-1", "quantity": 3, "details": {"weight": 1.5}}]


def inventory_table(row_count: int) -> pa.Table:
    return pa.Table.from_pylist(
        INVENTORY_ROWS[:row_count], schema=INVENTORY_ARROW_SCHEMA
    )


COMPACT_I32 = 5
COMPACT_I64 = 6
COMPACT_BINARY = 8
COMPACT_LIST = 9
COMPACT_STRUCT = 12
COMPACT_STOP = b"\x00"
ROOT_ELEMENT_NAME = b"schema"
STRING_TYPE = PrimitiveType("string")
VOID_ARRAY = ArrayType(NULL_TYPE)


def zigzag_varint(number: int) -> bytes:
    remaining = (number << 1) ^ (number >> 63)
    groups: list[int] = []
    while remaining > 0x7F:
        groups.append((remaining & 0x7F) | 0x80)
        remaining >>= 7

    return bytes([*groups, remaining])


def compact_field(delta: int, field_type: int) -> bytes:
    return bytes([(delta << 4) | field_type])


def footer_without_columns(row_count: int) -> bytes:
    root_element = (
        compact_field(4, COMPACT_BINARY)
        + bytes([len(ROOT_ELEMENT_NAME)])
        + ROOT_ELEMENT_NAME
        + compact_field(1, COMPACT_I32)
        + zigzag_varint(0)
        + COMPACT_STOP
    )

    return (
        compact_field(1, COMPACT_I32)
        + zigzag_varint(1)
        + compact_field(1, COMPACT_LIST)
        + bytes([(1 << 4) | COMPACT_STRUCT])
        + root_element
        + compact_field(1, COMPACT_I64)
        + zigzag_varint(row_count)
        + compact_field(1, COMPACT_LIST)
        + bytes([COMPACT_STRUCT])
        + COMPACT_STOP
    )


def hive_struct(*fields: tuple[str, HiveType]) -> StructType:
    return StructType(tuple(StructField(name, hive_type) for name, hive_type in fields))


def nulls_table(columns: dict[str, pa.DataType], rows: int) -> pa.Table:
    return pa.table(
        {
            name: pa.array([None] * rows, type=arrow_type)
            for name, arrow_type in columns.items()
        }
    )


def inspect_table(table: pa.Table, store_schema: bool = True) -> InspectionResult:
    source = source_of(parquet_file_bytes(table, store_schema))

    return ParquetInspector(PyArrowFooterDecoder(), InspectionLimits()).inspect(source)


NULL_BACKED_EXTENSION = pa.opaque(pa.null(), "example", "probe")
INT64_BACKED_EXTENSION = pa.opaque(pa.int64(), "example", "probe")


def extension_array(extension_type: pa.DataType, rows: int) -> pa.Array:
    storage = pa.nulls(rows, type=extension_type.storage_type)

    return pa.ExtensionArray.from_storage(extension_type, storage)


BOTTOM_ONLY_COLUMNS = [
    pytest.param(pa.null(), NULL_TYPE, id="null"),
    pytest.param(
        pa.struct([("a", pa.null())]), hive_struct(("a", NULL_TYPE)), id="struct"
    ),
    pytest.param(
        pa.struct([("a", pa.null()), ("b", pa.null())]),
        hive_struct(("a", NULL_TYPE), ("b", NULL_TYPE)),
        id="struct-with-every-field-null",
    ),
    pytest.param(
        pa.struct([("inner", pa.struct([("a", pa.null())]))]),
        hive_struct(("inner", hive_struct(("a", NULL_TYPE)))),
        id="struct-of-struct",
    ),
    pytest.param(pa.list_(pa.null()), VOID_ARRAY, id="list"),
    pytest.param(pa.large_list(pa.null()), VOID_ARRAY, id="large-list"),
    pytest.param(
        pa.map_(pa.string(), pa.null()), MapType(STRING_TYPE, NULL_TYPE), id="map"
    ),
    pytest.param(
        pa.list_(pa.struct([("a", pa.null())])),
        ArrayType(hive_struct(("a", NULL_TYPE))),
        id="list-of-struct",
    ),
    pytest.param(
        pa.struct(
            [
                ("tags", pa.list_(pa.null())),
                ("attributes", pa.map_(pa.string(), pa.null())),
            ]
        ),
        hive_struct(
            ("tags", VOID_ARRAY), ("attributes", MapType(STRING_TYPE, NULL_TYPE))
        ),
        id="struct-of-list-and-map",
    ),
]


class TestParquetInspectorTailRead:
    def test_reads_only_the_tail_when_it_holds_the_whole_footer(self) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, 64).inspect(source)

        assert source.reads == (RangeRead(len(data) - 64, 64),)
        assert decoder.received == [FOOTER]

    def test_reads_the_whole_file_when_the_tail_limit_exceeds_its_size(self) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, 10 * len(data)).inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)
        assert decoder.received == [FOOTER]

    def test_reads_the_whole_file_when_the_tail_limit_equals_its_size(self) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, len(data)).inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)

    def test_default_limits_read_a_small_file_whole_in_one_read(self) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        ParquetInspector(decoder, InspectionLimits()).inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)
        assert decoder.received == [FOOTER]

    def test_needs_no_follow_up_when_the_tail_is_exactly_footer_and_trailer(
        self,
    ) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        needed = len(FOOTER) + TRAILER_BYTES
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, needed).inspect(source)

        assert source.reads == (RangeRead(len(data) - needed, needed),)
        assert decoder.received == [FOOTER]

    def test_reads_exactly_the_one_missing_byte_when_the_tail_is_one_short(
        self,
    ) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        needed = len(FOOTER) + TRAILER_BYTES
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, needed - 1).inspect(source)

        assert source.reads == (
            RangeRead(len(data) - (needed - 1), needed - 1),
            RangeRead(len(data) - needed, 1),
        )
        assert decoder.received == [FOOTER]

    def test_reads_the_rest_of_the_footer_when_the_tail_holds_only_the_trailer(
        self,
    ) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, TRAILER_BYTES).inspect(source)

        assert source.reads == (
            RangeRead(len(data) - TRAILER_BYTES, TRAILER_BYTES),
            RangeRead(len(data) - TRAILER_BYTES - len(FOOTER), len(FOOTER)),
        )
        assert decoder.received == [FOOTER]

    def test_follow_up_read_ends_where_the_tail_read_began(self) -> None:
        source = source_of(parquet_bytes(FILLER, FOOTER))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, SMALL_TAIL_BYTES).inspect(source)

        tail_read, follow_up_read = source.reads
        assert follow_up_read.offset + follow_up_read.length == tail_read.offset
        assert tail_read.length == SMALL_TAIL_BYTES

    def test_accepts_a_footer_that_directly_follows_the_leading_magic(self) -> None:
        data = parquet_bytes(b"", FOOTER)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, SMALL_TAIL_BYTES).inspect(source)

        assert source.reads == (
            RangeRead(len(data) - SMALL_TAIL_BYTES, SMALL_TAIL_BYTES),
            RangeRead(len(MAGIC), len(FOOTER) + TRAILER_BYTES - SMALL_TAIL_BYTES),
        )
        assert decoder.received == [FOOTER]

    def test_accepts_the_smallest_possible_file(self) -> None:
        data = parquet_bytes(b"", b"F")
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, TRAILER_BYTES).inspect(source)

        assert len(data) == 13
        assert source.reads == (RangeRead(5, 8), RangeRead(4, 1))
        assert decoder.received == [b"F"]


class TestParquetInspectorReadBudget:
    @given(parquet_layouts())
    def test_reads_each_byte_at_most_once_and_never_beyond_the_footer(
        self, layout: ParquetLayout
    ) -> None:
        source = source_of(layout.data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)
        needed = layout.footer_and_trailer_bytes
        tail_length = min(source.size, layout.tail_bytes)

        inspector_for(decoder, layout.tail_bytes).inspect(source)

        tail_read, *follow_up_reads = source.reads
        assert tail_read == RangeRead(source.size - tail_length, tail_length)
        assert source.bytes_read == max(tail_length, needed)
        if tail_length >= needed:
            assert follow_up_reads == []
        else:
            assert follow_up_reads == [
                RangeRead(source.size - needed, needed - tail_length)
            ]

    @given(parquet_layouts())
    def test_decoder_receives_exactly_the_footer_bytes(
        self, layout: ParquetLayout
    ) -> None:
        source = source_of(layout.data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        result = inspector_for(decoder, layout.tail_bytes).inspect(source)

        assert decoder.received == [layout.footer]
        assert all(type(footer) is bytes for footer in decoder.received)
        assert result == InspectionResult(
            DECODED_FOOTER.schema, RecordCount.exact(DECODED_FOOTER.row_count)
        )


class TestParquetInspectorResult:
    def test_reports_the_decoded_schema_with_an_exact_record_count(self) -> None:
        source = source_of(parquet_bytes(FILLER, FOOTER))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        result = inspector_for(decoder, 64).inspect(source)

        assert result.schema == DECODED_FOOTER.schema
        assert result.record_count == RecordCount.exact(42)

    @pytest.mark.parametrize("row_count", [0, 1, 10**12])
    def test_record_count_is_exact_for_any_decoded_row_count(
        self, row_count: int
    ) -> None:
        source = source_of(parquet_bytes(FILLER, FOOTER))
        decoder = RecordingFooterDecoder(
            ParquetFooter(DECODED_FOOTER.schema, row_count)
        )

        result = inspector_for(decoder, 64).inspect(source)

        assert result.record_count == RecordCount.exact(row_count)

    def test_can_be_used_wherever_a_file_inspector_is_expected(self) -> None:
        source = source_of(parquet_bytes(FILLER, FOOTER))
        inspector: FileInspector = inspector_for(
            RecordingFooterDecoder(DECODED_FOOTER), 64
        )

        result = inspector.inspect(source)

        assert result.schema.names == ("order_id", "status")


class TestParquetInspectorRejections:
    @pytest.mark.parametrize("size", [0, 1, 4, 8, 11])
    def test_rejects_a_file_too_small_without_reading_it(self, size: int) -> None:
        source = source_of(bytes(size))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="too small"):
            inspector_for(decoder, 64).inspect(source)

        assert source.reads == ()
        assert decoder.received == []

    def test_a_twelve_byte_file_is_not_too_small_but_has_no_room_for_a_footer(
        self,
    ) -> None:
        data = parquet_bytes(b"", b"")
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="corrupt footer length"):
            inspector_for(decoder, 64).inspect(source)

        assert len(data) == 12
        assert len(source.reads) == 1
        assert decoder.received == []

    @pytest.mark.parametrize(
        "trailing_magic", [b"PAR2", b"PARE", b"par1", b"\x00\x00\x00\x00"]
    )
    def test_rejects_a_file_that_does_not_end_with_the_magic(
        self, trailing_magic: bytes
    ) -> None:
        data = MAGIC + FILLER + FOOTER + length_field(len(FOOTER)) + trailing_magic
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="not a parquet file"):
            inspector_for(decoder, 64).inspect(source)

        assert len(source.reads) == 1
        assert decoder.received == []

    def test_reports_a_text_file_as_not_a_parquet_file_rather_than_a_bad_length(
        self,
    ) -> None:
        source = source_of(b"order_id,status\n" * 4)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="not a parquet file"):
            inspector_for(decoder, 64).inspect(source)

        assert decoder.received == []

    def test_rejects_a_footer_length_of_zero(self) -> None:
        source = source_of(parquet_bytes_declaring(footer_length=0, size=100))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="corrupt footer length"):
            inspector_for(decoder, 64).inspect(source)

        assert len(source.reads) == 1
        assert decoder.received == []

    @pytest.mark.parametrize(
        ("size", "footer_length"),
        [
            (13, 2),
            (100, 89),
            (100, 100),
            (100, 101),
            (100, 2**31),
            (100, 2**32 - 1),
        ],
    )
    def test_rejects_a_footer_length_that_does_not_fit_in_the_file(
        self, size: int, footer_length: int
    ) -> None:
        source = source_of(parquet_bytes_declaring(footer_length, size))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="corrupt footer length"):
            inspector_for(decoder, 64).inspect(source)

        assert len(source.reads) == 1
        assert decoder.received == []

    def test_rejects_an_oversized_footer_length_before_any_follow_up_read(
        self,
    ) -> None:
        source = source_of(parquet_bytes_declaring(footer_length=2000, size=1000))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError):
            inspector_for(decoder, 64).inspect(source)

        assert source.reads == (RangeRead(1000 - 64, 64),)

    def test_accepts_the_largest_footer_length_that_fits_in_the_file(self) -> None:
        footer = bytes(range(88))
        data = parquet_bytes(b"", footer)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, 64).inspect(source)

        assert len(data) == 100
        assert decoder.received == [footer]


class TestParquetInspectorErrorPropagation:
    def test_propagates_the_decoder_error_unchanged(self) -> None:
        error = InspectionError("cannot decode parquet footer: scrambled")
        source = source_of(parquet_bytes(FILLER, FOOTER))

        with pytest.raises(InspectionError) as raised:
            inspector_for(FailingFooterDecoder(error), 64).inspect(source)

        assert raised.value is error

    def test_propagates_a_generation_change_seen_by_the_tail_read(self) -> None:
        data = parquet_bytes(FILLER, FOOTER)
        source = source_of(data)
        source.overwrite(data, REPLACEMENT_ETAG)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(ObjectGenerationChanged) as raised:
            inspector_for(decoder, 64).inspect(source)

        assert raised.value.key == KEY
        assert raised.value.expected_generation == FIRST_GENERATION
        assert decoder.received == []

    def test_propagates_a_generation_change_seen_by_the_follow_up_read(self) -> None:
        source = SourceOverwrittenAfterFirstRead(
            KEY, parquet_bytes(FILLER, FOOTER), ETAG
        )
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(ObjectGenerationChanged) as raised:
            inspector_for(decoder, SMALL_TAIL_BYTES).inspect(source)

        assert raised.value.expected_generation == FIRST_GENERATION
        assert decoder.received == []


class TestParquetFooterAndInspectionResultValues:
    def test_footer_carries_schema_and_row_count(self) -> None:
        footer = ParquetFooter(DECODED_FOOTER.schema, 7)

        assert footer.schema == DECODED_FOOTER.schema
        assert footer.row_count == 7

    def test_footers_with_the_same_content_are_equal(self) -> None:
        assert ParquetFooter(DECODED_FOOTER.schema, 7) == ParquetFooter(
            DECODED_FOOTER.schema, 7
        )
        assert ParquetFooter(DECODED_FOOTER.schema, 7) != ParquetFooter(
            DECODED_FOOTER.schema, 8
        )

    def test_footer_cannot_be_modified(self) -> None:
        footer = ParquetFooter(DECODED_FOOTER.schema, 7)

        with pytest.raises(FrozenInstanceError):
            assign(footer, "row_count", 8)

    def test_result_carries_schema_and_record_count(self) -> None:
        result = InspectionResult(DECODED_FOOTER.schema, RecordCount.estimated(3))

        assert result.schema == DECODED_FOOTER.schema
        assert result.record_count == RecordCount.estimated(3)

    def test_results_with_the_same_content_are_equal(self) -> None:
        assert InspectionResult(
            DECODED_FOOTER.schema, RecordCount.exact(3)
        ) == InspectionResult(DECODED_FOOTER.schema, RecordCount.exact(3))
        assert InspectionResult(
            DECODED_FOOTER.schema, RecordCount.exact(3)
        ) != InspectionResult(DECODED_FOOTER.schema, RecordCount.unknown())

    def test_result_cannot_be_modified(self) -> None:
        result = InspectionResult(DECODED_FOOTER.schema, RecordCount.exact(3))

        with pytest.raises(FrozenInstanceError):
            assign(result, "record_count", RecordCount.exact(4))


class TestParquetInspectorWithPyArrow:
    def test_reads_a_single_tail_range_of_a_larger_file(self) -> None:
        data = parquet_file_bytes(integer_table(5000))
        source = source_of(data)
        inspector = inspector_for(PyArrowFooterDecoder(), 2048)

        result = inspector.inspect(source)

        assert source.reads == (RangeRead(len(data) - 2048, 2048),)
        assert result.schema == Schema((Column.of("id", "bigint"),))
        assert result.record_count == RecordCount.exact(5000)

    def test_reads_the_whole_file_in_one_read_when_the_tail_limit_exceeds_its_size(
        self,
    ) -> None:
        data = parquet_file_bytes(integer_table(10))
        source = source_of(data)
        inspector = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector.inspect(source)

        assert source.reads == (RangeRead(0, len(data)),)
        assert result.record_count == RecordCount.exact(10)

    @pytest.mark.parametrize("rows", [0, 1, 1000])
    def test_record_count_is_exactly_the_number_of_rows_written(
        self, rows: int
    ) -> None:
        source = source_of(parquet_file_bytes(integer_table(rows)))
        inspector = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector.inspect(source)

        assert result.record_count == RecordCount.exact(rows)

    def test_wide_schema_takes_two_reads_totalling_footer_plus_trailer(self) -> None:
        data = parquet_file_bytes(wide_table(300))
        source = source_of(data)
        inspector = inspector_for(PyArrowFooterDecoder(), 64)

        result = inspector.inspect(source)

        tail_read, follow_up_read = source.reads
        assert tail_read == RangeRead(len(data) - 64, 64)
        assert follow_up_read.offset + follow_up_read.length == tail_read.offset
        assert source.bytes_read == footer_length_of(data) + TRAILER_BYTES
        assert result.schema.names == tuple(
            f"column_{index:03d}" for index in range(300)
        )
        assert result.record_count == RecordCount.exact(3)

    def test_rejects_a_real_file_truncated_before_its_trailer(self) -> None:
        data = parquet_file_bytes(integer_table(100))
        source = source_of(data[:-20])

        with pytest.raises(InspectionError, match="not a parquet file"):
            inspector_for(PyArrowFooterDecoder(), 64).inspect(source)

    def test_rejects_a_real_file_whose_footer_was_overwritten_with_garbage(
        self,
    ) -> None:
        data = parquet_file_bytes(integer_table(100))
        footer_length = footer_length_of(data)
        garbled = data[: -TRAILER_BYTES - footer_length] + b"\xff" * footer_length
        source = source_of(garbled + data[-TRAILER_BYTES:])

        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            inspector_for(PyArrowFooterDecoder(), 64).inspect(source)


class TestParquetInspectorFooterLengthField:
    @pytest.mark.parametrize(
        ("footer_bytes", "read_count"),
        [
            pytest.param(255, 1, id="one-byte-length"),
            pytest.param(256, 1, id="two-byte-length"),
            pytest.param(65_528, 1, id="footer-and-trailer-exactly-fill-the-tail"),
            pytest.param(65_529, 2, id="one-byte-beyond-the-default-tail"),
            pytest.param(65_536, 2, id="three-byte-length"),
            pytest.param(70_000, 2, id="well-beyond-the-default-tail"),
        ],
    )
    def test_reads_footers_longer_than_a_single_byte_length_with_default_limits(
        self, footer_bytes: int, read_count: int
    ) -> None:
        footer = bytes(index % 251 for index in range(footer_bytes))
        source = source_of(parquet_bytes(BULKY_FILLER, footer))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        ParquetInspector(decoder, InspectionLimits()).inspect(source)

        assert decoder.received == [footer]
        assert len(source.reads) == read_count
        assert source.bytes_read == max(
            DEFAULT_TAIL_BYTES, footer_bytes + TRAILER_BYTES
        )

    @pytest.mark.parametrize("tail_bytes", [TRAILER_BYTES, 64])
    @pytest.mark.parametrize(
        "footer",
        [
            pytest.param(b"x" + length_field(1) + MAGIC, id="ends-like-a-trailer"),
            pytest.param(MAGIC + b"rest", id="starts-with-the-magic"),
            pytest.param(MAGIC * 4, id="nothing-but-magic"),
        ],
    )
    def test_trusts_only_the_last_trailer_when_the_footer_looks_like_one(
        self, footer: bytes, tail_bytes: int
    ) -> None:
        source = source_of(parquet_bytes(FILLER, footer))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, tail_bytes).inspect(source)

        assert decoder.received == [footer]

    @pytest.mark.parametrize("footer_length", [1, TRAILER_BYTES, 255, 2**32 - 1])
    def test_rejects_any_footer_length_in_a_twelve_byte_file(
        self, footer_length: int
    ) -> None:
        source = source_of(parquet_bytes_declaring(footer_length, 12))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(InspectionError, match="corrupt footer length"):
            inspector_for(decoder, 64).inspect(source)

        assert source.reads == (RangeRead(0, 12),)
        assert decoder.received == []

    @pytest.mark.parametrize(
        ("tail_bytes", "expected_reads"),
        [
            pytest.param(
                TRAILER_BYTES,
                (RangeRead(92, 8), RangeRead(4, 88)),
                id="smallest-tail",
            ),
            pytest.param(95, (RangeRead(5, 95), RangeRead(4, 1)), id="one-byte-short"),
            pytest.param(96, (RangeRead(4, 96),), id="exactly-footer-and-trailer"),
            pytest.param(100, (RangeRead(0, 100),), id="exactly-the-file"),
            pytest.param(10**6, (RangeRead(0, 100),), id="far-more-than-the-file"),
        ],
    )
    def test_reads_a_file_that_is_only_footer_between_the_magics(
        self, tail_bytes: int, expected_reads: tuple[RangeRead, ...]
    ) -> None:
        data = parquet_bytes(b"", LARGEST_FOOTER_IN_A_HUNDRED_BYTE_FILE)
        source = source_of(data)
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        inspector_for(decoder, tail_bytes).inspect(source)

        assert len(data) == 100
        assert source.reads == expected_reads
        assert decoder.received == [LARGEST_FOOTER_IN_A_HUNDRED_BYTE_FILE]


class TestParquetInspectorReuse:
    def test_inspects_independent_sources_with_one_inspector(self) -> None:
        other_footer = b"another-footer"
        first = source_of(parquet_bytes(FILLER, FOOTER))
        second = source_of(parquet_bytes(b"", other_footer))
        decoder = RecordingFooterDecoder(DECODED_FOOTER)
        inspector = inspector_for(decoder, SMALL_TAIL_BYTES)

        inspector.inspect(first)
        inspector.inspect(second)

        assert decoder.received == [FOOTER, other_footer]
        assert len(first.reads) == 2
        assert second.reads == (RangeRead(10, 16), RangeRead(4, 6))


class TestParquetInspectorSourceFailures:
    @pytest.mark.parametrize("failing_read_number", [1, 2])
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                ObjectGenerationChanged(KEY, FIRST_GENERATION), id="generation-changed"
            ),
            pytest.param(ConnectionError("connection reset"), id="connection-reset"),
        ],
    )
    def test_propagates_the_very_same_error_from_either_read(
        self, failing_read_number: int, error: Exception
    ) -> None:
        source = SourceFailingOnReadNumber(
            parquet_bytes(FILLER, FOOTER), failing_read_number, error
        )
        decoder = RecordingFooterDecoder(DECODED_FOOTER)

        with pytest.raises(type(error)) as raised:
            inspector_for(decoder, SMALL_TAIL_BYTES).inspect(source)

        assert raised.value is error
        assert decoder.received == []

    def test_stops_reading_after_a_generation_change_on_the_follow_up_read(
        self,
    ) -> None:
        source = SourceOverwrittenAfterFirstRead(
            KEY, parquet_bytes(FILLER, FOOTER), ETAG
        )

        with pytest.raises(ObjectGenerationChanged) as raised:
            inspector_for(RecordingFooterDecoder(DECODED_FOOTER), 16).inspect(source)

        assert raised.value.key == KEY
        assert len(source.reads) == 1


class TestParquetInspectorWithPyArrowFiles:
    def test_reads_a_footer_larger_than_the_default_tail_in_two_reads(self) -> None:
        data = parquet_file_bytes(wide_table(1000))
        source = source_of(data)
        inspector = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector.inspect(source)

        tail_read, follow_up_read = source.reads
        assert tail_read == RangeRead(
            len(data) - DEFAULT_TAIL_BYTES, DEFAULT_TAIL_BYTES
        )
        assert follow_up_read.offset + follow_up_read.length == tail_read.offset
        assert source.bytes_read == footer_length_of(data) + TRAILER_BYTES
        assert result.schema.names == tuple(
            f"column_{index:03d}" for index in range(1000)
        )

    @pytest.mark.parametrize(
        ("shortfall_bytes", "read_count"),
        [pytest.param(0, 1, id="exact"), pytest.param(1, 2, id="one-byte-short")],
    )
    def test_decodes_a_real_footer_at_the_tail_boundary(
        self, shortfall_bytes: int, read_count: int
    ) -> None:
        data = parquet_file_bytes(wide_table(30))
        source = source_of(data)
        tail_bytes = footer_length_of(data) + TRAILER_BYTES - shortfall_bytes
        inspector = inspector_for(PyArrowFooterDecoder(), tail_bytes)

        result = inspector.inspect(source)

        assert len(source.reads) == read_count
        assert result.record_count == RecordCount.exact(3)

    @given(st.integers(min_value=TRAILER_BYTES, max_value=20_000))
    def test_the_tail_limit_never_changes_the_result(self, tail_bytes: int) -> None:
        data = parquet_file_bytes(wide_table(30))
        baseline = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector_for(PyArrowFooterDecoder(), tail_bytes).inspect(
            source_of(data)
        )

        assert result == baseline.inspect(source_of(data))

    @pytest.mark.parametrize("length_error", [-100, -1, 1, 100])
    def test_rejects_a_real_file_whose_footer_length_is_off(
        self, length_error: int
    ) -> None:
        data = parquet_file_bytes(integer_table(100))
        declared_length = footer_length_of(data) + length_error
        off_by = data[:-TRAILER_BYTES] + length_field(declared_length) + MAGIC
        source = source_of(off_by)

        with pytest.raises(InspectionError):
            inspector_for(PyArrowFooterDecoder(), 64).inspect(source)

    def test_rejects_nested_field_names_hive_cannot_represent(self) -> None:
        arrow_type = pa.struct([("user agent", pa.string())])
        table = pa.schema([("payload", arrow_type)]).empty_table()
        source = source_of(parquet_file_bytes(table))

        with pytest.raises(InspectionError, match="payload"):
            ParquetInspector(PyArrowFooterDecoder(), InspectionLimits()).inspect(source)


class TestParquetInspectorWithMinimalExactCountBudget:
    def test_counts_rows_exactly_from_the_footer_whatever_the_exact_count_budget(
        self,
    ) -> None:
        data = parquet_file_bytes(integer_table(25))
        minimal_budget = InspectionLimits(exact_count_max_bytes=1)
        baseline = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = ParquetInspector(PyArrowFooterDecoder(), minimal_budget).inspect(
            source_of(data)
        )

        assert result == baseline.inspect(source_of(data))
        assert result.record_count == RecordCount.exact(25)


class TestTypedParquetColumnsAreNeverEmpty:
    @pytest.mark.parametrize("row_count", [0, 1])
    def test_keeps_the_typed_schema_and_the_footer_count(self, row_count: int) -> None:
        source = source_of(parquet_file_bytes(inventory_table(row_count)))
        inspector = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector.inspect(source)

        assert result == InspectionResult(
            INVENTORY_SCHEMA, RecordCount.exact(row_count)
        )
        assert not result.is_empty

    @pytest.mark.parametrize("row_count", [0, 3])
    def test_a_typed_column_holding_only_null_values_is_not_bottom_typed(
        self, row_count: int
    ) -> None:
        result = inspect_table(nulls_table({"id": pa.int64()}, row_count))

        assert not result.is_empty
        assert result.schema == Schema((Column.of("id", "bigint"),))
        assert result.record_count == RecordCount.exact(row_count)


class TestParquetInspectorZeroColumnFiles:
    def test_reports_a_file_without_columns_as_empty_evidence(self) -> None:
        result = inspect_table(pa.schema([]).empty_table())

        assert result == InspectionResult.empty(RecordCount.exact(0))
        assert result.is_empty

    @pytest.mark.parametrize("row_count", [0, 1, 7, 2**40])
    def test_keeps_the_row_count_the_footer_states(self, row_count: int) -> None:
        source = source_of(parquet_bytes(FILLER, footer_without_columns(row_count)))
        inspector = ParquetInspector(PyArrowFooterDecoder(), InspectionLimits())

        result = inspector.inspect(source)

        assert result == InspectionResult.empty(RecordCount.exact(row_count))
        assert result.is_empty

    def test_rejects_a_file_without_columns_whose_footer_is_garbage(self) -> None:
        data = parquet_file_bytes(pa.schema([]).empty_table())
        footer_length = footer_length_of(data)
        garbled = data[: -TRAILER_BYTES - footer_length] + b"\xff" * footer_length
        source = source_of(garbled + data[-TRAILER_BYTES:])

        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            ParquetInspector(PyArrowFooterDecoder(), InspectionLimits()).inspect(source)

    def test_rejects_a_file_without_columns_truncated_before_its_trailer(self) -> None:
        data = parquet_file_bytes(pa.schema([]).empty_table())
        source = source_of(data[:-20])

        with pytest.raises(InspectionError, match="not a parquet file"):
            ParquetInspector(PyArrowFooterDecoder(), InspectionLimits()).inspect(source)


class TestParquetInspectorBottomTypedColumns:
    @pytest.mark.parametrize("row_count", [0, 3])
    @pytest.mark.parametrize(("arrow_type", "hive_type"), BOTTOM_ONLY_COLUMNS)
    def test_a_file_whose_only_column_is_bottom_typed_is_empty_evidence(
        self, arrow_type: pa.DataType, hive_type: HiveType, row_count: int
    ) -> None:
        result = inspect_table(nulls_table({"mystery": arrow_type}, row_count))

        assert result.is_empty
        assert result.schema == Schema((Column("mystery", hive_type),))
        assert result.record_count == RecordCount.exact(row_count)

    @pytest.mark.parametrize("row_count", [0, 3])
    def test_a_file_with_several_bottom_typed_columns_keeps_them_all(
        self, row_count: int
    ) -> None:
        columns = {"mystery": pa.null(), "unknown_flag": pa.null()}

        result = inspect_table(nulls_table(columns, row_count))

        assert result.is_empty
        assert result.schema == Schema(
            (Column("mystery", NULL_TYPE), Column("unknown_flag", NULL_TYPE))
        )
        assert result.record_count == RecordCount.exact(row_count)

    @pytest.mark.parametrize("row_count", [0, 3])
    def test_a_file_mixing_bottom_typed_and_typed_columns_is_not_empty(
        self, row_count: int
    ) -> None:
        columns = {"id": pa.int64(), "mystery": pa.null()}

        result = inspect_table(nulls_table(columns, row_count))

        assert not result.is_empty
        assert result.schema == Schema(
            (Column.of("id", "bigint"), Column("mystery", NULL_TYPE))
        )
        assert result.record_count == RecordCount.exact(row_count)

    def test_renders_the_bottom_typed_columns_as_void(self) -> None:
        columns = {"id": pa.int64(), "mystery": pa.null(), "tags": pa.list_(pa.null())}

        result = inspect_table(nulls_table(columns, 2))

        assert result.schema.canonical() == (
            '[["id","bigint"],["mystery","void"],["tags","array<void>"]]'
        )

    def test_keeps_bottom_typed_columns_in_file_order(self) -> None:
        columns = {"first": pa.null(), "id": pa.int64(), "last": pa.null()}

        result = inspect_table(nulls_table(columns, 1))

        assert result.schema.names == ("first", "id", "last")
        assert result.schema.typed() == Schema((Column.of("id", "bigint"),))

    def test_a_struct_mixing_bottom_typed_and_typed_fields_is_not_empty(self) -> None:
        arrow_type = pa.struct([("a", pa.null()), ("b", pa.int32())])

        result = inspect_table(nulls_table({"payload": arrow_type}, 2))

        assert not result.is_empty
        assert result.schema == Schema(
            (
                Column(
                    "payload",
                    hive_struct(("a", NULL_TYPE), ("b", PrimitiveType("int"))),
                ),
            )
        )
        assert result.schema.typed() == Schema((Column.of("payload", "struct<b:int>"),))


class TestParquetInspectorRepresentabilityOfTheObservedType:
    def test_rejects_an_unsupported_decimal_beside_a_bottom_typed_column(self) -> None:
        arrow_schema = pa.schema(
            [("mystery", pa.null()), ("price", pa.decimal256(40, 2))]
        )

        with pytest.raises(InspectionError, match="price"):
            inspect_table(arrow_schema.empty_table())

    def test_rejects_a_field_name_hive_cannot_represent_beside_a_bottom_typed_field(
        self,
    ) -> None:
        arrow_type = pa.struct([("nothing", pa.null()), ("user agent", pa.string())])

        with pytest.raises(InspectionError, match=r"payload.*cannot represent"):
            inspect_table(nulls_table({"payload": arrow_type}, 1))

    def test_rejects_a_bottom_typed_field_name_hive_cannot_represent_beside_a_typed_field(
        self,
    ) -> None:
        arrow_type = pa.struct([("x-y", pa.null()), ("kept", pa.int64())])

        with pytest.raises(InspectionError, match=r"payload.*cannot represent"):
            inspect_table(nulls_table({"payload": arrow_type}, 1))

    def test_reports_the_full_observed_type_in_the_rejection(self) -> None:
        arrow_type = pa.struct([("x-y", pa.null()), ("kept", pa.int64())])

        with pytest.raises(InspectionError) as rejection:
            inspect_table(nulls_table({"payload": arrow_type}, 1))

        assert str(rejection.value) == (
            "column 'payload' has a type Hive cannot represent: "
            "struct<x-y:void,kept:bigint>"
        )

    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(
                pa.struct([("user agent", pa.null()), ("a:b", pa.null())]),
                id="struct",
            ),
            pytest.param(
                pa.list_(pa.struct([("user agent", pa.null())])), id="list-of-struct"
            ),
            pytest.param(
                pa.map_(pa.string(), pa.struct([("a:b", pa.null())])),
                id="map-value-struct",
            ),
        ],
    )
    def test_rejects_a_column_whose_only_fields_are_bottom_typed_with_bad_names(
        self, arrow_type: pa.DataType
    ) -> None:
        with pytest.raises(InspectionError, match=r"payload.*cannot represent"):
            inspect_table(nulls_table({"payload": arrow_type}, 1))

    def test_a_struct_whose_only_fields_are_bottom_typed_with_representable_names_is_empty(
        self,
    ) -> None:
        arrow_type = pa.struct([("user_agent", pa.null()), ("a", pa.null())])

        result = inspect_table(nulls_table({"payload": arrow_type}, 1))

        assert result.is_empty
        assert result.schema == Schema(
            (
                Column(
                    "payload",
                    hive_struct(("user_agent", NULL_TYPE), ("a", NULL_TYPE)),
                ),
            )
        )

    @pytest.mark.parametrize(
        ("arrow_type", "_hive_type"),
        [
            *BOTTOM_ONLY_COLUMNS,
            pytest.param(
                pa.struct([("a", pa.null()), ("b", pa.int32())]),
                hive_struct(("a", NULL_TYPE), ("b", PrimitiveType("int"))),
                id="struct-mixing-bottom-and-typed-fields",
            ),
        ],
    )
    def test_every_inspected_column_type_parses_back_to_itself_as_evidence(
        self, arrow_type: pa.DataType, _hive_type: HiveType
    ) -> None:
        result = inspect_table(nulls_table({"payload": arrow_type}, 1))

        column_types = [column.type for column in result.schema.columns]
        assert column_types
        assert [
            HiveTypeParser().parse_evidence(t.render()) for t in column_types
        ] == column_types


class TestParquetInspectorNullBackedExtensionColumns:
    @pytest.mark.parametrize("store_schema", [True, False])
    @pytest.mark.parametrize("row_count", [0, 3])
    def test_a_file_whose_only_column_is_an_extension_over_the_null_type_is_empty_evidence(
        self, row_count: int, store_schema: bool
    ) -> None:
        table = pa.table({"x": extension_array(NULL_BACKED_EXTENSION, row_count)})

        result = inspect_table(table, store_schema)

        assert result.is_empty
        assert result.schema == Schema((Column("x", NULL_TYPE),))
        assert result.record_count == RecordCount.exact(row_count)

    @pytest.mark.parametrize("store_schema", [True, False])
    @pytest.mark.parametrize("row_count", [0, 3])
    def test_a_file_mixing_an_extension_over_the_null_type_with_a_typed_column_is_not_empty(
        self, row_count: int, store_schema: bool
    ) -> None:
        table = pa.table(
            {
                "id": pa.array(range(row_count), type=pa.int64()),
                "x": extension_array(NULL_BACKED_EXTENSION, row_count),
            }
        )

        result = inspect_table(table, store_schema)

        assert not result.is_empty
        assert result.schema == Schema(
            (Column.of("id", "bigint"), Column("x", NULL_TYPE))
        )
        assert result.record_count == RecordCount.exact(row_count)

    def test_rejects_a_file_with_an_extension_over_another_storage_type(self) -> None:
        table = pa.table(
            {
                "x": extension_array(NULL_BACKED_EXTENSION, 2),
                "clock": extension_array(INT64_BACKED_EXTENSION, 2),
            }
        )

        with pytest.raises(InspectionError, match=r"unsupported arrow type extension<"):
            inspect_table(table)
