from collections.abc import Callable
from contextlib import suppress

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    DecimalType,
    HiveType,
    HiveTypeError,
    HiveTypeParser,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema
from crawlio.formats.arrow_footer import ArrowTypeMapper, PyArrowFooterDecoder
from crawlio.formats.inspection import InspectionError
from crawlio.formats.parquet import FooterDecoder, ParquetFooter
from hypothesis import given
from hypothesis import strategies as st

COLUMN_NAME = "value"
TRAILER_BYTES = 8
MAGIC_BYTES = 4
DECODER = PyArrowFooterDecoder()
COMPACT_I32 = 5
COMPACT_I64 = 6
COMPACT_BINARY = 8
COMPACT_LIST = 9
COMPACT_STRUCT = 12
COMPACT_STOP = b"\x00"
OPTIONAL_REPETITION = 1
INT32_PHYSICAL_TYPE = 1
ARROW_SCHEMA_BASE64_PREFIX = b"/////"
NOT_BASE64 = b"!!!!!"
INVALID_UTF8 = b"\xff\xfe\xfd\xfc"
VALID_FOUR_LETTER_NAME = b"abcd"
PARSER = HiveTypeParser()
FIELD_NAME_ALPHABET = "ab_$1 :,<>-.é"
FIELD_NAMES = st.one_of(
    st.text(alphabet=FIELD_NAME_ALPHABET, max_size=4), st.text(max_size=3)
)
STRUCT_FIELD_NAMES = st.lists(FIELD_NAMES, min_size=1, max_size=4, unique_by=str.lower)
BOTTOM_FLAGGED_FIELDS = st.lists(
    st.tuples(FIELD_NAMES, st.booleans()),
    min_size=1,
    max_size=4,
    unique_by=lambda field: field[0].lower(),
)
ARROW_LEAF_TYPES = st.sampled_from(
    [
        pa.null(),
        pa.int32(),
        pa.string(),
        pa.uint64(),
        pa.decimal128(10, 2),
        pa.decimal256(40, 2),
    ]
)
ARROW_TYPES_WITH_BOTTOMS = st.recursive(
    ARROW_LEAF_TYPES,
    lambda inner: st.one_of(
        inner.map(pa.list_),
        inner.map(lambda item: pa.map_(pa.string(), item)),
        st.lists(
            st.tuples(FIELD_NAMES, inner),
            min_size=1,
            max_size=3,
            unique_by=lambda field: field[0].lower(),
        ).map(pa.struct),
    ),
    max_leaves=6,
)


def footer_bytes_of(
    table: pa.Table, row_group_size: int | None = None, store_schema: bool = True
) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(
        table, sink, row_group_size=row_group_size, store_schema=store_schema
    )
    data = bytes(sink.getvalue().to_pybytes())
    footer_length = int.from_bytes(data[-TRAILER_BYTES:-MAGIC_BYTES], "little")

    return data[-TRAILER_BYTES - footer_length : -TRAILER_BYTES]


def table_with_column(name: str, arrow_type: pa.DataType) -> pa.Table:
    return pa.schema([pa.field(name, arrow_type)]).empty_table()


def table_with_columns(fields: list[tuple[str, pa.DataType]]) -> pa.Table:
    return pa.schema(fields).empty_table()


def decode(table: pa.Table) -> ParquetFooter:
    return DECODER.decode(footer_bytes_of(table))


def decoded_schema_of(arrow_type: pa.DataType) -> Schema:
    return decode(table_with_column(COLUMN_NAME, arrow_type)).schema


def rejection_message(table: pa.Table) -> str:
    with pytest.raises(InspectionError) as raised:
        decode(table)

    return str(raised.value)


def integer_table(rows: int) -> pa.Table:
    return pa.table({"id": pa.array(range(rows), type=pa.int64())})


def compact_varint(number: int) -> bytes:
    groups: list[int] = []
    while number > 0x7F:
        groups.append((number & 0x7F) | 0x80)
        number >>= 7

    return bytes([*groups, number])


def compact_zigzag(number: int) -> int:
    return (number << 1) ^ (number >> 63)


def compact_field_header(delta: int, field_type: int) -> bytes:
    return bytes([(delta << 4) | field_type])


def compact_i32_field(delta: int, number: int) -> bytes:
    return compact_field_header(delta, COMPACT_I32) + compact_varint(
        compact_zigzag(number)
    )


def compact_i64_field(delta: int, number: int) -> bytes:
    return compact_field_header(delta, COMPACT_I64) + compact_varint(
        compact_zigzag(number)
    )


def compact_binary_field(delta: int, content: bytes) -> bytes:
    return (
        compact_field_header(delta, COMPACT_BINARY)
        + compact_varint(len(content))
        + content
    )


def compact_struct_list_field(delta: int, elements: list[bytes]) -> bytes:
    return (
        compact_field_header(delta, COMPACT_LIST)
        + bytes([(len(elements) << 4) | COMPACT_STRUCT])
        + b"".join(elements)
    )


def footer_with_zero_field_struct(column_name: str) -> bytes:
    root = compact_binary_field(4, b"schema") + compact_i32_field(1, 1) + COMPACT_STOP
    column = (
        compact_i32_field(3, OPTIONAL_REPETITION)
        + compact_binary_field(1, column_name.encode())
        + compact_i32_field(1, 0)
        + COMPACT_STOP
    )

    return (
        compact_i32_field(1, 1)
        + compact_struct_list_field(1, [root, column])
        + compact_i64_field(1, 0)
        + compact_struct_list_field(1, [])
        + COMPACT_STOP
    )


def footer_with_int_column_and_row_count(row_count: int) -> bytes:
    root = compact_binary_field(4, b"schema") + compact_i32_field(1, 1) + COMPACT_STOP
    column = (
        compact_i32_field(1, INT32_PHYSICAL_TYPE)
        + compact_i32_field(2, OPTIONAL_REPETITION)
        + compact_binary_field(1, COLUMN_NAME.encode())
        + COMPACT_STOP
    )

    return (
        compact_i32_field(1, 1)
        + compact_struct_list_field(1, [root, column])
        + compact_i64_field(1, row_count)
        + compact_struct_list_field(1, [])
        + COMPACT_STOP
    )


def footer_with_no_columns_and_row_count(row_count: int) -> bytes:
    root = compact_binary_field(4, b"schema") + compact_i32_field(1, 0) + COMPACT_STOP

    return (
        compact_i32_field(1, 1)
        + compact_struct_list_field(1, [root])
        + compact_i64_field(1, row_count)
        + compact_struct_list_field(1, [])
        + COMPACT_STOP
    )


def struct_of_integers(names: list[str]) -> StructType:
    return StructType(tuple(StructField(name, PrimitiveType("int")) for name in names))


def arrow_struct_of_integers(names: list[str]) -> pa.DataType:
    return pa.struct([(name, pa.int32()) for name in names])


def hive_text_parses_back_to(struct: StructType) -> bool:
    try:
        return PARSER.parse(struct.render()) == struct
    except HiveTypeError:
        return False


def evidence_text_parses_back_to(struct: StructType) -> bool:
    try:
        return PARSER.parse_evidence(struct.render()) == struct
    except HiveTypeError:
        return False


def hive_struct_of_flagged(fields: list[tuple[str, bool]]) -> StructType:
    return StructType(
        tuple(
            StructField(name, NULL_TYPE if is_bottom else PrimitiveType("int"))
            for name, is_bottom in fields
        )
    )


def arrow_struct_of_flagged(fields: list[tuple[str, bool]]) -> pa.DataType:
    return pa.struct(
        [(name, pa.null() if is_bottom else pa.int32()) for name, is_bottom in fields]
    )


def accepted_column_types(arrow_type: pa.DataType) -> list[HiveType]:
    try:
        schema = decoded_schema_of(arrow_type)
    except InspectionError:
        return []

    return [column.type for column in schema.columns]


def rich_table() -> pa.Table:
    return table_with_columns(
        [
            ("OrderId", pa.int64()),
            ("price", pa.decimal128(10, 2)),
            ("units", pa.uint64()),
            (
                "payload",
                pa.struct(
                    [
                        ("userId", pa.int32()),
                        ("tags", pa.list_(pa.string())),
                        ("attributes", pa.map_(pa.string(), pa.int64())),
                    ]
                ),
            ),
            ("seenAt", pa.timestamp("ns", tz="UTC")),
            ("checksum", pa.binary(5)),
            ("day", pa.date32()),
        ]
    )


SCALAR_MAPPINGS = [
    pytest.param(pa.int8(), "tinyint", id="int8"),
    pytest.param(pa.int16(), "smallint", id="int16"),
    pytest.param(pa.int32(), "int", id="int32"),
    pytest.param(pa.int64(), "bigint", id="int64"),
    pytest.param(pa.uint8(), "smallint", id="uint8"),
    pytest.param(pa.uint16(), "int", id="uint16"),
    pytest.param(pa.uint32(), "bigint", id="uint32"),
    pytest.param(pa.uint64(), "decimal(20,0)", id="uint64"),
    pytest.param(pa.float16(), "float", id="float16"),
    pytest.param(pa.float32(), "float", id="float32"),
    pytest.param(pa.float64(), "double", id="float64"),
    pytest.param(pa.bool_(), "boolean", id="bool"),
    pytest.param(pa.string(), "string", id="string"),
    pytest.param(pa.large_string(), "string", id="large-string"),
    pytest.param(pa.string_view(), "string", id="string-view"),
    pytest.param(pa.binary(), "binary", id="binary"),
    pytest.param(pa.large_binary(), "binary", id="large-binary"),
    pytest.param(pa.binary_view(), "binary", id="binary-view"),
    pytest.param(pa.binary(5), "binary", id="fixed-size-binary"),
    pytest.param(pa.date32(), "date", id="date32"),
    pytest.param(pa.date64(), "date", id="date64"),
    pytest.param(pa.timestamp("s"), "timestamp", id="timestamp-seconds"),
    pytest.param(pa.timestamp("ms"), "timestamp", id="timestamp-milliseconds"),
    pytest.param(pa.timestamp("us"), "timestamp", id="timestamp-microseconds"),
    pytest.param(pa.timestamp("ns"), "timestamp", id="timestamp-nanoseconds"),
    pytest.param(pa.timestamp("us", tz="UTC"), "timestamp", id="timestamp-utc"),
    pytest.param(
        pa.timestamp("ns", tz="America/New_York"),
        "timestamp",
        id="timestamp-named-zone",
    ),
    pytest.param(pa.decimal128(10, 2), "decimal(10,2)", id="decimal128"),
    pytest.param(pa.decimal128(38, 10), "decimal(38,10)", id="decimal128-widest"),
    pytest.param(pa.decimal128(1, 0), "decimal(1,0)", id="decimal128-narrowest"),
    pytest.param(pa.decimal256(20, 2), "decimal(20,2)", id="decimal256"),
    pytest.param(pa.decimal256(38, 0), "decimal(38,0)", id="decimal256-widest"),
    pytest.param(pa.decimal32(5, 2), "decimal(5,2)", id="decimal32"),
    pytest.param(pa.decimal64(12, 2), "decimal(12,2)", id="decimal64"),
    pytest.param(pa.dictionary(pa.int32(), pa.string()), "string", id="dict-string"),
    pytest.param(pa.dictionary(pa.int16(), pa.binary()), "binary", id="dict-binary"),
    pytest.param(
        pa.dictionary(pa.int32(), pa.large_string()), "string", id="dict-large-string"
    ),
    pytest.param(
        pa.decimal128(38, 38), "decimal(38,38)", id="decimal128-scale-equals-precision"
    ),
    pytest.param(
        pa.decimal256(38, 38), "decimal(38,38)", id="decimal256-scale-equals-precision"
    ),
    pytest.param(pa.decimal128(18, 0), "decimal(18,0)", id="decimal128-no-scale"),
    pytest.param(pa.dictionary(pa.int32(), pa.int64()), "bigint", id="dict-bigint"),
    pytest.param(
        pa.timestamp("ms", tz="+05:30"), "timestamp", id="timestamp-fixed-offset"
    ),
]

NESTED_MAPPINGS = [
    pytest.param(pa.list_(pa.int32()), "array<int>", id="list"),
    pytest.param(pa.large_list(pa.string()), "array<string>", id="large-list"),
    pytest.param(pa.list_(pa.int64(), 3), "array<bigint>", id="fixed-size-list"),
    pytest.param(pa.list_view(pa.float64()), "array<double>", id="list-view"),
    pytest.param(
        pa.large_list_view(pa.bool_()), "array<boolean>", id="large-list-view"
    ),
    pytest.param(
        pa.list_(pa.list_(pa.int32())), "array<array<int>>", id="list-of-list"
    ),
    pytest.param(pa.list_(pa.uint64()), "array<decimal(20,0)>", id="list-of-uint64"),
    pytest.param(
        pa.list_(pa.dictionary(pa.int32(), pa.string())),
        "array<string>",
        id="list-of-dictionary",
    ),
    pytest.param(pa.map_(pa.string(), pa.int64()), "map<string,bigint>", id="map"),
    pytest.param(
        pa.map_(pa.int32(), pa.list_(pa.string())),
        "map<int,array<string>>",
        id="map-of-list",
    ),
    pytest.param(
        pa.list_(pa.map_(pa.string(), pa.int32())),
        "array<map<string,int>>",
        id="list-of-map",
    ),
    pytest.param(
        pa.map_(pa.int32(), pa.struct([("x", pa.int32())])),
        "map<int,struct<x:int>>",
        id="map-of-struct",
    ),
    pytest.param(
        pa.struct([("a", pa.int32()), ("b", pa.string())]),
        "struct<a:int,b:string>",
        id="struct",
    ),
    pytest.param(
        pa.struct([("userId", pa.int64()), ("firstName", pa.string())]),
        "struct<userId:bigint,firstName:string>",
        id="struct-camel-case-fields",
    ),
    pytest.param(
        pa.struct([("inner", pa.struct([("deepName", pa.int32())]))]),
        "struct<inner:struct<deepName:int>>",
        id="struct-of-struct",
    ),
    pytest.param(
        pa.list_(pa.struct([("itemId", pa.int32()), ("Qty", pa.int16())])),
        "array<struct<itemId:int,Qty:smallint>>",
        id="list-of-struct",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.list_(pa.struct([("userId", pa.int32())]))),
        "map<string,array<struct<userId:int>>>",
        id="map-of-list-of-struct",
    ),
    pytest.param(
        pa.struct(
            [
                ("tags", pa.list_(pa.string())),
                ("attributes", pa.map_(pa.string(), pa.string())),
            ]
        ),
        "struct<tags:array<string>,attributes:map<string,string>>",
        id="struct-of-list-and-map",
    ),
    pytest.param(
        pa.struct(
            [
                ("amount", pa.decimal256(20, 2)),
                ("seenAt", pa.timestamp("ns", tz="UTC")),
            ]
        ),
        "struct<amount:decimal(20,2),seenAt:timestamp>",
        id="struct-of-decimal-and-timestamp",
    ),
    pytest.param(
        pa.struct([("kind", pa.dictionary(pa.int32(), pa.string()))]),
        "struct<kind:string>",
        id="struct-of-dictionary",
    ),
    pytest.param(
        pa.list_(pa.struct([("pairs", pa.list_(pa.map_(pa.string(), pa.int32())))])),
        "array<struct<pairs:array<map<string,int>>>>",
        id="list-of-struct-of-list-of-map",
    ),
    pytest.param(
        pa.list_(pa.list_(pa.list_(pa.int32()))),
        "array<array<array<int>>>",
        id="list-of-list-of-list",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.map_(pa.string(), pa.list_(pa.int32()))),
        "map<string,map<string,array<int>>>",
        id="map-of-map-of-list",
    ),
    pytest.param(
        pa.map_(
            pa.string(),
            pa.struct(
                [
                    ("Tags", pa.list_(pa.string())),
                    (
                        "Inner",
                        pa.struct(
                            [("Prices", pa.map_(pa.string(), pa.decimal128(10, 2)))]
                        ),
                    ),
                ]
            ),
        ),
        "map<string,struct<Tags:array<string>,Inner:struct<Prices:map<string,decimal(10,2)>>>>",
        id="map-of-struct-of-list-and-struct-of-map",
    ),
    pytest.param(
        pa.struct(
            [
                ("fixed", pa.list_(pa.int32(), 2)),
                ("large", pa.large_list(pa.string())),
                ("view", pa.list_view(pa.bool_())),
            ]
        ),
        "struct<fixed:array<int>,large:array<string>,view:array<boolean>>",
        id="struct-of-list-flavours",
    ),
    pytest.param(
        pa.struct(
            [
                ("tiny", pa.uint8()),
                ("short", pa.uint16()),
                ("long", pa.uint32()),
                ("huge", pa.uint64()),
            ]
        ),
        "struct<tiny:smallint,short:int,long:bigint,huge:decimal(20,0)>",
        id="struct-of-unsigned-integers",
    ),
    pytest.param(
        pa.list_(pa.timestamp("us", tz="Europe/Paris")),
        "array<timestamp>",
        id="list-of-zoned-timestamp",
    ),
    pytest.param(pa.list_(pa.binary(4)), "array<binary>", id="list-of-fixed-binary"),
]

INT_TYPE = PrimitiveType("int")
STRING_TYPE = PrimitiveType("string")
VOID_ARRAY = ArrayType(NULL_TYPE)


def hive_struct(*fields: tuple[str, HiveType]) -> StructType:
    return StructType(tuple(StructField(name, hive_type) for name, hive_type in fields))


NULL_POSITION_MAPPINGS = [
    pytest.param(pa.null(), NULL_TYPE, id="top-level"),
    pytest.param(
        pa.struct([("a", pa.null())]), hive_struct(("a", NULL_TYPE)), id="struct-field"
    ),
    pytest.param(
        pa.struct([("a", pa.null()), ("b", pa.int32())]),
        hive_struct(("a", NULL_TYPE), ("b", INT_TYPE)),
        id="struct-field-before-a-typed-field",
    ),
    pytest.param(
        pa.struct([("b", pa.int32()), ("a", pa.null())]),
        hive_struct(("b", INT_TYPE), ("a", NULL_TYPE)),
        id="struct-field-after-a-typed-field",
    ),
    pytest.param(
        pa.struct([("inner", pa.struct([("a", pa.null())]))]),
        hive_struct(("inner", hive_struct(("a", NULL_TYPE)))),
        id="nested-struct-field",
    ),
    pytest.param(
        pa.struct([("outer", pa.struct([("inner", pa.struct([("a", pa.null())]))]))]),
        hive_struct(("outer", hive_struct(("inner", hive_struct(("a", NULL_TYPE)))))),
        id="struct-field-three-levels-deep",
    ),
    pytest.param(pa.list_(pa.null()), VOID_ARRAY, id="list"),
    pytest.param(pa.large_list(pa.null()), VOID_ARRAY, id="large-list"),
    pytest.param(pa.list_(pa.null(), 2), VOID_ARRAY, id="fixed-size-list"),
    pytest.param(pa.list_view(pa.null()), VOID_ARRAY, id="list-view"),
    pytest.param(pa.large_list_view(pa.null()), VOID_ARRAY, id="large-list-view"),
    pytest.param(
        pa.list_(pa.list_(pa.null())), ArrayType(VOID_ARRAY), id="list-of-list"
    ),
    pytest.param(
        pa.list_(pa.struct([("a", pa.null())])),
        ArrayType(hive_struct(("a", NULL_TYPE))),
        id="list-of-struct",
    ),
    pytest.param(
        pa.struct([("tags", pa.list_(pa.null()))]),
        hive_struct(("tags", VOID_ARRAY)),
        id="struct-of-list",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.null()),
        MapType(STRING_TYPE, NULL_TYPE),
        id="map-item",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.list_(pa.null())),
        MapType(STRING_TYPE, VOID_ARRAY),
        id="map-item-list",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.struct([("a", pa.null())])),
        MapType(STRING_TYPE, hive_struct(("a", NULL_TYPE))),
        id="map-item-struct",
    ),
    pytest.param(
        pa.struct([("attributes", pa.map_(pa.string(), pa.null()))]),
        hive_struct(("attributes", MapType(STRING_TYPE, NULL_TYPE))),
        id="struct-of-map",
    ),
    pytest.param(
        pa.list_(pa.map_(pa.string(), pa.null())),
        ArrayType(MapType(STRING_TYPE, NULL_TYPE)),
        id="list-of-map",
    ),
    pytest.param(
        pa.dictionary(pa.int32(), pa.null()), NULL_TYPE, id="dictionary-value"
    ),
    pytest.param(
        pa.dictionary(pa.int32(), pa.list_(pa.null())),
        VOID_ARRAY,
        id="dictionary-of-list",
    ),
]

MAPPER_ONLY_NULL_POSITION_MAPPINGS = [
    pytest.param(
        pa.list_(pa.dictionary(pa.int32(), pa.null())),
        VOID_ARRAY,
        id="list-of-dictionary-value",
    ),
    pytest.param(
        pa.struct([("a", pa.dictionary(pa.int32(), pa.null()))]),
        hive_struct(("a", NULL_TYPE)),
        id="struct-field-dictionary-value",
    ),
    pytest.param(
        pa.map_(pa.string(), pa.dictionary(pa.int32(), pa.null())),
        MapType(STRING_TYPE, NULL_TYPE),
        id="map-item-dictionary-value",
    ),
]


UNREPRESENTABLE_FIELD_NAMES = [
    pytest.param("user agent", id="space"),
    pytest.param("user-agent", id="hyphen"),
    pytest.param("a:b", id="colon"),
    pytest.param("", id="empty"),
    pytest.param("café", id="non-ascii-letter"),
    pytest.param("日本語", id="non-latin"),
    pytest.param("a.b", id="dot"),
    pytest.param("x:int,y", id="would-parse-as-two-fields"),
    pytest.param(" a", id="leading-space"),
    pytest.param("a ", id="trailing-space"),
    pytest.param("a<b", id="opening-bracket"),
    pytest.param("a>", id="closing-bracket"),
    pytest.param("a,b", id="comma"),
    pytest.param("$id", id="leading-dollar"),
    pytest.param("1a", id="digit-then-letter"),
]

REPRESENTABLE_FIELD_NAMES = [
    pytest.param("user_agent", id="snake-case"),
    pytest.param("userAgent", id="camel-case"),
    pytest.param("ZIPCode", id="upper-case"),
    pytest.param("_id", id="leading-underscore"),
    pytest.param("a$b", id="inner-dollar"),
    pytest.param("x1", id="trailing-digit"),
]

NON_IDENTIFIER_COLUMN_NAMES = [
    pytest.param("user agent", id="space"),
    pytest.param("user-agent", id="hyphen"),
    pytest.param("a:b", id="colon"),
    pytest.param("x:int,y", id="would-parse-as-two-fields"),
    pytest.param("café", id="non-ascii-letter"),
    pytest.param("a.b", id="dot"),
    pytest.param("CAFÉ AU LAIT", id="upper-case-non-ascii-with-spaces"),
]

RICH_FOOTERS = [
    pytest.param(footer_bytes_of(rich_table()), id="arrow-schema-stored"),
    pytest.param(
        footer_bytes_of(rich_table(), store_schema=False), id="no-arrow-schema"
    ),
]


class TestPyArrowFooterDecoderScalarTypes:
    @pytest.mark.parametrize(("arrow_type", "hive_type"), SCALAR_MAPPINGS)
    def test_maps_the_arrow_type_to_its_hive_type(
        self, arrow_type: pa.DataType, hive_type: str
    ) -> None:
        schema = decoded_schema_of(arrow_type)

        assert schema == Schema((Column.of(COLUMN_NAME, hive_type),))

    def test_can_be_used_wherever_a_footer_decoder_is_expected(self) -> None:
        decoder: FooterDecoder = PyArrowFooterDecoder()

        footer = decoder.decode(footer_bytes_of(integer_table(3)))

        assert footer == ParquetFooter(Schema((Column.of("id", "bigint"),)), 3)


class TestPyArrowFooterDecoderNestedTypes:
    @pytest.mark.parametrize(("arrow_type", "hive_type"), NESTED_MAPPINGS)
    def test_maps_the_nested_arrow_type_to_its_hive_type(
        self, arrow_type: pa.DataType, hive_type: str
    ) -> None:
        schema = decoded_schema_of(arrow_type)

        assert schema == Schema((Column.of(COLUMN_NAME, hive_type),))

    def test_keeps_nested_struct_field_names_verbatim(self) -> None:
        arrow_type = pa.struct(
            [("streetName", pa.string()), ("ZIPCode", pa.string()), ("_Id", pa.int32())]
        )

        schema = decoded_schema_of(arrow_type)

        assert schema.columns[0].type.render() == (
            "struct<streetName:string,ZIPCode:string,_Id:int>"
        )

    def test_keeps_struct_field_order(self) -> None:
        arrow_type = pa.struct(
            [("zebra", pa.int32()), ("apple", pa.int32()), ("mango", pa.int32())]
        )

        schema = decoded_schema_of(arrow_type)

        assert schema.columns[0].type.render() == (
            "struct<zebra:int,apple:int,mango:int>"
        )


class TestPyArrowFooterDecoderColumnNames:
    def test_lowercases_top_level_names_but_not_nested_field_names(self) -> None:
        table = table_with_columns(
            [
                ("OrderId", pa.int64()),
                (
                    "shippingAddress",
                    pa.struct([("streetName", pa.string()), ("ZIPCode", pa.string())]),
                ),
            ]
        )

        schema = decode(table).schema

        assert schema.names == ("orderid", "shippingaddress")
        assert schema == Schema(
            (
                Column.of("orderid", "bigint"),
                Column.of(
                    "shippingaddress", "struct<streetName:string,ZIPCode:string>"
                ),
            )
        )

    def test_keeps_columns_in_file_order(self) -> None:
        table = table_with_columns(
            [("zeta", pa.int32()), ("alpha", pa.string()), ("mid", pa.bool_())]
        )

        schema = decode(table).schema

        assert schema.names == ("zeta", "alpha", "mid")
        assert schema == Schema(
            (
                Column.of("zeta", "int"),
                Column.of("alpha", "string"),
                Column.of("mid", "boolean"),
            )
        )

    def test_decodes_the_schema_of_a_file_that_holds_data(self) -> None:
        table = pa.table(
            {
                "OrderId": pa.array([1, 2, 3], type=pa.int64()),
                "status": pa.array(["new", "paid", "new"]),
                "tags": pa.array([["a"], [], ["b", "c"]], type=pa.list_(pa.string())),
            }
        )

        footer = decode(table)

        assert footer.row_count == 3
        assert footer.schema == Schema(
            (
                Column.of("orderid", "bigint"),
                Column.of("status", "string"),
                Column.of("tags", "array<string>"),
            )
        )

    def test_decodes_an_arrow_dictionary_column_that_holds_data(self) -> None:
        table = pa.table(
            {"status": pa.array(["new", "paid", "new"]).dictionary_encode()}
        )

        footer = decode(table)

        assert footer == ParquetFooter(Schema((Column.of("status", "string"),)), 3)

    def test_decodes_many_columns(self) -> None:
        names = [f"column_{index:03d}" for index in range(300)]
        table = table_with_columns([(name, pa.int32()) for name in names])

        schema = decode(table).schema

        assert schema.names == tuple(names)


class TestPyArrowFooterDecoderRowCounts:
    @pytest.mark.parametrize("rows", [0, 1, 250])
    def test_reports_the_number_of_rows_written(self, rows: int) -> None:
        footer = decode(integer_table(rows))

        assert footer.row_count == rows

    def test_sums_rows_across_row_groups(self) -> None:
        footer_bytes = footer_bytes_of(integer_table(250), row_group_size=100)

        footer = DECODER.decode(footer_bytes)

        assert footer.row_count == 250

    def test_decodes_independent_footers_with_one_decoder(self) -> None:
        first = DECODER.decode(footer_bytes_of(integer_table(5)))
        second = DECODER.decode(footer_bytes_of(table_with_column("name", pa.string())))

        assert first == ParquetFooter(Schema((Column.of("id", "bigint"),)), 5)
        assert second == ParquetFooter(Schema((Column.of("name", "string"),)), 0)


class TestPyArrowFooterDecoderUnsupportedColumns:
    @pytest.mark.parametrize(
        "arrow_type",
        [pa.decimal256(39, 0), pa.decimal256(40, 2), pa.decimal256(76, 10)],
    )
    def test_rejects_decimal_precision_above_38_naming_the_column(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("price", arrow_type))

        assert "price" in message

    def test_rejects_decimal_precision_above_38_inside_a_list(self) -> None:
        table = table_with_column("payload", pa.list_(pa.decimal256(40, 2)))

        message = rejection_message(table)

        assert "payload" in message

    @pytest.mark.parametrize(
        ("arrow_type", "type_name"),
        [
            pytest.param(pa.time32("s"), "time32", id="time32"),
            pytest.param(pa.time64("us"), "time64", id="time64-microseconds"),
            pytest.param(pa.time64("ns"), "time64", id="time64-nanoseconds"),
            pytest.param(pa.duration("s"), "duration", id="duration-seconds"),
            pytest.param(pa.duration("ns"), "duration", id="duration-nanoseconds"),
            pytest.param(pa.uuid(), "uuid", id="uuid-extension"),
            pytest.param(pa.json_(), "json", id="json-extension"),
        ],
    )
    def test_rejects_unsupported_types_naming_the_column_and_the_type(
        self, arrow_type: pa.DataType, type_name: str
    ) -> None:
        message = rejection_message(table_with_column("clock", arrow_type))

        assert "clock" in message
        assert type_name in message

    def test_names_the_struct_field_path_of_an_unsupported_type(self) -> None:
        arrow_type = pa.struct([("elapsed", pa.duration("s"))])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload.elapsed" in message
        assert "duration" in message

    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(pa.list_(pa.time64("us")), id="list-element"),
            pytest.param(pa.map_(pa.string(), pa.duration("s")), id="map-value"),
        ],
    )
    def test_rejects_unsupported_types_nested_in_collections(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("events", arrow_type))

        assert "events" in message

    def test_rejects_a_struct_without_fields(self) -> None:
        footer = footer_with_zero_field_struct("emptyshape")

        with pytest.raises(InspectionError):
            DECODER.decode(footer)

    @pytest.mark.parametrize(
        ("first_field", "second_field"),
        [("a", "A"), ("userId", "userid"), ("a", "a")],
    )
    def test_rejects_struct_fields_that_collide_ignoring_case(
        self, first_field: str, second_field: str
    ) -> None:
        arrow_type = pa.struct([(first_field, pa.int32()), (second_field, pa.int32())])

        with pytest.raises(InspectionError):
            decode(table_with_column("payload", arrow_type))

    @pytest.mark.parametrize(
        ("first_name", "second_name"),
        [("a", "A"), ("OrderId", "orderid"), ("a", "a")],
    )
    def test_rejects_top_level_names_that_collide_ignoring_case(
        self, first_name: str, second_name: str
    ) -> None:
        table = table_with_columns(
            [(first_name, pa.int32()), (second_name, pa.string())]
        )

        with pytest.raises(InspectionError):
            decode(table)


class TestPyArrowFooterDecoderNullTypes:
    @pytest.mark.parametrize("store_schema", [True, False])
    @pytest.mark.parametrize(("arrow_type", "hive_type"), NULL_POSITION_MAPPINGS)
    def test_maps_the_null_type_at_every_position_to_the_bottom_type(
        self, arrow_type: pa.DataType, hive_type: HiveType, store_schema: bool
    ) -> None:
        table = table_with_column(COLUMN_NAME, arrow_type)

        footer = DECODER.decode(footer_bytes_of(table, store_schema=store_schema))

        assert footer.schema == Schema((Column(COLUMN_NAME, hive_type),))

    def test_renders_the_bottom_type_as_void_at_every_depth(self) -> None:
        arrow_type = pa.struct(
            [
                ("tags", pa.list_(pa.null())),
                ("attributes", pa.map_(pa.string(), pa.null())),
                ("unknown", pa.null()),
            ]
        )

        schema = decoded_schema_of(arrow_type)

        assert schema.columns[0].type.render() == (
            "struct<tags:array<void>,attributes:map<string,void>,unknown:void>"
        )

    def test_keeps_null_typed_columns_in_file_order_with_lowercased_names(self) -> None:
        table = table_with_columns(
            [("Alpha", pa.int32()), ("Mystery", pa.null()), ("Omega", pa.string())]
        )

        schema = decode(table).schema

        assert schema == Schema(
            (
                Column.of("alpha", "int"),
                Column("mystery", NULL_TYPE),
                Column.of("omega", "string"),
            )
        )

    @pytest.mark.parametrize("name", ["", " ", "\t"])
    def test_rejects_blank_names_of_null_typed_columns(self, name: str) -> None:
        with pytest.raises(InspectionError, match="blank"):
            decode(table_with_column(name, pa.null()))

    def test_rejects_a_null_typed_column_whose_name_collides_ignoring_case(
        self,
    ) -> None:
        table = table_with_columns([("Value", pa.null()), ("value", pa.string())])

        with pytest.raises(InspectionError, match="duplicate"):
            decode(table)

    def test_rejects_a_null_typed_struct_field_that_collides_ignoring_case(
        self,
    ) -> None:
        arrow_type = pa.struct([("a", pa.null()), ("A", pa.int32())])

        with pytest.raises(InspectionError, match="unsupported struct"):
            decode(table_with_column("payload", arrow_type))

    def test_names_the_struct_field_path_of_an_unsupported_type_beside_a_null(
        self,
    ) -> None:
        arrow_type = pa.struct([("nothing", pa.null()), ("elapsed", pa.duration("s"))])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload.elapsed" in message
        assert "duration" in message

    def test_names_the_unsupported_column_beside_a_null_typed_column(self) -> None:
        table = table_with_columns([("mystery", pa.null()), ("clock", pa.time32("s"))])

        message = rejection_message(table)

        assert "clock" in message
        assert "time32" in message


class TestPyArrowFooterDecoderRepresentabilityBesideBottomTypes:
    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(
                pa.struct([("nothing", pa.null()), ("price", pa.decimal256(40, 2))]),
                id="struct-field",
            ),
            pytest.param(
                pa.list_(
                    pa.struct([("nothing", pa.null()), ("price", pa.decimal256(40, 2))])
                ),
                id="list-of-struct",
            ),
            pytest.param(
                pa.map_(
                    pa.string(),
                    pa.struct(
                        [("nothing", pa.null()), ("price", pa.decimal256(40, 2))]
                    ),
                ),
                id="map-value-struct",
            ),
        ],
    )
    def test_rejects_an_unsupported_decimal_beside_a_null_typed_field(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload" in message
        assert "decimal" in message

    def test_rejects_an_unsupported_decimal_beside_a_null_typed_column(self) -> None:
        table = table_with_columns(
            [("mystery", pa.null()), ("price", pa.decimal256(40, 2))]
        )

        message = rejection_message(table)

        assert "price" in message
        assert "mystery" not in message

    @pytest.mark.parametrize(
        ("arrow_type", "hive_type"),
        [
            pytest.param(pa.decimal128(10, 2), DecimalType(10, 2), id="decimal128"),
            pytest.param(pa.decimal256(38, 2), DecimalType(38, 2), id="decimal256-max"),
            pytest.param(pa.uint64(), DecimalType(20, 0), id="uint64"),
        ],
    )
    def test_accepts_a_representable_decimal_beside_a_null_typed_field(
        self, arrow_type: pa.DataType, hive_type: HiveType
    ) -> None:
        struct = pa.struct([("nothing", pa.null()), ("price", arrow_type)])

        schema = decoded_schema_of(struct)

        assert schema.columns[0].type == hive_struct(
            ("nothing", NULL_TYPE), ("price", hive_type)
        )

    @pytest.mark.parametrize("field_name", UNREPRESENTABLE_FIELD_NAMES)
    def test_rejects_a_field_name_hive_cannot_represent_beside_a_null_typed_field(
        self, field_name: str
    ) -> None:
        arrow_type = pa.struct([("nothing", pa.null()), (field_name, pa.string())])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload" in message
        assert "cannot represent" in message
        assert f"struct<nothing:void,{field_name}:string>" in message

    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(
                pa.list_(
                    pa.struct([("nothing", pa.null()), ("user agent", pa.string())])
                ),
                id="list-of-struct",
            ),
            pytest.param(
                pa.map_(
                    pa.string(),
                    pa.struct([("nothing", pa.null()), ("user agent", pa.string())]),
                ),
                id="map-value-struct",
            ),
            pytest.param(
                pa.struct(
                    [
                        (
                            "inner",
                            pa.struct(
                                [("nothing", pa.null()), ("user agent", pa.string())]
                            ),
                        )
                    ]
                ),
                id="struct-of-struct",
            ),
        ],
    )
    def test_rejects_a_field_name_hive_cannot_represent_at_any_depth_beside_a_null(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("events", arrow_type))

        assert "events" in message
        assert "cannot represent" in message

    def test_reports_the_full_observed_type_in_the_rejection(self) -> None:
        arrow_type = pa.struct([("nothing", pa.null()), ("user agent", pa.string())])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert message == (
            "column 'payload' has a type Hive cannot represent: "
            "struct<nothing:void,user agent:string>"
        )

    @pytest.mark.parametrize("field_name", UNREPRESENTABLE_FIELD_NAMES)
    def test_rejects_a_bottom_typed_field_name_hive_cannot_represent(
        self, field_name: str
    ) -> None:
        arrow_type = pa.struct([(field_name, pa.null()), ("kept", pa.int64())])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert "cannot represent" in message
        assert f"struct<{field_name}:void,kept:bigint>" in message

    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(pa.struct([("user agent", pa.null())]), id="struct"),
            pytest.param(
                pa.list_(pa.struct([("user agent", pa.null())])), id="list-of-struct"
            ),
            pytest.param(
                pa.map_(pa.string(), pa.struct([("user agent", pa.null())])),
                id="map-value-struct",
            ),
            pytest.param(
                pa.struct([("inner", pa.struct([("a:b", pa.null())]))]),
                id="struct-of-struct",
            ),
        ],
    )
    def test_rejects_a_column_whose_only_fields_are_bottom_typed_with_bad_names(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload" in message
        assert "cannot represent" in message
        assert "void" in message

    @pytest.mark.parametrize("field_name", REPRESENTABLE_FIELD_NAMES)
    def test_accepts_a_bottom_typed_field_name_hive_can_represent(
        self, field_name: str
    ) -> None:
        arrow_type = pa.struct([(field_name, pa.null()), ("kept", pa.int64())])

        schema = decoded_schema_of(arrow_type)

        assert schema.columns[0].type == hive_struct(
            (field_name, NULL_TYPE), ("kept", PrimitiveType("bigint"))
        )


class TestPyArrowFooterDecoderEvidenceRoundTrip:
    @pytest.mark.parametrize(
        ("arrow_type", "_expected"),
        [*SCALAR_MAPPINGS, *NESTED_MAPPINGS, *NULL_POSITION_MAPPINGS],
    )
    def test_every_mapped_column_type_parses_back_to_itself_as_evidence(
        self, arrow_type: pa.DataType, _expected: object
    ) -> None:
        schema = decoded_schema_of(arrow_type)

        assert [PARSER.parse_evidence(c.type.render()) for c in schema.columns] == [
            c.type for c in schema.columns
        ]
        assert schema.names == (COLUMN_NAME,)

    @given(ARROW_TYPES_WITH_BOTTOMS)
    def test_every_column_type_the_decoder_accepts_parses_back_to_itself_as_evidence(
        self, arrow_type: pa.DataType
    ) -> None:
        accepted = accepted_column_types(arrow_type)

        assert [PARSER.parse_evidence(t.render()) for t in accepted] == accepted

    @given(BOTTOM_FLAGGED_FIELDS)
    def test_accepts_a_struct_with_bottom_typed_fields_exactly_when_its_evidence_text_parses_back_to_it(
        self, fields: list[tuple[str, bool]]
    ) -> None:
        table = table_with_column(COLUMN_NAME, arrow_struct_of_flagged(fields))
        struct = hive_struct_of_flagged(fields)

        if evidence_text_parses_back_to(struct):
            assert decode(table).schema.columns[0].type == struct
        else:
            with pytest.raises(InspectionError, match=COLUMN_NAME):
                decode(table)


class TestPyArrowFooterDecoderZeroColumnFooters:
    @pytest.mark.parametrize("row_count", [0, 1, 7, 2**40])
    def test_decodes_a_footer_without_columns_with_the_row_count_it_states(
        self, row_count: int
    ) -> None:
        footer = DECODER.decode(footer_with_no_columns_and_row_count(row_count))

        assert footer == ParquetFooter(Schema(()), row_count)

    @pytest.mark.parametrize("kept_fraction", [0.1, 0.5, 0.9])
    def test_rejects_a_truncated_footer_without_columns(
        self, kept_fraction: float
    ) -> None:
        footer = footer_bytes_of(pa.schema([]).empty_table())
        truncated = footer[: int(len(footer) * kept_fraction)]

        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            DECODER.decode(truncated)

    @pytest.mark.parametrize("row_count", [-1, -(2**31), -(2**63)])
    def test_rejects_a_negative_row_count_in_a_footer_without_columns(
        self, row_count: int
    ) -> None:
        footer = footer_with_no_columns_and_row_count(row_count)

        with pytest.raises(InspectionError, match="negative row count"):
            DECODER.decode(footer)


class TestPyArrowFooterDecoderCorruptFooters:
    @pytest.mark.parametrize(
        "garbage",
        [
            pytest.param(b"", id="empty"),
            pytest.param(b"this is not a thrift footer", id="text"),
            pytest.param(b"\xff" * 64, id="all-ones"),
            pytest.param(bytes(64), id="all-zeros"),
        ],
    )
    def test_rejects_bytes_that_are_not_a_footer(self, garbage: bytes) -> None:
        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            DECODER.decode(garbage)

    @pytest.mark.parametrize("kept_fraction", [0.1, 0.5, 0.9])
    def test_rejects_a_truncated_footer(self, kept_fraction: float) -> None:
        footer = footer_bytes_of(integer_table(100))
        truncated = footer[: int(len(footer) * kept_fraction)]

        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            DECODER.decode(truncated)

    def test_rejects_a_footer_whose_embedded_arrow_schema_is_corrupt(self) -> None:
        footer = footer_bytes_of(integer_table(3))
        corrupted = footer.replace(ARROW_SCHEMA_BASE64_PREFIX, NOT_BASE64, 1)

        with pytest.raises(InspectionError, match="cannot decode parquet footer"):
            DECODER.decode(corrupted)

    @given(st.binary(max_size=256))
    def test_arbitrary_bytes_never_escape_as_another_exception(
        self, data: bytes
    ) -> None:
        with suppress(InspectionError):
            DECODER.decode(data)

    @pytest.mark.parametrize("footer", RICH_FOOTERS)
    @given(
        edits=st.lists(
            st.tuples(st.integers(min_value=0), st.integers(0, 255)),
            min_size=1,
            max_size=4,
        )
    )
    def test_a_footer_with_corrupted_bytes_is_decoded_or_rejected_cleanly(
        self, footer: bytes, edits: list[tuple[int, int]]
    ) -> None:
        corrupted = bytearray(footer)
        for position, value in edits:
            corrupted[position % len(footer)] = value

        with suppress(InspectionError):
            DECODER.decode(bytes(corrupted))

    @pytest.mark.parametrize(
        "table",
        [
            pytest.param(table_with_column("abcd", pa.int32()), id="top-level"),
            pytest.param(
                table_with_column("payload", pa.struct([("abcd", pa.int32())])),
                id="nested",
            ),
        ],
    )
    def test_rejects_a_column_name_that_is_not_valid_utf8(
        self, table: pa.Table
    ) -> None:
        footer = footer_bytes_of(table, store_schema=False)
        corrupted = footer.replace(VALID_FOUR_LETTER_NAME, INVALID_UTF8)

        with pytest.raises(InspectionError):
            DECODER.decode(corrupted)


class TestPyArrowFooterDecoderHandWrittenFooters:
    @pytest.mark.parametrize("row_count", [0, 7, 2**40])
    def test_decodes_a_minimal_footer_with_the_declared_row_count(
        self, row_count: int
    ) -> None:
        footer = DECODER.decode(footer_with_int_column_and_row_count(row_count))

        assert footer == ParquetFooter(
            Schema((Column.of(COLUMN_NAME, "int"),)), row_count
        )

    @pytest.mark.parametrize("row_count", [-1, -(2**31), -(2**63)])
    def test_rejects_a_footer_that_declares_a_negative_row_count(
        self, row_count: int
    ) -> None:
        footer = footer_with_int_column_and_row_count(row_count)

        with pytest.raises(InspectionError):
            DECODER.decode(footer)


class TestPyArrowFooterDecoderFilesFromOtherWriters:
    @pytest.mark.parametrize(
        ("arrow_type", "hive_type"), SCALAR_MAPPINGS + NESTED_MAPPINGS
    )
    def test_maps_types_from_the_parquet_schema_when_no_arrow_schema_is_stored(
        self, arrow_type: pa.DataType, hive_type: str
    ) -> None:
        table = table_with_column(COLUMN_NAME, arrow_type)

        footer = DECODER.decode(footer_bytes_of(table, store_schema=False))

        assert footer.schema == Schema((Column.of(COLUMN_NAME, hive_type),))

    def test_decodes_a_file_with_no_columns_to_an_empty_schema(self) -> None:
        footer = decode(pa.schema([]).empty_table())

        assert footer == ParquetFooter(Schema(()), 0)


class TestPyArrowFooterDecoderRepeatability:
    def test_decoding_the_same_footer_twice_gives_equal_results(self) -> None:
        footer = footer_bytes_of(rich_table())

        first = DECODER.decode(footer)
        second = PyArrowFooterDecoder().decode(footer)

        assert first == second
        assert first.schema.fingerprint() == second.schema.fingerprint()

    @given(
        st.lists(
            st.text(min_size=1, max_size=8).filter(lambda name: name.strip() != ""),
            min_size=1,
            max_size=40,
            unique_by=str.lower,
        )
    )
    def test_keeps_any_number_of_top_level_columns_in_order_lowercased(
        self, names: list[str]
    ) -> None:
        table = table_with_columns([(name, pa.int32()) for name in names])

        schema = decode(table).schema

        assert schema.names == tuple(name.lower() for name in names)


class TestPyArrowFooterDecoderHiveRepresentableSchemas:
    @pytest.mark.parametrize("field_name", UNREPRESENTABLE_FIELD_NAMES)
    def test_rejects_nested_field_names_hive_cannot_represent_naming_the_column(
        self, field_name: str
    ) -> None:
        arrow_type = pa.struct([("fine", pa.int32()), (field_name, pa.string())])

        message = rejection_message(table_with_column("payload", arrow_type))

        assert "payload" in message

    @pytest.mark.parametrize(
        "arrow_type",
        [
            pytest.param(
                pa.list_(pa.struct([("x-y", pa.int32())])), id="list-of-struct"
            ),
            pytest.param(
                pa.map_(pa.string(), pa.struct([("x y", pa.int32())])),
                id="map-value-struct",
            ),
            pytest.param(
                pa.struct([("inner", pa.struct([("café", pa.int32())]))]),
                id="struct-of-struct",
            ),
            pytest.param(
                pa.list_(pa.list_(pa.struct([("a:b", pa.int32())]))),
                id="list-of-list-of-struct",
            ),
            pytest.param(
                pa.large_list(pa.struct([("", pa.int32())])), id="large-list-of-struct"
            ),
        ],
    )
    def test_rejects_unrepresentable_field_names_at_any_depth(
        self, arrow_type: pa.DataType
    ) -> None:
        message = rejection_message(table_with_column("events", arrow_type))

        assert "events" in message

    @pytest.mark.parametrize("field_name", REPRESENTABLE_FIELD_NAMES)
    def test_keeps_nested_field_names_hive_can_represent(self, field_name: str) -> None:
        schema = decoded_schema_of(pa.struct([(field_name, pa.int32())]))

        assert schema.columns[0].type.render() == f"struct<{field_name}:int>"

    @pytest.mark.parametrize("name", NON_IDENTIFIER_COLUMN_NAMES)
    def test_does_not_restrict_top_level_names_to_hive_identifiers(
        self, name: str
    ) -> None:
        schema = decode(table_with_column(name, pa.int32())).schema

        assert schema.names == (name.lower(),)

    @pytest.mark.parametrize("name", ["", " ", "   ", "\t"])
    def test_rejects_blank_top_level_names(self, name: str) -> None:
        with pytest.raises(InspectionError):
            decode(table_with_column(name, pa.int32()))

    @given(STRUCT_FIELD_NAMES)
    def test_accepts_a_struct_exactly_when_its_hive_text_parses_back_to_it(
        self, names: list[str]
    ) -> None:
        table = table_with_column(COLUMN_NAME, arrow_struct_of_integers(names))
        struct = struct_of_integers(names)

        if hive_text_parses_back_to(struct):
            assert decode(table).schema.columns[0].type == struct
        else:
            with pytest.raises(InspectionError, match=COLUMN_NAME):
                decode(table)


type TypeWrapper = Callable[[pa.DataType], pa.DataType]

TYPE_NESTING_LIMIT = 100
PATHOLOGICAL_TYPE_NESTING = 5000
TYPE_MAPPER = ArrowTypeMapper()


def wrap_in_list(arrow_type: pa.DataType) -> pa.DataType:
    return pa.list_(arrow_type)


def wrap_in_struct(arrow_type: pa.DataType) -> pa.DataType:
    return pa.struct([("a", arrow_type)])


def wrap_in_map(arrow_type: pa.DataType) -> pa.DataType:
    return pa.map_(pa.string(), arrow_type)


def nested_type_around(
    leaf_type: pa.DataType, wrappers: tuple[TypeWrapper, ...], depth: int
) -> pa.DataType:
    arrow_type = leaf_type
    for level in range(depth):
        arrow_type = wrappers[level % len(wrappers)](arrow_type)

    return arrow_type


def nested_type(wrappers: tuple[TypeWrapper, ...], depth: int) -> pa.DataType:
    return nested_type_around(pa.int32(), wrappers, depth)


def mapped_schema_of(wrappers: tuple[TypeWrapper, ...], depth: int) -> Schema:
    arrow_schema = pa.schema([pa.field(COLUMN_NAME, nested_type(wrappers, depth))])

    return TYPE_MAPPER.schema_of(arrow_schema)


NESTING_PATTERNS = [
    pytest.param((wrap_in_list,), id="lists"),
    pytest.param((wrap_in_struct,), id="structs"),
    pytest.param((wrap_in_map,), id="maps"),
    pytest.param(
        (wrap_in_list, wrap_in_struct, wrap_in_map), id="lists-structs-and-maps"
    ),
]


class TestArrowTypeNestingLimit:
    @pytest.mark.parametrize("wrappers", NESTING_PATTERNS)
    def test_maps_a_column_nested_exactly_to_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        schema = mapped_schema_of(wrappers, TYPE_NESTING_LIMIT)

        assert schema.names == (COLUMN_NAME,)

    @pytest.mark.parametrize("wrappers", NESTING_PATTERNS)
    @pytest.mark.parametrize(
        "depth",
        [
            TYPE_NESTING_LIMIT + 1,
            2 * TYPE_NESTING_LIMIT,
            PATHOLOGICAL_TYPE_NESTING,
        ],
    )
    def test_rejects_a_column_nested_beyond_the_limit(
        self, wrappers: tuple[TypeWrapper, ...], depth: int
    ) -> None:
        with pytest.raises(InspectionError):
            mapped_schema_of(wrappers, depth)

    @pytest.mark.parametrize("wrappers", NESTING_PATTERNS)
    def test_rejects_a_parquet_footer_nested_beyond_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        table = table_with_column(
            COLUMN_NAME, nested_type(wrappers, TYPE_NESTING_LIMIT + 1)
        )

        with pytest.raises(InspectionError):
            decode(table)


def wrap_in_large_list(arrow_type: pa.DataType) -> pa.DataType:
    return pa.large_list(arrow_type)


def wrap_in_fixed_size_list(arrow_type: pa.DataType) -> pa.DataType:
    return pa.list_(arrow_type, 2)


def wrap_in_list_view(arrow_type: pa.DataType) -> pa.DataType:
    return pa.list_view(arrow_type)


def wrap_in_large_list_view(arrow_type: pa.DataType) -> pa.DataType:
    return pa.large_list_view(arrow_type)


def wrap_in_dictionary_of_list(arrow_type: pa.DataType) -> pa.DataType:
    return pa.dictionary(pa.int32(), pa.list_(arrow_type))


def mapping_rejection_message(arrow_type: pa.DataType) -> str:
    with pytest.raises(InspectionError) as raised:
        TYPE_MAPPER.schema_of(pa.schema([pa.field(COLUMN_NAME, arrow_type)]))

    return str(raised.value)


def maps_without_error(arrow_type: pa.DataType) -> bool:
    schema = TYPE_MAPPER.schema_of(pa.schema([pa.field(COLUMN_NAME, arrow_type)]))

    return schema.names == (COLUMN_NAME,)


OTHER_LIST_KIND_PATTERNS = [
    pytest.param((wrap_in_large_list,), id="large-lists"),
    pytest.param((wrap_in_fixed_size_list,), id="fixed-size-lists"),
    pytest.param((wrap_in_list_view,), id="list-views"),
    pytest.param((wrap_in_large_list_view,), id="large-list-views"),
    pytest.param((wrap_in_dictionary_of_list,), id="dictionaries-of-lists"),
]


class TestArrowTypeNestingLimitAcrossListKinds:
    @pytest.mark.parametrize("wrappers", OTHER_LIST_KIND_PATTERNS)
    def test_maps_a_column_nested_exactly_to_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        assert maps_without_error(nested_type(wrappers, TYPE_NESTING_LIMIT))

    @pytest.mark.parametrize("wrappers", OTHER_LIST_KIND_PATTERNS)
    def test_rejects_a_column_nested_one_beyond_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        message = mapping_rejection_message(
            nested_type(wrappers, TYPE_NESTING_LIMIT + 1)
        )

        assert f"column {COLUMN_NAME}:" in message
        assert "nesting" in message

    @pytest.mark.parametrize("wrappers", OTHER_LIST_KIND_PATTERNS)
    def test_rejects_a_pathologically_deep_column_with_an_inspection_error(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        with pytest.raises(InspectionError):
            mapped_schema_of(wrappers, PATHOLOGICAL_TYPE_NESTING)

    def test_a_dictionary_adds_no_nesting_beyond_the_list_it_holds(self) -> None:
        arrow_type = pa.dictionary(
            pa.int32(), nested_type((wrap_in_list,), TYPE_NESTING_LIMIT)
        )

        assert maps_without_error(arrow_type)


class TestArrowTypeNestingLimitInsideComplexTypes:
    def test_maps_a_map_key_nested_to_the_limit_including_the_map(self) -> None:
        key_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT - 1)

        assert maps_without_error(pa.map_(key_type, pa.int32()))

    def test_rejects_a_map_key_nested_beyond_the_limit_including_the_map(self) -> None:
        key_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT)

        message = mapping_rejection_message(pa.map_(key_type, pa.int32()))

        assert f"column {COLUMN_NAME}:" in message
        assert "nesting" in message

    def test_maps_a_struct_whose_deep_field_follows_a_shallow_one(self) -> None:
        deep_field_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT - 1)
        arrow_type = pa.struct([("a", pa.int32()), ("b", deep_field_type)])

        assert maps_without_error(arrow_type)

    def test_rejects_a_deep_struct_field_naming_the_path_of_that_field(self) -> None:
        deep_field_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT)
        arrow_type = pa.struct([("a", pa.int32()), ("b", deep_field_type)])

        message = mapping_rejection_message(arrow_type)

        assert f"column {COLUMN_NAME}.b:" in message
        assert "nesting" in message

    def test_does_not_add_the_nesting_of_sibling_struct_fields(self) -> None:
        field_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT - 1)
        arrow_type = pa.struct([("a", field_type), ("b", field_type)])

        assert maps_without_error(arrow_type)

    def test_does_not_add_the_nesting_of_a_map_key_and_its_value(self) -> None:
        side_type = nested_type((wrap_in_list,), TYPE_NESTING_LIMIT - 1)

        assert maps_without_error(pa.map_(side_type, side_type))


class TestArrowTypeMapperNullTypes:
    @pytest.mark.parametrize(
        ("arrow_type", "hive_type"),
        NULL_POSITION_MAPPINGS + MAPPER_ONLY_NULL_POSITION_MAPPINGS,
    )
    def test_maps_the_null_type_at_every_position_to_the_bottom_type(
        self, arrow_type: pa.DataType, hive_type: HiveType
    ) -> None:
        mapped_type = TYPE_MAPPER.hive_type_of(arrow_type, COLUMN_NAME)

        assert mapped_type == hive_type

    def test_keeps_a_null_typed_column_in_the_mapped_schema(self) -> None:
        arrow_schema = pa.schema([("mystery", pa.null()), ("id", pa.int64())])

        schema = TYPE_MAPPER.schema_of(arrow_schema)

        assert schema == Schema(
            (Column("mystery", NULL_TYPE), Column.of("id", "bigint"))
        )

    @pytest.mark.parametrize("wrappers", NESTING_PATTERNS)
    def test_maps_a_null_leaf_nested_exactly_to_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        arrow_type = nested_type_around(pa.null(), wrappers, TYPE_NESTING_LIMIT)

        assert maps_without_error(arrow_type)

    @pytest.mark.parametrize("wrappers", NESTING_PATTERNS)
    def test_rejects_a_null_leaf_nested_beyond_the_limit(
        self, wrappers: tuple[TypeWrapper, ...]
    ) -> None:
        arrow_type = nested_type_around(pa.null(), wrappers, TYPE_NESTING_LIMIT + 1)

        message = mapping_rejection_message(arrow_type)

        assert "nesting" in message


class TestArrowTypeMapperZeroFieldStructs:
    @pytest.mark.parametrize(
        ("arrow_type", "expected_path"),
        [
            pytest.param(pa.struct([]), "payload", id="top-level"),
            pytest.param(pa.list_(pa.struct([])), "payload", id="list-element"),
            pytest.param(pa.map_(pa.string(), pa.struct([])), "payload", id="map-item"),
            pytest.param(
                pa.struct([("inner", pa.struct([]))]),
                "payload.inner",
                id="struct-field",
            ),
            pytest.param(
                pa.struct([("nothing", pa.null()), ("inner", pa.struct([]))]),
                "payload.inner",
                id="struct-field-beside-a-null-typed-field",
            ),
        ],
    )
    def test_rejects_a_struct_without_fields_naming_the_path(
        self, arrow_type: pa.DataType, expected_path: str
    ) -> None:
        with pytest.raises(InspectionError) as raised:
            TYPE_MAPPER.schema_of(pa.schema([("payload", arrow_type)]))

        assert "unsupported struct" in str(raised.value)
        assert expected_path in str(raised.value)

    def test_rejects_a_struct_without_fields_beside_a_null_typed_column(self) -> None:
        arrow_schema = pa.schema(
            [("mystery", pa.null()), ("emptyshape", pa.struct([]))]
        )

        with pytest.raises(InspectionError, match=r"unsupported struct.*emptyshape"):
            TYPE_MAPPER.schema_of(arrow_schema)


NULL_BACKED_EXTENSION = pa.opaque(pa.null(), "example", "probe")
INT64_BACKED_EXTENSION = pa.opaque(pa.int64(), "example", "probe")
LIST_BACKED_EXTENSION = pa.opaque(pa.list_(pa.null()), "example", "probe")


def null_position_cases(
    leaf_type: pa.DataType,
) -> list[tuple[str, pa.DataType, HiveType]]:
    return [
        ("top-level", leaf_type, NULL_TYPE),
        (
            "struct-field",
            pa.struct([("a", leaf_type)]),
            hive_struct(("a", NULL_TYPE)),
        ),
        (
            "struct-field-before-a-typed-field",
            pa.struct([("a", leaf_type), ("b", pa.int32())]),
            hive_struct(("a", NULL_TYPE), ("b", INT_TYPE)),
        ),
        (
            "struct-field-after-a-typed-field",
            pa.struct([("b", pa.int32()), ("a", leaf_type)]),
            hive_struct(("b", INT_TYPE), ("a", NULL_TYPE)),
        ),
        (
            "nested-struct-field",
            pa.struct([("inner", pa.struct([("a", leaf_type)]))]),
            hive_struct(("inner", hive_struct(("a", NULL_TYPE)))),
        ),
        (
            "struct-field-three-levels-deep",
            pa.struct(
                [("outer", pa.struct([("inner", pa.struct([("a", leaf_type)]))]))]
            ),
            hive_struct(
                ("outer", hive_struct(("inner", hive_struct(("a", NULL_TYPE)))))
            ),
        ),
        ("list", pa.list_(leaf_type), VOID_ARRAY),
        ("large-list", pa.large_list(leaf_type), VOID_ARRAY),
        ("fixed-size-list", pa.list_(leaf_type, 2), VOID_ARRAY),
        ("list-view", pa.list_view(leaf_type), VOID_ARRAY),
        ("large-list-view", pa.large_list_view(leaf_type), VOID_ARRAY),
        ("list-of-list", pa.list_(pa.list_(leaf_type)), ArrayType(VOID_ARRAY)),
        (
            "list-of-struct",
            pa.list_(pa.struct([("a", leaf_type)])),
            ArrayType(hive_struct(("a", NULL_TYPE))),
        ),
        (
            "struct-of-list",
            pa.struct([("tags", pa.list_(leaf_type))]),
            hive_struct(("tags", VOID_ARRAY)),
        ),
        (
            "map-item",
            pa.map_(pa.string(), leaf_type),
            MapType(STRING_TYPE, NULL_TYPE),
        ),
        (
            "map-item-list",
            pa.map_(pa.string(), pa.list_(leaf_type)),
            MapType(STRING_TYPE, VOID_ARRAY),
        ),
        (
            "map-item-struct",
            pa.map_(pa.string(), pa.struct([("a", leaf_type)])),
            MapType(STRING_TYPE, hive_struct(("a", NULL_TYPE))),
        ),
        (
            "struct-of-map",
            pa.struct([("attributes", pa.map_(pa.string(), leaf_type))]),
            hive_struct(("attributes", MapType(STRING_TYPE, NULL_TYPE))),
        ),
        (
            "list-of-map",
            pa.list_(pa.map_(pa.string(), leaf_type)),
            ArrayType(MapType(STRING_TYPE, NULL_TYPE)),
        ),
        ("dictionary-value", pa.dictionary(pa.int32(), leaf_type), NULL_TYPE),
        (
            "dictionary-of-list",
            pa.dictionary(pa.int32(), pa.list_(leaf_type)),
            VOID_ARRAY,
        ),
        (
            "list-of-dictionary-value",
            pa.list_(pa.dictionary(pa.int32(), leaf_type)),
            VOID_ARRAY,
        ),
        (
            "struct-field-dictionary-value",
            pa.struct([("a", pa.dictionary(pa.int32(), leaf_type))]),
            hive_struct(("a", NULL_TYPE)),
        ),
        (
            "map-item-dictionary-value",
            pa.map_(pa.string(), pa.dictionary(pa.int32(), leaf_type)),
            MapType(STRING_TYPE, NULL_TYPE),
        ),
    ]


NULL_BACKED_POSITION_MAPPINGS = [
    pytest.param(arrow_type, hive_type, id=case_id)
    for case_id, arrow_type, hive_type in null_position_cases(NULL_BACKED_EXTENSION)
]

NON_NULL_EXTENSIONS = [
    pytest.param(pa.uuid(), id="uuid"),
    pytest.param(pa.bool8(), id="bool8"),
    pytest.param(INT64_BACKED_EXTENSION, id="opaque-over-int64"),
    pytest.param(LIST_BACKED_EXTENSION, id="opaque-over-a-list-of-null"),
]

NON_NULL_EXTENSIONS_AT_DEPTH = [
    pytest.param(
        pa.struct(
            [("nothing", NULL_BACKED_EXTENSION), ("elapsed", INT64_BACKED_EXTENSION)]
        ),
        f"{COLUMN_NAME}.elapsed",
        id="struct-field-beside-a-null-backed-field",
    ),
    pytest.param(pa.list_(INT64_BACKED_EXTENSION), COLUMN_NAME, id="list-element"),
    pytest.param(
        pa.map_(pa.string(), INT64_BACKED_EXTENSION), COLUMN_NAME, id="map-item"
    ),
    pytest.param(
        pa.dictionary(pa.int32(), INT64_BACKED_EXTENSION),
        COLUMN_NAME,
        id="dictionary-value",
    ),
]


def extension_array(extension_type: pa.DataType, rows: int) -> pa.Array:
    storage = pa.nulls(rows, type=extension_type.storage_type)

    return pa.ExtensionArray.from_storage(extension_type, storage)


class TestArrowTypeMapperNullBackedExtensions:
    @pytest.mark.parametrize(("arrow_type", "hive_type"), NULL_BACKED_POSITION_MAPPINGS)
    def test_maps_an_extension_over_the_null_type_at_every_position_to_the_bottom_type(
        self, arrow_type: pa.DataType, hive_type: HiveType
    ) -> None:
        mapped_type = TYPE_MAPPER.hive_type_of(arrow_type, COLUMN_NAME)

        assert mapped_type == hive_type

    def test_keeps_a_column_of_an_extension_over_the_null_type_in_the_mapped_schema(
        self,
    ) -> None:
        arrow_schema = pa.schema(
            [("Mystery", NULL_BACKED_EXTENSION), ("id", pa.int64())]
        )

        schema = TYPE_MAPPER.schema_of(arrow_schema)

        assert schema == Schema(
            (Column("mystery", NULL_TYPE), Column.of("id", "bigint"))
        )

    @pytest.mark.parametrize("arrow_type", NON_NULL_EXTENSIONS)
    def test_rejects_an_extension_over_any_other_storage_type_with_the_unsupported_message(
        self, arrow_type: pa.DataType
    ) -> None:
        message = mapping_rejection_message(arrow_type)

        assert message == f"unsupported arrow type {arrow_type} in column {COLUMN_NAME}"

    @pytest.mark.parametrize(
        ("arrow_type", "expected_path"), NON_NULL_EXTENSIONS_AT_DEPTH
    )
    def test_rejects_an_extension_over_any_other_storage_type_at_depth_naming_the_path(
        self, arrow_type: pa.DataType, expected_path: str
    ) -> None:
        message = mapping_rejection_message(arrow_type)

        assert message == (
            f"unsupported arrow type {INT64_BACKED_EXTENSION} in column {expected_path}"
        )

    def test_rejects_an_unsupported_extension_column_beside_one_over_the_null_type(
        self,
    ) -> None:
        arrow_schema = pa.schema(
            [("mystery", NULL_BACKED_EXTENSION), ("clock", pa.uuid())]
        )

        with pytest.raises(InspectionError, match=r"extension<arrow.uuid>.*clock"):
            TYPE_MAPPER.schema_of(arrow_schema)


def wrap_in_wrapper_extension(arrow_type: pa.DataType) -> pa.DataType:
    return pa.opaque(arrow_type, "wrapper", "probe")


def wrap_in_int8_dictionary(arrow_type: pa.DataType) -> pa.DataType:
    return pa.dictionary(pa.int8(), arrow_type)


EXTENSION_OVER_NULL_BACKED_EXTENSION = wrap_in_wrapper_extension(
    wrap_in_wrapper_extension(pa.null())
)
EXTENSION_OVER_NULL_DICTIONARY = wrap_in_wrapper_extension(
    wrap_in_int8_dictionary(pa.null())
)
DICTIONARY_OF_NULL_BACKED_EXTENSION = wrap_in_int8_dictionary(
    wrap_in_wrapper_extension(pa.null())
)


def rejected_position_cases(
    leaf_type: pa.DataType,
) -> list[tuple[str, pa.DataType, str]]:
    return [
        ("top-level", leaf_type, COLUMN_NAME),
        ("list-item", wrap_in_list(leaf_type), COLUMN_NAME),
        ("struct-field", wrap_in_struct(leaf_type), f"{COLUMN_NAME}.a"),
        (
            "struct-field-beside-a-null-backed-field",
            pa.struct([("nothing", NULL_BACKED_EXTENSION), ("wrapped", leaf_type)]),
            f"{COLUMN_NAME}.wrapped",
        ),
    ]


REJECTED_WRAPPED_NULL_EXTENSIONS = [
    pytest.param(leaf_type, arrow_type, expected_path, id=f"{leaf_id}-{case_id}")
    for leaf_id, leaf_type in [
        ("extension-over-null-backed-extension", EXTENSION_OVER_NULL_BACKED_EXTENSION),
        ("extension-over-null-dictionary", EXTENSION_OVER_NULL_DICTIONARY),
    ]
    for case_id, arrow_type, expected_path in rejected_position_cases(leaf_type)
]

NULL_BACKED_EXTENSION_DICTIONARY_MAPPINGS = [
    pytest.param(DICTIONARY_OF_NULL_BACKED_EXTENSION, NULL_TYPE, id="top-level"),
    pytest.param(
        wrap_in_list(DICTIONARY_OF_NULL_BACKED_EXTENSION), VOID_ARRAY, id="list-item"
    ),
    pytest.param(
        wrap_in_struct(DICTIONARY_OF_NULL_BACKED_EXTENSION),
        hive_struct(("a", NULL_TYPE)),
        id="struct-field",
    ),
    pytest.param(
        wrap_in_map(DICTIONARY_OF_NULL_BACKED_EXTENSION),
        MapType(STRING_TYPE, NULL_TYPE),
        id="map-item",
    ),
]


class TestArrowTypeMapperWrappedNullBackedExtensions:
    @pytest.mark.parametrize(
        ("leaf_type", "arrow_type", "expected_path"), REJECTED_WRAPPED_NULL_EXTENSIONS
    )
    def test_rejects_an_extension_that_does_not_store_the_null_type_directly(
        self, leaf_type: pa.DataType, arrow_type: pa.DataType, expected_path: str
    ) -> None:
        message = mapping_rejection_message(arrow_type)

        assert (
            message == f"unsupported arrow type {leaf_type} in column {expected_path}"
        )

    @pytest.mark.parametrize(
        ("arrow_type", "hive_type"), NULL_BACKED_EXTENSION_DICTIONARY_MAPPINGS
    )
    def test_maps_a_dictionary_of_an_extension_over_the_null_type_to_the_bottom_type(
        self, arrow_type: pa.DataType, hive_type: HiveType
    ) -> None:
        mapped_type = TYPE_MAPPER.hive_type_of(arrow_type, COLUMN_NAME)

        assert mapped_type == hive_type


class TestPyArrowFooterDecoderNullBackedExtensions:
    @pytest.mark.parametrize("store_schema", [True, False])
    @pytest.mark.parametrize("rows", [0, 3])
    def test_decodes_a_column_of_an_extension_over_the_null_type_as_the_bottom_type(
        self, rows: int, store_schema: bool
    ) -> None:
        table = pa.table({COLUMN_NAME: extension_array(NULL_BACKED_EXTENSION, rows)})

        footer = DECODER.decode(footer_bytes_of(table, store_schema=store_schema))

        assert footer == ParquetFooter(Schema((Column(COLUMN_NAME, NULL_TYPE),)), rows)

    @pytest.mark.parametrize("store_schema", [True, False])
    def test_keeps_columns_over_the_null_type_in_file_order_with_lowercased_names(
        self, store_schema: bool
    ) -> None:
        table = pa.table(
            {
                "Alpha": pa.array([1, 2], type=pa.int32()),
                "Mystery": extension_array(NULL_BACKED_EXTENSION, 2),
                "Omega": pa.array(["x", "y"]),
            }
        )

        footer = DECODER.decode(footer_bytes_of(table, store_schema=store_schema))

        assert footer.schema == Schema(
            (
                Column.of("alpha", "int"),
                Column("mystery", NULL_TYPE),
                Column.of("omega", "string"),
            )
        )

    def test_rejects_a_column_of_an_extension_over_another_storage_type(self) -> None:
        table = pa.table({"clock": extension_array(INT64_BACKED_EXTENSION, 2)})

        message = rejection_message(table)

        assert "unsupported arrow type extension<arrow.opaque" in message
        assert "clock" in message

    def test_rejects_an_unsupported_extension_column_beside_one_over_the_null_type(
        self,
    ) -> None:
        table = pa.table(
            {
                "mystery": extension_array(NULL_BACKED_EXTENSION, 2),
                "clock": extension_array(INT64_BACKED_EXTENSION, 2),
            }
        )

        message = rejection_message(table)

        assert "unsupported arrow type extension<arrow.opaque" in message
        assert "clock" in message
        assert "mystery" not in message
