import re
from collections.abc import Sequence
from dataclasses import fields, is_dataclass
from enum import StrEnum
from inspect import signature
from time import perf_counter

import pytest
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    CharType,
    DecimalType,
    HiveType,
    HiveTypeError,
    HiveTypeParser,
    MapType,
    NullType,
    PrimitiveType,
    StructField,
    StructType,
)
from hypothesis import given, settings
from hypothesis import strategies as st


class EntryPoint(StrEnum):
    PARSE = "parse"
    PARSE_EVIDENCE = "parse_evidence"


ENTRY_POINTS = list(EntryPoint)


def parse_with(entry_point: EntryPoint, text: str) -> HiveType:
    parser = HiveTypeParser()
    match entry_point:
        case EntryPoint.PARSE:
            return parser.parse(text)
        case EntryPoint.PARSE_EVIDENCE:
            return parser.parse_evidence(text)


BASIC_MALFORMED_TEXTS = [
    "",
    "unknown",
    "array<int",
    "map<string>",
    "struct<a int>",
    "decimal(x,1)",
    "int>",
    "struct<a:int,>",
    "decimal(39,0)",
    "decimal(5,6)",
    "varchar(0)",
]


class TestHiveTypeParser:
    def setup_method(self) -> None:
        self.parser = HiveTypeParser()

    @pytest.mark.parametrize(
        "text",
        [
            "boolean",
            "tinyint",
            "smallint",
            "int",
            "bigint",
            "float",
            "double",
            "string",
            "binary",
            "date",
            "timestamp",
        ],
    )
    def test_parses_primitives(self, text: str) -> None:
        assert self.parser.parse(text) == PrimitiveType(text)

    def test_normalises_case_whitespace_and_aliases(self) -> None:
        assert self.parser.parse("  INTEGER ") == PrimitiveType("int")
        assert self.parser.parse("Array< BIGINT >") == ArrayType(
            PrimitiveType("bigint")
        )

    def test_parses_parameterised_types(self) -> None:
        assert self.parser.parse("decimal(38,10)") == DecimalType(38, 10)
        assert self.parser.parse("decimal") == DecimalType(10, 0)
        assert self.parser.parse("varchar(255)") == CharType("varchar", 255)
        assert self.parser.parse("char(2)") == CharType("char", 2)

    def test_parses_nested_struct_preserving_field_case(self) -> None:
        parsed = self.parser.parse(
            "array<struct<sortConfigName:string,finalScore:double,tags:map<string,array<int>>>>"
        )

        assert parsed == ArrayType(
            StructType(
                (
                    StructField("sortConfigName", PrimitiveType("string")),
                    StructField("finalScore", PrimitiveType("double")),
                    StructField(
                        "tags",
                        MapType(
                            PrimitiveType("string"), ArrayType(PrimitiveType("int"))
                        ),
                    ),
                )
            )
        )

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", BASIC_MALFORMED_TEXTS)
    def test_rejects_malformed(self, entry_point: EntryPoint, text: str) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)


class TestRendering:
    def test_renders_canonical_text(self) -> None:
        hive_type = StructType(
            (
                StructField("compCode", PrimitiveType("string")),
                StructField("price", DecimalType(12, 2)),
                StructField(
                    "tags",
                    MapType(
                        PrimitiveType("string"), ArrayType(CharType("varchar", 10))
                    ),
                ),
            )
        )

        assert (
            hive_type.render()
            == "struct<compCode:string,price:decimal(12,2),tags:map<string,array<varchar(10)>>>"
        )

    def test_struct_field_lookup_is_case_insensitive(self) -> None:
        struct = StructType((StructField("compCode", PrimitiveType("string")),))

        assert struct.field("COMPCODE") == StructField(
            "compCode", PrimitiveType("string")
        )
        assert struct.field("missing") is None


primitive_names = st.sampled_from(
    ["boolean", "int", "bigint", "double", "string", "date", "timestamp", "binary"]
)
field_names = st.one_of(
    st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,10}", fullmatch=True),
    st.sampled_from(["void", "Void", "VOID", "null"]),
)


def decimal_types() -> st.SearchStrategy[HiveType]:
    return st.integers(min_value=1, max_value=38).flatmap(
        lambda precision: st.integers(min_value=0, max_value=precision).map(
            lambda scale: DecimalType(precision, scale)
        )
    )


def hive_types() -> st.SearchStrategy[HiveType]:
    leaves: st.SearchStrategy[HiveType] = st.one_of(
        primitive_names.map(PrimitiveType), decimal_types()
    )

    def extend(children: st.SearchStrategy[HiveType]) -> st.SearchStrategy[HiveType]:
        return st.one_of(
            children.map(ArrayType),
            st.tuples(primitive_names.map(PrimitiveType), children).map(
                lambda pair: MapType(pair[0], pair[1])
            ),
            st.lists(
                st.tuples(field_names, children),
                min_size=1,
                max_size=4,
                unique_by=lambda item: item[0].lower(),
            ).map(
                lambda fields: StructType(
                    tuple(StructField(name, child) for name, child in fields)
                )
            ),
        )

    return st.recursive(leaves, extend, max_leaves=12)


@given(hive_types())
def test_render_then_parse_round_trips(hive_type: HiveType) -> None:
    assert HiveTypeParser().parse(hive_type.render()) == hive_type


ALL_PRIMITIVE_NAMES = [
    "boolean",
    "tinyint",
    "smallint",
    "int",
    "bigint",
    "float",
    "double",
    "string",
    "binary",
    "date",
    "timestamp",
]


class TestPrimitiveTypeValidation:
    @pytest.mark.parametrize("name", ALL_PRIMITIVE_NAMES)
    def test_accepts_every_canonical_name(self, name: str) -> None:
        primitive = PrimitiveType(name)

        assert primitive.name == name
        assert primitive.render() == name

    @pytest.mark.parametrize(
        "name",
        ["Int", "STRING", "integer", "long", "foo", "", " int", "decimal", "array"],
    )
    def test_rejects_names_that_are_not_canonical(self, name: str) -> None:
        with pytest.raises(HiveTypeError):
            PrimitiveType(name)


INVALID_STRUCT_TEXTS = [
    "struct<>",
    "struct<a:int,A:string>",
    "struct<x:struct<id:int,ID:int>>",
    "array<struct<sku:string,Sku:string>>",
]


class TestStructTypeValidation:
    def test_rejects_a_struct_without_fields(self) -> None:
        with pytest.raises(HiveTypeError):
            StructType(())

    @pytest.mark.parametrize(
        ("first", "second"),
        [("sku", "SKU"), ("a", "a"), ("orderId", "ORDERID"), ("Id", "iD")],
    )
    def test_rejects_field_names_that_collide_ignoring_case(
        self, first: str, second: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            StructType(
                (
                    StructField(first, PrimitiveType("string")),
                    StructField(second, PrimitiveType("int")),
                )
            )

    def test_accepts_distinct_field_names(self) -> None:
        struct = StructType(
            (
                StructField("sku", PrimitiveType("string")),
                StructField("skuType", PrimitiveType("string")),
            )
        )

        assert struct.render() == "struct<sku:string,skuType:string>"

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", INVALID_STRUCT_TEXTS)
    def test_parser_surfaces_invalid_structs_as_hive_type_errors(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)


MALFORMED_TYPE_TEXTS = [
    "   ",
    "array<int>>",
    "array<>",
    "map<string,int,int>",
    "int int",
    "char",
    "varchar()",
    "decimal()",
    "decimal(10,)",
    "int-",
    "struct<:int>",
    "struct<a:>",
    "array<int",
    "map<string,>",
]
MISPLACED_FORMS = {
    "unclosed-char-length": "char(5",
    "unclosed-decimal-precision": "decimal(10",
    "unclosed-decimal-scale": "decimal(10,2",
    "empty-char-length": "char()",
    "zero-char-length": "char(0)",
    "varchar-with-two-parameters": "varchar(2,3)",
    "decimal-with-three-parameters": "decimal(1,2,3)",
    "decimal-without-precision": "decimal(,1)",
    "zero-precision": "decimal(0,0)",
    "parameters-on-an-integer": "int(5)",
    "parameters-on-a-string": "string(5)",
    "map-without-a-value": "map<int>",
    "map-without-a-key": "map<,int>",
    "map-with-three-parameters": "map<int,int,int>",
    "struct-with-a-leading-comma": "struct<,a:int>",
    "struct-without-fields": "struct<>",
    "field-with-a-second-colon": "struct<a:int :x>",
    "field-type-with-a-second-colon": "struct<a:b:int>",
    "trailing-name": "array<int> x",
    "trailing-parameters": "array<int>(1)",
    "dollar-field-name": "struct<$:int>",
    "non-ascii-letter-field-name": "struct<\u00e9:int>",
}


class TestHiveTypeParserMalformedInput:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", MALFORMED_TYPE_TEXTS)
    def test_rejects_malformed_types(self, entry_point: EntryPoint, text: str) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(
        "text",
        [pytest.param(text, id=form) for form, text in MISPLACED_FORMS.items()],
    )
    def test_rejects_unclosed_overlong_and_misplaced_forms(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)


class TestHiveTypeParserNormalisation:
    def setup_method(self) -> None:
        self.parser = HiveTypeParser()

    @pytest.mark.parametrize(
        ("alias", "canonical"),
        [
            ("integer", "int"),
            ("long", "bigint"),
            ("short", "smallint"),
            ("byte", "tinyint"),
            ("real", "float"),
        ],
    )
    def test_resolves_primitive_aliases(self, alias: str, canonical: str) -> None:
        assert self.parser.parse(alias) == PrimitiveType(canonical)

    @pytest.mark.parametrize(
        ("text", "rendered"),
        [
            ("STRING", "string"),
            ("Array<INT>", "array<int>"),
            ("MAP<String,BIGINT>", "map<string,bigint>"),
            ("array<LONG>", "array<bigint>"),
            ("DECIMAL(10,2)", "decimal(10,2)"),
            ("VarChar(5)", "varchar(5)"),
            ("CHAR(2)", "char(2)"),
            ("STRUCT<orderId:STRING>", "struct<orderId:string>"),
        ],
    )
    def test_lowercases_type_keywords(self, text: str, rendered: str) -> None:
        assert self.parser.parse(text).render() == rendered

    def test_preserves_nested_field_names_verbatim(self) -> None:
        parsed = self.parser.parse("struct<orderId:string,SKU:string>")

        assert parsed.render() == "struct<orderId:string,SKU:string>"
        assert parsed == StructType(
            (
                StructField("orderId", PrimitiveType("string")),
                StructField("SKU", PrimitiveType("string")),
            )
        )

    def test_tolerates_whitespace_between_tokens(self) -> None:
        spaced = self.parser.parse("struct< a : int , b : array< string > >")

        assert spaced == self.parser.parse("struct<a:int,b:array<string>>")


OUT_OF_RANGE_DECIMAL_TEXTS = ["decimal(0)", "decimal(39)", "decimal(5,6)"]


class TestDecimalBounds:
    @pytest.mark.parametrize(("precision", "scale"), [(1, 0), (38, 0), (38, 38)])
    def test_accepts_boundary_values(self, precision: int, scale: int) -> None:
        decimal = DecimalType(precision, scale)

        assert decimal.render() == f"decimal({precision},{scale})"

    @pytest.mark.parametrize(("precision", "scale"), [(0, 0), (39, 0), (5, 6), (5, -1)])
    def test_rejects_out_of_range_values(self, precision: int, scale: int) -> None:
        with pytest.raises(HiveTypeError):
            DecimalType(precision, scale)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("decimal", DecimalType(10, 0)),
            ("DECIMAL", DecimalType(10, 0)),
            ("decimal(7)", DecimalType(7, 0)),
            ("decimal(7,3)", DecimalType(7, 3)),
            ("decimal( 12 , 2 )", DecimalType(12, 2)),
        ],
    )
    def test_parser_applies_hive_defaults_and_tolerates_whitespace(
        self, entry_point: EntryPoint, text: str, expected: DecimalType
    ) -> None:
        assert parse_with(entry_point, text) == expected

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", OUT_OF_RANGE_DECIMAL_TEXTS)
    def test_parser_rejects_out_of_range_values(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)


all_primitive_names = st.sampled_from(ALL_PRIMITIVE_NAMES)


def char_types() -> st.SearchStrategy[HiveType]:
    lengths = st.integers(min_value=1, max_value=255)

    return st.one_of(
        lengths.map(lambda length: CharType("char", length)),
        lengths.map(lambda length: CharType("varchar", length)),
    )


def extend_hive_types(
    children: st.SearchStrategy[HiveType],
) -> st.SearchStrategy[HiveType]:
    return st.one_of(
        children.map(ArrayType),
        st.tuples(children, children).map(lambda pair: MapType(pair[0], pair[1])),
        st.lists(
            st.tuples(field_names, children),
            min_size=1,
            max_size=4,
            unique_by=lambda item: item[0].lower(),
        ).map(
            lambda entries: StructType(
                tuple(StructField(name, child) for name, child in entries)
            )
        ),
    )


def exhaustive_hive_types() -> st.SearchStrategy[HiveType]:
    leaves: st.SearchStrategy[HiveType] = st.one_of(
        all_primitive_names.map(PrimitiveType), decimal_types(), char_types()
    )

    return st.recursive(leaves, extend_hive_types, max_leaves=12)


def hive_types_with_bottoms() -> st.SearchStrategy[HiveType]:
    leaves: st.SearchStrategy[HiveType] = st.one_of(
        all_primitive_names.map(PrimitiveType),
        decimal_types(),
        char_types(),
        st.just(NULL_TYPE),
    )

    return st.recursive(leaves, extend_hive_types, max_leaves=12)


def with_padded_symbols(text: str) -> str:
    return re.sub(r"([<>(),:])", r" \1 ", text)


class TestParserRoundTrip:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(hive_type=exhaustive_hive_types())
    def test_parsing_rendered_text_gives_back_the_same_type(
        self, entry_point: EntryPoint, hive_type: HiveType
    ) -> None:
        assert parse_with(entry_point, hive_type.render()) == hive_type

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(hive_type=exhaustive_hive_types())
    def test_render_is_idempotent_through_parse(
        self, entry_point: EntryPoint, hive_type: HiveType
    ) -> None:
        rendered = hive_type.render()

        assert parse_with(entry_point, rendered).render() == rendered

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(hive_type=exhaustive_hive_types())
    def test_whitespace_around_symbols_does_not_change_the_type(
        self, entry_point: EntryPoint, hive_type: HiveType
    ) -> None:
        padded = with_padded_symbols(hive_type.render())

        assert parse_with(entry_point, padded) == hive_type


def nested_type_text(depth: int) -> str:
    return "array<map<string,struct<inner:" * depth + "int" + ">>>" * depth


def nested_type(depth: int) -> HiveType:
    nested: HiveType = PrimitiveType("int")
    for _ in range(depth):
        nested = ArrayType(
            MapType(
                PrimitiveType("string"), StructType((StructField("inner", nested),))
            )
        )

    return nested


class TestDeeplyNestedTypes:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_parses_twenty_levels_of_containers(self, entry_point: EntryPoint) -> None:
        parsed = parse_with(entry_point, nested_type_text(20))

        assert parsed == nested_type(20)

    def test_renders_twenty_levels_of_containers(self) -> None:
        assert nested_type(20).render() == nested_type_text(20)


class TestStructFieldNamesThatLookLikeKeywords:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(
        "name",
        [
            "map",
            "struct",
            "array",
            "decimal",
            "int",
            "string",
            "Map",
            "ARRAY",
            "void",
            "VOID",
        ],
    )
    def test_parses_keywords_as_field_names_at_every_level(
        self, entry_point: EntryPoint, name: str
    ) -> None:
        text = f"struct<{name}:int,other:struct<{name}:string>>"

        parsed = parse_with(entry_point, text)

        assert parsed == StructType(
            (
                StructField(name, PrimitiveType("int")),
                StructField(
                    "other",
                    StructType((StructField(name, PrimitiveType("string")),)),
                ),
            )
        )
        assert parsed.render() == text


class TestAliasesInsideContainers:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(
        ("text", "rendered"),
        [
            (
                "struct<a:LONG,b:map<BYTE,real>>",
                "struct<a:bigint,b:map<tinyint,float>>",
            ),
            ("map<Short,array<Integer>>", "map<smallint,array<int>>"),
        ],
    )
    def test_resolves_aliases_at_every_position(
        self, entry_point: EntryPoint, text: str, rendered: str
    ) -> None:
        assert parse_with(entry_point, text).render() == rendered


TOO_LONG_NUMBER_TEXT = f"varchar({'9' * 5000})"


class TestHiveTypeParserErrorContract:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_rejects_numbers_too_long_to_convert_as_hive_type_errors(
        self, entry_point: EntryPoint
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, TOO_LONG_NUMBER_TEXT)


type_fragments = st.sampled_from(
    [
        "array",
        "map",
        "struct",
        "decimal",
        "varchar",
        "char",
        "int",
        "string",
        "a",
        "B",
        "10",
        "0",
        "<",
        ">",
        "(",
        ")",
        ",",
        ":",
        " ",
    ]
)


class TestHiveTypeParserOnArbitraryFragments:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(text=st.lists(type_fragments, max_size=16).map("".join))
    def test_rejects_with_hive_type_errors_or_returns_a_renderable_type(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        try:
            parsed = parse_with(entry_point, text)
        except HiveTypeError:
            return

        assert parse_with(entry_point, parsed.render()) == parsed


NESTING_LIMIT = 100
NESTING_MESSAGE = r"(?i)nest"
DEEP_LEVELS = 100_000
LINEAR_TIME_BUDGET_SECONDS = 2.0


class NestingConstructor(StrEnum):
    ARRAY_ELEMENT = "array-element"
    MAP_VALUE = "map-value"
    MAP_KEY = "map-key"
    STRUCT_FIELD = "struct-field"
    STRUCT_FIELD_BESIDE_SIBLING = "struct-field-beside-sibling"


OPENINGS = {
    NestingConstructor.ARRAY_ELEMENT: "array<",
    NestingConstructor.MAP_VALUE: "map<string,",
    NestingConstructor.MAP_KEY: "map<",
    NestingConstructor.STRUCT_FIELD: "struct<field:",
    NestingConstructor.STRUCT_FIELD_BESIDE_SIBLING: "struct<field:",
}
CLOSINGS = {
    NestingConstructor.ARRAY_ELEMENT: ">",
    NestingConstructor.MAP_VALUE: ">",
    NestingConstructor.MAP_KEY: ",string>",
    NestingConstructor.STRUCT_FIELD: ">",
    NestingConstructor.STRUCT_FIELD_BESIDE_SIBLING: ",other:string>",
}
ARRAYS_ONLY = (NestingConstructor.ARRAY_ELEMENT,)
CHAIN_PATTERNS = [
    *(
        pytest.param((constructor,), id=constructor.value)
        for constructor in NestingConstructor
    ),
    pytest.param(tuple(NestingConstructor), id="mixed"),
]
NESTING_DEFINITION = [
    pytest.param("int", 0, id="primitive"),
    pytest.param("decimal(10,2)", 0, id="decimal"),
    pytest.param("varchar(5)", 0, id="varchar"),
    pytest.param("array<int>", 1, id="array"),
    pytest.param("map<string,int>", 1, id="map"),
    pytest.param("struct<a:int>", 1, id="struct"),
    pytest.param("array<array<int>>", 2, id="array-in-array"),
    pytest.param("map<array<int>,string>", 2, id="array-in-map-key"),
    pytest.param("map<string,array<int>>", 2, id="array-in-map-value"),
    pytest.param("map<array<int>,array<array<int>>>", 3, id="map-deeper-side"),
    pytest.param(
        "struct<a:int,b:array<int>,c:struct<d:int>>", 2, id="struct-deepest-field"
    ),
    pytest.param("struct<a:map<string,array<int>>>", 3, id="struct-map-array"),
    pytest.param(
        "array<struct<a:int,b:struct<c:array<int>>>>", 4, id="four-different-levels"
    ),
]


def constructor_chain_text(
    constructors: Sequence[NestingConstructor], innermost: str = "int"
) -> str:
    openings = "".join(OPENINGS[constructor] for constructor in constructors)
    closings = "".join(CLOSINGS[constructor] for constructor in reversed(constructors))

    return openings + innermost + closings


def enclose(constructor: NestingConstructor, inner: HiveType) -> HiveType:
    match constructor:
        case NestingConstructor.ARRAY_ELEMENT:
            return ArrayType(inner)
        case NestingConstructor.MAP_VALUE:
            return MapType(PrimitiveType("string"), inner)
        case NestingConstructor.MAP_KEY:
            return MapType(inner, PrimitiveType("string"))
        case NestingConstructor.STRUCT_FIELD:
            return StructType((StructField("field", inner),))
        case NestingConstructor.STRUCT_FIELD_BESIDE_SIBLING:
            return StructType(
                (
                    StructField("field", inner),
                    StructField("other", PrimitiveType("string")),
                )
            )


def constructor_chain_type(
    constructors: Sequence[NestingConstructor], innermost: HiveType
) -> HiveType:
    hive_type = innermost
    for constructor in reversed(constructors):
        hive_type = enclose(constructor, hive_type)

    return hive_type


def repeating(
    pattern: Sequence[NestingConstructor], levels: int
) -> list[NestingConstructor]:
    return [pattern[level % len(pattern)] for level in range(levels)]


def seconds_to_reject(entry_point: EntryPoint, text: str) -> float:
    started = perf_counter()
    with pytest.raises(HiveTypeError):
        parse_with(entry_point, text)

    return perf_counter() - started


class TestTypeNestingDefinition:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(("text", "nesting"), NESTING_DEFINITION)
    def test_accepts_a_type_that_uses_exactly_the_whole_budget(
        self, entry_point: EntryPoint, text: str, nesting: int
    ) -> None:
        arrays = repeating(ARRAYS_ONLY, NESTING_LIMIT - nesting)
        full = constructor_chain_text(arrays, text)

        assert parse_with(entry_point, full).render() == full

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize(("text", "nesting"), NESTING_DEFINITION)
    def test_rejects_a_type_that_exceeds_the_budget_by_one_level(
        self, entry_point: EntryPoint, text: str, nesting: int
    ) -> None:
        arrays = repeating(ARRAYS_ONLY, NESTING_LIMIT + 1 - nesting)
        over = constructor_chain_text(arrays, text)

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            parse_with(entry_point, over)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_counts_the_deepest_path_rather_than_every_constructor(
        self, entry_point: EntryPoint
    ) -> None:
        branch = constructor_chain_text(repeating(ARRAYS_ONLY, 60))
        text = f"map<{branch},{branch}>"

        assert parse_with(entry_point, text).render() == text

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_does_not_count_sibling_fields(self, entry_point: EntryPoint) -> None:
        fields = ",".join(f"f{index}:array<int>" for index in range(200))
        text = f"struct<{fields}>"

        assert parse_with(entry_point, text).render() == text


class TestTypeNestingLimit:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("pattern", CHAIN_PATTERNS)
    def test_accepts_nesting_of_exactly_the_limit(
        self, entry_point: EntryPoint, pattern: tuple[NestingConstructor, ...]
    ) -> None:
        text = constructor_chain_text(repeating(pattern, NESTING_LIMIT))

        assert parse_with(entry_point, text).render() == text

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("pattern", CHAIN_PATTERNS)
    def test_rejects_nesting_one_level_above_the_limit(
        self, entry_point: EntryPoint, pattern: tuple[NestingConstructor, ...]
    ) -> None:
        text = constructor_chain_text(repeating(pattern, NESTING_LIMIT + 1))

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            parse_with(entry_point, text)

    def test_parses_again_after_rejecting_a_type_that_is_too_deep(self) -> None:
        parser = HiveTypeParser()
        too_deep = constructor_chain_text(repeating(ARRAYS_ONLY, NESTING_LIMIT + 1))
        at_limit = constructor_chain_text(repeating(ARRAYS_ONLY, NESTING_LIMIT))
        with pytest.raises(HiveTypeError):
            parser.parse(too_deep)

        assert parser.parse(at_limit).render() == at_limit

    def test_reads_evidence_again_after_rejecting_a_type_that_is_too_deep(self) -> None:
        parser = HiveTypeParser()
        too_deep = constructor_chain_text(repeating(ARRAYS_ONLY, NESTING_LIMIT + 1))
        at_limit = constructor_chain_text(repeating(ARRAYS_ONLY, NESTING_LIMIT))
        with pytest.raises(HiveTypeError):
            parser.parse_evidence(too_deep)

        assert parser.parse_evidence(at_limit).render() == at_limit


class TestDeepInputRejection:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("constructor", list(NestingConstructor))
    def test_reports_the_nesting_of_a_hundred_thousand_levels(
        self, entry_point: EntryPoint, constructor: NestingConstructor
    ) -> None:
        text = constructor_chain_text([constructor] * DEEP_LEVELS)

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            parse_with(entry_point, text)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("constructor", list(NestingConstructor))
    def test_rejects_a_hundred_thousand_levels_in_linear_time(
        self, entry_point: EntryPoint, constructor: NestingConstructor
    ) -> None:
        text = constructor_chain_text([constructor] * DEEP_LEVELS)

        assert seconds_to_reject(entry_point, text) < LINEAR_TIME_BUDGET_SECONDS

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("constructor", list(NestingConstructor))
    def test_rejects_huge_unterminated_input_in_linear_time(
        self, entry_point: EntryPoint, constructor: NestingConstructor
    ) -> None:
        text = OPENINGS[constructor] * DEEP_LEVELS

        assert seconds_to_reject(entry_point, text) < LINEAR_TIME_BUDGET_SECONDS


nesting_constructors = st.sampled_from(list(NestingConstructor))
nesting_innermost_types: st.SearchStrategy[HiveType] = st.one_of(
    all_primitive_names.map(PrimitiveType), decimal_types(), char_types()
)


def constructor_chains(
    fewest_levels: int, most_levels: int
) -> st.SearchStrategy[list[NestingConstructor]]:
    return st.integers(min_value=fewest_levels, max_value=most_levels).flatmap(
        lambda levels: st.lists(nesting_constructors, min_size=levels, max_size=levels)
    )


class TestNestedTypeProperties:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @settings(max_examples=40)
    @given(
        chain=constructor_chains(0, NESTING_LIMIT), innermost=nesting_innermost_types
    )
    def test_render_then_parse_round_trips_up_to_the_limit(
        self,
        entry_point: EntryPoint,
        chain: list[NestingConstructor],
        innermost: HiveType,
    ) -> None:
        hive_type = constructor_chain_type(chain, innermost)

        assert parse_with(entry_point, hive_type.render()) == hive_type

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @settings(max_examples=40)
    @given(
        chain=constructor_chains(NESTING_LIMIT + 1, 2 * NESTING_LIMIT),
        innermost=nesting_innermost_types,
    )
    def test_rejects_every_chain_above_the_limit(
        self,
        entry_point: EntryPoint,
        chain: list[NestingConstructor],
        innermost: HiveType,
    ) -> None:
        text = constructor_chain_text(chain, innermost.render())

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            parse_with(entry_point, text)


ASCII_WHITESPACE = [
    pytest.param(" ", id="space"),
    pytest.param("\t", id="tab"),
    pytest.param("\n", id="line-feed"),
    pytest.param("\r", id="carriage-return"),
    pytest.param("\f", id="form-feed"),
    pytest.param("\v", id="vertical-tab"),
]
NON_ASCII_WHITESPACE = [
    pytest.param("\u00a0", id="no-break-space"),
    pytest.param("\u2003", id="em-space"),
    pytest.param("\u3000", id="ideographic-space"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
    pytest.param("\u0085", id="next-line"),
]
WHITESPACE_PLACEMENTS = [
    pytest.param("{}int", id="before-the-type"),
    pytest.param("int{}", id="after-the-type"),
    pytest.param("array<{}int>", id="after-an-opening-bracket"),
    pytest.param("array<int{}>", id="before-a-closing-bracket"),
    pytest.param("map<string{},int>", id="before-a-comma"),
    pytest.param("map<string,{}int>", id="after-a-comma"),
    pytest.param("decimal{}(10,2)", id="before-an-opening-parenthesis"),
    pytest.param("decimal({}10,2)", id="before-the-precision"),
    pytest.param("decimal(10,{}2)", id="before-the-scale"),
    pytest.param("decimal(10,2{})", id="after-the-scale"),
    pytest.param("struct<a{}:int>", id="before-a-colon"),
    pytest.param("struct<a:{}int>", id="after-a-colon"),
]
NON_ASCII_DIGIT_TYPES = [
    pytest.param("char(\u0663)", id="arabic-indic-char-length"),
    pytest.param("varchar(\u0661\u0660)", id="arabic-indic-varchar-length"),
    pytest.param("decimal(\u0661\u0660,\u0662)", id="arabic-indic-precision-and-scale"),
    pytest.param("decimal(10,\u0662)", id="arabic-indic-scale"),
    pytest.param("char(\uff11\uff10)", id="full-width-char-length"),
    pytest.param("decimal(\uff11\uff10)", id="full-width-precision"),
    pytest.param("char(1\u0663)", id="ascii-digit-then-arabic-indic-digit"),
    pytest.param("char(\u06631)", id="arabic-indic-digit-then-ascii-digit"),
    pytest.param("varchar(\u0967)", id="devanagari-varchar-length"),
    pytest.param("struct<a:decimal(10,\u0662)>", id="nested-arabic-indic-scale"),
]
ASCII_WHITESPACE_CHARACTERS = " \t\n\r\f\v"
non_ascii_characters = st.one_of(
    st.characters(min_codepoint=128, categories=("Nd", "Zs", "Zl", "Zp", "Cc")),
    st.characters(min_codepoint=128),
)


def padded_with(padding: str, text: str) -> str:
    return padding + re.sub(r"([<>(),:])", rf"{padding}\1{padding}", text) + padding


@st.composite
def type_texts_with_a_non_ascii_character(draw: st.DrawFn) -> str:
    rendered = draw(exhaustive_hive_types()).render()
    position = draw(st.integers(min_value=0, max_value=len(rendered)))
    character = draw(non_ascii_characters)

    return rendered[:position] + character + rendered[position:]


class TestHiveTypeParserAsciiWhitespace:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("template", WHITESPACE_PLACEMENTS)
    @pytest.mark.parametrize("whitespace", ASCII_WHITESPACE)
    def test_accepts_ascii_whitespace_between_tokens(
        self, entry_point: EntryPoint, template: str, whitespace: str
    ) -> None:
        parsed = parse_with(entry_point, template.format(whitespace))

        assert parsed == parse_with(entry_point, template.format(""))

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(
        hive_type=exhaustive_hive_types(),
        padding=st.text(alphabet=ASCII_WHITESPACE_CHARACTERS, max_size=3),
    )
    def test_any_ascii_whitespace_around_symbols_does_not_change_the_type(
        self, entry_point: EntryPoint, hive_type: HiveType, padding: str
    ) -> None:
        padded = padded_with(padding, hive_type.render())

        assert parse_with(entry_point, padded) == hive_type


class TestHiveTypeParserAsciiOnly:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("template", WHITESPACE_PLACEMENTS)
    @pytest.mark.parametrize("whitespace", NON_ASCII_WHITESPACE)
    def test_rejects_non_ascii_whitespace_between_tokens(
        self, entry_point: EntryPoint, template: str, whitespace: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, template.format(whitespace))

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", NON_ASCII_DIGIT_TYPES)
    def test_rejects_non_ascii_digits_in_type_parameters(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @given(text=type_texts_with_a_non_ascii_character())
    def test_never_parses_a_type_text_containing_a_non_ascii_character(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)


PARSER = HiveTypeParser()
STRING_TYPE = PrimitiveType("string")
INTEGER_TYPE = PrimitiveType("int")
DOUBLE_TYPE = PrimitiveType("double")


def struct_of(**field_types: HiveType) -> StructType:
    return StructType(
        tuple(StructField(name, hive_type) for name, hive_type in field_types.items())
    )


def field_if_typed(name: str, projected: HiveType | None) -> tuple[StructField, ...]:
    if projected is None:
        return ()

    return (StructField(name, projected),)


OTHER_TYPES = [
    pytest.param(STRING_TYPE, id="primitive"),
    pytest.param(DecimalType(10, 0), id="decimal"),
    pytest.param(CharType("char", 1), id="char"),
    pytest.param(ArrayType(NULL_TYPE), id="array-of-bottoms"),
    pytest.param(MapType(NULL_TYPE, NULL_TYPE), id="map-of-bottoms"),
    pytest.param(struct_of(note=NULL_TYPE), id="struct-of-bottoms"),
]
NULL_TYPE_IN_CONTAINERS = [
    pytest.param(ArrayType(NULL_TYPE), "array<void>", id="array-element"),
    pytest.param(MapType(NULL_TYPE, STRING_TYPE), "map<void,string>", id="map-key"),
    pytest.param(MapType(STRING_TYPE, NULL_TYPE), "map<string,void>", id="map-value"),
    pytest.param(
        MapType(NULL_TYPE, NULL_TYPE), "map<void,void>", id="map-key-and-value"
    ),
    pytest.param(struct_of(note=NULL_TYPE), "struct<note:void>", id="struct-field"),
    pytest.param(
        struct_of(sku=STRING_TYPE, event_time=NULL_TYPE),
        "struct<sku:string,event_time:void>",
        id="struct-field-beside-a-typed-field",
    ),
    pytest.param(
        ArrayType(struct_of(payload=ArrayType(NULL_TYPE))),
        "array<struct<payload:array<void>>>",
        id="deeply-nested",
    ),
]
UNPARSEABLE_BOTTOM_TEXTS = [
    "void",
    "VOID",
    "Void",
    " void ",
    "null",
    "NULL",
    "array<void>",
    "array<null>",
    "map<string,void>",
    "map<void,string>",
    "map<void,void>",
    "struct<note:void>",
    "struct<note:null>",
    "struct<sku:string,note:void>",
    "array<struct<payload:array<void>>>",
]


class TestNullType:
    def test_renders_as_void(self) -> None:
        assert NULL_TYPE.render() == "void"

    def test_the_module_constant_is_a_null_type_and_a_hive_type(self) -> None:
        assert isinstance(NULL_TYPE, NullType)
        assert isinstance(NULL_TYPE, HiveType)

    def test_is_a_slotted_dataclass_without_fields(self) -> None:
        assert is_dataclass(NullType)
        assert fields(NullType) == ()
        assert vars(NullType)["__slots__"] == ()

    def test_all_instances_are_equal(self) -> None:
        assert NullType() == NullType()
        assert NullType() == NULL_TYPE

    def test_all_instances_hash_equal(self) -> None:
        assert hash(NullType()) == hash(NULL_TYPE)
        assert {NullType(), NULL_TYPE, NullType()} == {NULL_TYPE}

    @pytest.mark.parametrize("other", OTHER_TYPES)
    def test_differs_from_every_other_type(self, other: HiveType) -> None:
        assert other != NULL_TYPE
        assert other.render() != NULL_TYPE.render()

    @pytest.mark.parametrize(("hive_type", "rendered"), NULL_TYPE_IN_CONTAINERS)
    def test_may_appear_anywhere_a_type_may_appear(
        self, hive_type: HiveType, rendered: str
    ) -> None:
        assert hive_type.render() == rendered

    def test_containers_of_null_types_compare_and_hash_by_value(self) -> None:
        first = ArrayType(NullType())
        second = ArrayType(NULL_TYPE)

        assert first == second
        assert hash(first) == hash(second)
        assert struct_of(note=NullType()) == struct_of(note=NULL_TYPE)


class TestNullTypeIsNotParseable:
    @pytest.mark.parametrize("text", UNPARSEABLE_BOTTOM_TEXTS)
    def test_rejects_the_type_in_every_position(self, text: str) -> None:
        with pytest.raises(HiveTypeError):
            PARSER.parse(text)

    @pytest.mark.parametrize(
        ("text", "offending_word"),
        [
            ("void", "void"),
            ("VOID", "VOID"),
            (" void ", "void"),
            ("Void", "Void"),
            ("array<void>", "void"),
            ("map<string,void>", "void"),
            ("map<void,string>", "void"),
            ("struct<a:void>", "void"),
            ("struct<void:void>", "void"),
            ("struct<a:int,b:array<VOID>>", "VOID"),
            ("null", "null"),
            ("array<NULL>", "NULL"),
        ],
    )
    def test_names_the_offending_word_as_an_unknown_type(
        self, text: str, offending_word: str
    ) -> None:
        with pytest.raises(HiveTypeError) as raised:
            PARSER.parse(text)

        assert str(raised.value) == f"unknown type {offending_word!r}"

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("name", ["void", "null", "VOID", "Null"])
    def test_still_parses_the_words_as_struct_field_names(
        self, entry_point: EntryPoint, name: str
    ) -> None:
        text = f"struct<{name}:int,other:string>"

        parsed = parse_with(entry_point, text)

        assert parsed == struct_of(**{name: INTEGER_TYPE, "other": STRING_TYPE})
        assert parsed.render() == text

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_reads_a_struct_field_named_void_as_a_field_not_a_type(
        self, entry_point: EntryPoint
    ) -> None:
        parsed = parse_with(entry_point, "struct<void:bigint>")

        assert parsed == struct_of(void=PrimitiveType("bigint"))
        assert parsed.contains_bottom is False


BOTTOM_CONTAINING_TYPES = [
    pytest.param(NULL_TYPE, id="the-bottom-itself"),
    pytest.param(ArrayType(NULL_TYPE), id="array-element"),
    pytest.param(ArrayType(ArrayType(NULL_TYPE)), id="nested-array-element"),
    pytest.param(MapType(NULL_TYPE, STRING_TYPE), id="map-key"),
    pytest.param(MapType(STRING_TYPE, NULL_TYPE), id="map-value"),
    pytest.param(MapType(ArrayType(NULL_TYPE), STRING_TYPE), id="inside-a-map-key"),
    pytest.param(struct_of(note=NULL_TYPE), id="only-struct-field"),
    pytest.param(
        struct_of(sku=STRING_TYPE, note=NULL_TYPE, quantity=INTEGER_TYPE),
        id="one-of-several-struct-fields",
    ),
    pytest.param(
        ArrayType(
            struct_of(
                payload=MapType(STRING_TYPE, struct_of(sku=STRING_TYPE, note=NULL_TYPE))
            )
        ),
        id="deep-inside-containers",
    ),
]
BOTTOM_FREE_TYPES = [
    *(pytest.param(PrimitiveType(name), id=name) for name in ALL_PRIMITIVE_NAMES),
    pytest.param(DecimalType(12, 2), id="decimal"),
    pytest.param(CharType("varchar", 10), id="varchar"),
    pytest.param(ArrayType(STRING_TYPE), id="array"),
    pytest.param(MapType(STRING_TYPE, INTEGER_TYPE), id="map"),
    pytest.param(struct_of(sku=STRING_TYPE, quantity=INTEGER_TYPE), id="struct"),
    pytest.param(struct_of(void=INTEGER_TYPE, null=STRING_TYPE), id="void-field-names"),
    pytest.param(
        ArrayType(MapType(STRING_TYPE, struct_of(payload=ArrayType(DOUBLE_TYPE)))),
        id="nested",
    ),
]


class TestContainsBottom:
    @pytest.mark.parametrize("hive_type", BOTTOM_CONTAINING_TYPES)
    def test_is_true_when_a_null_type_appears_anywhere(
        self, hive_type: HiveType
    ) -> None:
        assert hive_type.contains_bottom is True

    @pytest.mark.parametrize("hive_type", BOTTOM_FREE_TYPES)
    def test_is_false_without_a_null_type(self, hive_type: HiveType) -> None:
        assert hive_type.contains_bottom is False

    @given(exhaustive_hive_types())
    def test_is_false_for_every_parseable_type(self, hive_type: HiveType) -> None:
        assert hive_type.contains_bottom is False

    @given(hive_types_with_bottoms())
    def test_is_true_after_a_null_type_is_placed_beside_any_type(
        self, hive_type: HiveType
    ) -> None:
        wrapped = ArrayType(struct_of(payload=hive_type, event_time=NULL_TYPE))

        assert wrapped.contains_bottom is True

    @given(hive_types_with_bottoms())
    def test_containers_report_exactly_what_their_children_report(
        self, hive_type: HiveType
    ) -> None:
        reported = hive_type.contains_bottom

        assert ArrayType(hive_type).contains_bottom is reported
        assert MapType(STRING_TYPE, hive_type).contains_bottom is reported
        assert MapType(hive_type, STRING_TYPE).contains_bottom is reported
        assert struct_of(sku=STRING_TYPE, payload=hive_type).contains_bottom is reported

    @given(hive_types_with_bottoms())
    def test_is_true_exactly_when_the_typed_projection_differs(
        self, hive_type: HiveType
    ) -> None:
        assert hive_type.contains_bottom is (hive_type.typed() != hive_type)


PROJECTS_TO_NOTHING = [
    pytest.param(NULL_TYPE, id="the-bottom-itself"),
    pytest.param(ArrayType(NULL_TYPE), id="array-of-bottoms"),
    pytest.param(ArrayType(ArrayType(NULL_TYPE)), id="array-of-arrays-of-bottoms"),
    pytest.param(MapType(NULL_TYPE, STRING_TYPE), id="map-with-a-bottom-key"),
    pytest.param(MapType(STRING_TYPE, NULL_TYPE), id="map-with-a-bottom-value"),
    pytest.param(MapType(NULL_TYPE, NULL_TYPE), id="map-of-bottoms"),
    pytest.param(
        MapType(ArrayType(NULL_TYPE), STRING_TYPE), id="map-key-projecting-to-nothing"
    ),
    pytest.param(
        MapType(STRING_TYPE, ArrayType(NULL_TYPE)),
        id="map-value-projecting-to-nothing",
    ),
    pytest.param(struct_of(note=NULL_TYPE), id="struct-with-a-bottom-field"),
    pytest.param(
        struct_of(note=NULL_TYPE, event_time=NULL_TYPE), id="struct-of-bottoms"
    ),
    pytest.param(
        struct_of(payload=struct_of(note=NULL_TYPE)), id="struct-of-a-struct-of-bottoms"
    ),
    pytest.param(
        struct_of(payload=ArrayType(NULL_TYPE), tags=MapType(NULL_TYPE, STRING_TYPE)),
        id="struct-of-fields-projecting-to-nothing",
    ),
    pytest.param(
        ArrayType(struct_of(note=NULL_TYPE)), id="array-of-a-struct-of-bottoms"
    ),
    pytest.param(
        MapType(STRING_TYPE, struct_of(note=NULL_TYPE)),
        id="map-of-a-struct-of-bottoms",
    ),
]
PROJECTIONS = [
    pytest.param(
        struct_of(sku=STRING_TYPE, note=NULL_TYPE), "struct<sku:string>", id="last"
    ),
    pytest.param(
        struct_of(note=NULL_TYPE, sku=STRING_TYPE), "struct<sku:string>", id="first"
    ),
    pytest.param(
        struct_of(sku=STRING_TYPE, note=NULL_TYPE, quantity=INTEGER_TYPE),
        "struct<sku:string,quantity:int>",
        id="middle-keeping-the-order",
    ),
    pytest.param(
        struct_of(
            eventTime=NULL_TYPE,
            Sku=STRING_TYPE,
            UNIT_PRICE=DecimalType(10, 2),
            noteText=ArrayType(NULL_TYPE),
            Quantity=INTEGER_TYPE,
        ),
        "struct<Sku:string,UNIT_PRICE:decimal(10,2),Quantity:int>",
        id="field-names-verbatim",
    ),
    pytest.param(
        struct_of(
            price=DecimalType(12, 2),
            note=NULL_TYPE,
            code=CharType("varchar", 10),
        ),
        "struct<price:decimal(12,2),code:varchar(10)>",
        id="parameterised-types-kept",
    ),
    pytest.param(
        struct_of(payload=struct_of(note=NULL_TYPE), sku=STRING_TYPE),
        "struct<sku:string>",
        id="nested-struct-projecting-to-nothing-is-dropped",
    ),
    pytest.param(
        struct_of(payload=struct_of(note=NULL_TYPE, weight=DOUBLE_TYPE)),
        "struct<payload:struct<weight:double>>",
        id="nested-struct-keeps-its-typed-fields",
    ),
    pytest.param(
        ArrayType(struct_of(note=NULL_TYPE, sku=STRING_TYPE)),
        "array<struct<sku:string>>",
        id="array-element-struct",
    ),
    pytest.param(
        MapType(STRING_TYPE, struct_of(note=NULL_TYPE, sku=STRING_TYPE)),
        "map<string,struct<sku:string>>",
        id="map-value-struct",
    ),
    pytest.param(
        MapType(struct_of(note=NULL_TYPE, sku=STRING_TYPE), INTEGER_TYPE),
        "map<struct<sku:string>,int>",
        id="map-key-struct",
    ),
    pytest.param(
        struct_of(
            tags=MapType(
                STRING_TYPE,
                ArrayType(struct_of(note=NULL_TYPE, quantity=INTEGER_TYPE)),
            )
        ),
        "struct<tags:map<string,array<struct<quantity:int>>>>",
        id="several-levels-down",
    ),
]
BOTTOM_FREE_TYPE_TEXTS = [
    *ALL_PRIMITIVE_NAMES,
    "decimal(10,2)",
    "char(3)",
    "varchar(255)",
    "array<int>",
    "map<string,bigint>",
    "struct<sku:string,Quantity:int>",
    "array<struct<sku:string,tags:map<string,array<int>>>>",
    "struct<void:int,null:string>",
]


class TestTypedProjection:
    @pytest.mark.parametrize("hive_type", PROJECTS_TO_NOTHING)
    def test_is_none_when_nothing_typed_remains(self, hive_type: HiveType) -> None:
        assert hive_type.typed() is None

    @pytest.mark.parametrize(("hive_type", "expected_text"), PROJECTIONS)
    def test_keeps_only_the_typed_parts(
        self, hive_type: HiveType, expected_text: str
    ) -> None:
        assert hive_type.typed() == PARSER.parse(expected_text)

    @pytest.mark.parametrize("text", BOTTOM_FREE_TYPE_TEXTS)
    def test_a_type_without_bottoms_projects_to_an_equal_value(self, text: str) -> None:
        hive_type = PARSER.parse(text)

        assert hive_type.typed() == hive_type


class TestTypedProjectionProperties:
    @given(exhaustive_hive_types())
    def test_a_parseable_type_projects_to_an_equal_value(
        self, hive_type: HiveType
    ) -> None:
        assert hive_type.typed() == hive_type

    @given(hive_types_with_bottoms())
    def test_never_contains_a_bottom(self, hive_type: HiveType) -> None:
        projected = hive_type.typed()

        assert projected is None or projected.contains_bottom is False

    @given(hive_types_with_bottoms())
    def test_renders_and_parses_back_equal(self, hive_type: HiveType) -> None:
        projected = hive_type.typed()

        assert projected is None or PARSER.parse(projected.render()) == projected

    @given(hive_types_with_bottoms())
    def test_projecting_twice_changes_nothing(self, hive_type: HiveType) -> None:
        projected = hive_type.typed()

        assert projected is None or projected.typed() == projected

    @given(hive_types_with_bottoms())
    def test_a_struct_keeps_exactly_the_fields_that_project_to_something(
        self, field_type: HiveType
    ) -> None:
        struct = struct_of(
            sku=STRING_TYPE, note=NULL_TYPE, payload=field_type, Price=DOUBLE_TYPE
        )

        assert struct.typed() == StructType(
            (
                StructField("sku", STRING_TYPE),
                *field_if_typed("payload", field_type.typed()),
                StructField("Price", DOUBLE_TYPE),
            )
        )


SLOTTED_INSTANCES = [
    pytest.param(NULL_TYPE, id="null-type"),
    pytest.param(PrimitiveType("string"), id="primitive"),
    pytest.param(DecimalType(12, 2), id="decimal"),
    pytest.param(CharType("varchar", 10), id="char"),
    pytest.param(ArrayType(NULL_TYPE), id="array"),
    pytest.param(MapType(STRING_TYPE, ArrayType(INTEGER_TYPE)), id="map"),
    pytest.param(
        struct_of(sku=STRING_TYPE, tags=ArrayType(MapType(STRING_TYPE, NULL_TYPE))),
        id="nested-struct",
    ),
    pytest.param(StructField("sku", STRING_TYPE), id="struct-field"),
]


class TestInstancesAreSlotted:
    @pytest.mark.parametrize("instance", SLOTTED_INSTANCES)
    def test_has_no_attribute_dictionary(
        self, instance: HiveType | StructField
    ) -> None:
        assert not hasattr(instance, "__dict__")

    @pytest.mark.parametrize("instance", SLOTTED_INSTANCES)
    def test_cannot_gain_an_attribute_even_when_frozen_checks_are_bypassed(
        self, instance: HiveType | StructField
    ) -> None:
        with pytest.raises((AttributeError, TypeError)):
            object.__setattr__(instance, "render", lambda: "shadowed")


def read_evidence(text: str) -> HiveType:
    return HiveTypeParser().parse_evidence(text)


def outcome_of(entry_point: EntryPoint, text: str) -> HiveType | str:
    try:
        return parse_with(entry_point, text)
    except HiveTypeError as error:
        return str(error)


def rejection_message(entry_point: EntryPoint, text: str) -> str:
    with pytest.raises(HiveTypeError) as raised:
        parse_with(entry_point, text)

    return str(raised.value)


def has_no_void_word(text: str) -> bool:
    return "void" not in text.lower()


BIGINT_SPELLINGS = ["bigint", "BIGINT", "BigInt", "bIgInT", " bigint ", "\tBIGINT\n"]
VOID_SPELLINGS = ["void", "VOID", "Void", "vOiD", " void ", "\tVOID\n"]
SPELLED_CONTAINERS = [
    pytest.param("Array<VOID>", ArrayType(NULL_TYPE), id="array-element"),
    pytest.param("ARRAY< Void >", ArrayType(NULL_TYPE), id="padded-array-element"),
    pytest.param(
        "MAP<VOID,Void>", MapType(NULL_TYPE, NULL_TYPE), id="map-key-and-value"
    ),
    pytest.param(
        "map< void , STRING >", MapType(NULL_TYPE, STRING_TYPE), id="padded-map-key"
    ),
    pytest.param("Map<String, vOiD>", MapType(STRING_TYPE, NULL_TYPE), id="map-value"),
    pytest.param(
        "STRUCT< Note : Void , sku : STRING >",
        struct_of(Note=NULL_TYPE, sku=STRING_TYPE),
        id="padded-struct-fields-keep-their-case",
    ),
    pytest.param(
        "struct<Void:VOID>",
        struct_of(Void=NULL_TYPE),
        id="field-named-void-with-a-bottom-type",
    ),
]
VOID_WHITESPACE_PLACEMENTS = [
    pytest.param("{}void", id="before-the-type"),
    pytest.param("void{}", id="after-the-type"),
    pytest.param("array<{}void>", id="after-an-opening-bracket"),
    pytest.param("array<void{}>", id="before-a-closing-bracket"),
    pytest.param("map<void{},string>", id="before-a-comma"),
    pytest.param("map<string,{}void>", id="after-a-comma"),
    pytest.param("struct<a{}:void>", id="before-a-colon"),
    pytest.param("struct<a:{}void>", id="after-a-colon"),
    pytest.param("struct<void{}:void>", id="after-a-field-named-void"),
]
FIELDS_NAMED_LIKE_BOTTOMS = [
    pytest.param("struct<void:void>", struct_of(void=NULL_TYPE), id="field-named-void"),
    pytest.param(
        "struct<void:void,other:string>",
        struct_of(void=NULL_TYPE, other=STRING_TYPE),
        id="field-named-void-beside-another-field",
    ),
    pytest.param(
        "struct<null:void,VOID:int>",
        struct_of(null=NULL_TYPE, VOID=INTEGER_TYPE),
        id="fields-named-null-and-void",
    ),
    pytest.param(
        "struct<void:struct<void:void>>",
        struct_of(void=struct_of(void=NULL_TYPE)),
        id="nested-fields-named-void",
    ),
]
NUMERIC_PARAMETER_BOTTOM_TEXTS = [
    "decimal(void)",
    "decimal(void,2)",
    "decimal(10,void)",
    "char(void)",
    "varchar(void)",
    "varchar(VOID)",
]
MISPLACED_BOTTOM_TEXTS = [
    "void(1)",
    "void<int>",
    "void()",
    "void void",
    "void,",
    "void>",
    "<void>",
    "voids",
    "avoid",
    "void_",
    "array<void",
    "array<void>>",
    "array<void,int>",
    "map<void>",
    "map<void,>",
    "map<,void>",
    "map<string,void,void>",
    "struct<a:void,>",
    "struct<a:void",
    "struct<a void>",
    "struct<:void>",
    "struct<void>",
    "struct<void:>",
    "struct<a:void>>",
]
NULL_SPELLED_TEXTS = [
    "null",
    "NULL",
    "Null",
    "array<null>",
    "map<string,null>",
    "map<null,string>",
    "struct<a:null>",
    "struct<a:array<NULL>>",
]
ACCEPTED_TEXTS = [
    *ALL_PRIMITIVE_NAMES,
    "INTEGER",
    "long",
    "Short",
    "BYTE",
    "real",
    "  INTEGER ",
    "Array< BIGINT >",
    "decimal",
    "DECIMAL(10,2)",
    "decimal( 12 , 2 )",
    "VarChar(5)",
    "CHAR(2)",
    "struct<orderId:STRING,SKU:string>",
    "struct< a : int , b : array< string > >",
    "map<Short,array<Integer>>",
    "struct<map:int,other:struct<ARRAY:string>>",
    "struct<void:bigint>",
    "struct<null:bigint>",
]
REJECTED_TEXTS = list(
    dict.fromkeys(
        [
            *BASIC_MALFORMED_TEXTS,
            *INVALID_STRUCT_TEXTS,
            *MALFORMED_TYPE_TEXTS,
            *MISPLACED_FORMS.values(),
            *OUT_OF_RANGE_DECIMAL_TEXTS,
            *NUMERIC_PARAMETER_BOTTOM_TEXTS,
            TOO_LONG_NUMBER_TEXT,
        ]
    )
)
type_fragments_with_void = st.one_of(type_fragments, st.just("void"))
nesting_innermost_types_with_bottoms: st.SearchStrategy[HiveType] = st.one_of(
    nesting_innermost_types, st.just(NULL_TYPE)
)


@st.composite
def damaged_texts(
    draw: st.DrawFn,
    types: st.SearchStrategy[HiveType],
    fragments: st.SearchStrategy[str],
) -> str:
    rendered = draw(types).render()
    start = draw(st.integers(min_value=0, max_value=len(rendered)))
    end = draw(st.integers(min_value=start, max_value=min(len(rendered), start + 3)))
    replacement = draw(st.one_of(st.just(""), fragments))

    return rendered[:start] + replacement + rendered[end:]


class TestParseSpelling:
    @pytest.mark.parametrize("text", BIGINT_SPELLINGS)
    def test_ignores_case_and_ascii_padding_on_primitive_names(self, text: str) -> None:
        assert HiveTypeParser().parse(text) == PrimitiveType("bigint")


class TestEvidenceParseReadsBottoms:
    def test_reads_void_as_the_bottom_type(self) -> None:
        assert read_evidence("void") == NULL_TYPE

    @pytest.mark.parametrize(("hive_type", "rendered"), NULL_TYPE_IN_CONTAINERS)
    def test_reads_a_bottom_wherever_a_type_may_appear(
        self, hive_type: HiveType, rendered: str
    ) -> None:
        assert read_evidence(rendered) == hive_type

    @pytest.mark.parametrize(("text", "expected"), FIELDS_NAMED_LIKE_BOTTOMS)
    def test_tells_a_field_named_void_from_a_field_of_type_void(
        self, text: str, expected: HiveType
    ) -> None:
        assert read_evidence(text) == expected

    def test_reads_types_that_support_the_typed_projection(self) -> None:
        parsed = read_evidence("struct<sku:string,note:void>")

        assert parsed.contains_bottom is True
        assert parsed.typed() == struct_of(sku=STRING_TYPE)

    def test_reads_a_bottom_beside_other_types_in_a_map(self) -> None:
        parsed = read_evidence("map<void,array<struct<a:void,b:decimal(10,2)>>>")

        assert parsed == MapType(
            NULL_TYPE,
            ArrayType(struct_of(a=NULL_TYPE, b=DecimalType(10, 2))),
        )


class TestEvidenceParseSpelling:
    @pytest.mark.parametrize("text", BIGINT_SPELLINGS)
    def test_reads_primitive_names_ignoring_case_and_ascii_padding(
        self, text: str
    ) -> None:
        assert read_evidence(text) == PrimitiveType("bigint")

    @pytest.mark.parametrize("text", VOID_SPELLINGS)
    def test_reads_void_ignoring_case_and_ascii_padding(self, text: str) -> None:
        assert read_evidence(text) == NULL_TYPE

    @pytest.mark.parametrize(("text", "expected"), SPELLED_CONTAINERS)
    def test_reads_void_inside_containers_ignoring_case_and_padding(
        self, text: str, expected: HiveType
    ) -> None:
        assert read_evidence(text) == expected

    @pytest.mark.parametrize("template", VOID_WHITESPACE_PLACEMENTS)
    @pytest.mark.parametrize("whitespace", ASCII_WHITESPACE)
    def test_accepts_ascii_whitespace_around_void(
        self, template: str, whitespace: str
    ) -> None:
        padded = read_evidence(template.format(whitespace))

        assert padded == read_evidence(template.format(""))
        assert padded.contains_bottom is True

    @pytest.mark.parametrize("template", VOID_WHITESPACE_PLACEMENTS)
    @pytest.mark.parametrize("whitespace", NON_ASCII_WHITESPACE)
    def test_rejects_non_ascii_whitespace_around_void(
        self, template: str, whitespace: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            read_evidence(template.format(whitespace))


class TestEvidenceParseRejectsMisplacedBottoms:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", NUMERIC_PARAMETER_BOTTOM_TEXTS)
    def test_rejects_void_as_a_numeric_parameter(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError, match="number"):
            parse_with(entry_point, text)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", MISPLACED_BOTTOM_TEXTS)
    def test_rejects_void_in_a_malformed_type(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError):
            parse_with(entry_point, text)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("text", NULL_SPELLED_TEXTS)
    def test_does_not_accept_null_as_the_bottom_type(
        self, entry_point: EntryPoint, text: str
    ) -> None:
        with pytest.raises(HiveTypeError, match="unknown type"):
            parse_with(entry_point, text)

    def test_rejects_field_names_that_collide_ignoring_case_beside_a_bottom(
        self,
    ) -> None:
        with pytest.raises(HiveTypeError, match="duplicate"):
            read_evidence("struct<void:void,VOID:int>")


class TestEvidenceParseAgreesWithParse:
    @pytest.mark.parametrize("text", ACCEPTED_TEXTS)
    def test_reads_every_accepted_text_the_same_way(self, text: str) -> None:
        assert read_evidence(text) == HiveTypeParser().parse(text)

    @pytest.mark.parametrize("text", REJECTED_TEXTS)
    def test_rejects_every_malformed_text_with_the_same_message(
        self, text: str
    ) -> None:
        evidence_message = rejection_message(EntryPoint.PARSE_EVIDENCE, text)

        assert evidence_message == rejection_message(EntryPoint.PARSE, text)

    @pytest.mark.parametrize("pattern", CHAIN_PATTERNS)
    def test_rejects_over_deep_types_with_the_same_message(
        self, pattern: tuple[NestingConstructor, ...]
    ) -> None:
        text = constructor_chain_text(repeating(pattern, NESTING_LIMIT + 1))

        evidence_message = rejection_message(EntryPoint.PARSE_EVIDENCE, text)

        assert evidence_message == rejection_message(EntryPoint.PARSE, text)

    def test_rejects_numbers_that_are_too_long_with_the_same_message(self) -> None:
        evidence_message = rejection_message(
            EntryPoint.PARSE_EVIDENCE, TOO_LONG_NUMBER_TEXT
        )

        assert evidence_message == rejection_message(
            EntryPoint.PARSE, TOO_LONG_NUMBER_TEXT
        )

    @given(text=st.lists(type_fragments, max_size=16).map("".join))
    def test_reaches_the_same_outcome_on_arbitrary_fragments_without_void(
        self, text: str
    ) -> None:
        evidenced = outcome_of(EntryPoint.PARSE_EVIDENCE, text)

        assert evidenced == outcome_of(EntryPoint.PARSE, text)

    @given(
        text=damaged_texts(exhaustive_hive_types(), type_fragments).filter(
            has_no_void_word
        )
    )
    def test_reaches_the_same_outcome_on_damaged_types_without_void(
        self, text: str
    ) -> None:
        evidenced = outcome_of(EntryPoint.PARSE_EVIDENCE, text)

        assert evidenced == outcome_of(EntryPoint.PARSE, text)

    @given(text=damaged_texts(hive_types_with_bottoms(), type_fragments_with_void))
    def test_differs_from_parse_only_by_accepting_bottoms(self, text: str) -> None:
        parsed = outcome_of(EntryPoint.PARSE, text)
        evidenced = outcome_of(EntryPoint.PARSE_EVIDENCE, text)

        if isinstance(evidenced, HiveType) and not evidenced.contains_bottom:
            assert parsed == evidenced
        else:
            assert isinstance(parsed, str)

    @given(text=damaged_texts(hive_types_with_bottoms(), type_fragments_with_void))
    def test_reads_back_whatever_it_accepted(self, text: str) -> None:
        evidenced = outcome_of(EntryPoint.PARSE_EVIDENCE, text)
        if isinstance(evidenced, str):
            return

        assert read_evidence(evidenced.render()) == evidenced


class TestEvidenceRoundTrip:
    @given(hive_type=hive_types_with_bottoms())
    def test_parsing_rendered_text_gives_back_the_same_type(
        self, hive_type: HiveType
    ) -> None:
        assert read_evidence(hive_type.render()) == hive_type

    @given(hive_type=hive_types_with_bottoms())
    def test_render_is_idempotent_through_parse_evidence(
        self, hive_type: HiveType
    ) -> None:
        rendered = hive_type.render()

        assert read_evidence(rendered).render() == rendered

    @given(hive_type=hive_types_with_bottoms())
    def test_whitespace_around_symbols_does_not_change_the_type(
        self, hive_type: HiveType
    ) -> None:
        padded = with_padded_symbols(hive_type.render())

        assert read_evidence(padded) == hive_type

    @given(
        hive_type=hive_types_with_bottoms(),
        padding=st.text(alphabet=ASCII_WHITESPACE_CHARACTERS, max_size=3),
    )
    def test_any_ascii_whitespace_around_symbols_does_not_change_the_type(
        self, hive_type: HiveType, padding: str
    ) -> None:
        padded = padded_with(padding, hive_type.render())

        assert read_evidence(padded) == hive_type

    @given(hive_type=hive_types_with_bottoms())
    def test_a_bottom_beside_any_type_in_a_struct_round_trips(
        self, hive_type: HiveType
    ) -> None:
        wrapped = ArrayType(struct_of(payload=hive_type, event_time=NULL_TYPE))

        assert read_evidence(wrapped.render()) == wrapped


class TestEvidenceParseNesting:
    @pytest.mark.parametrize("pattern", CHAIN_PATTERNS)
    def test_accepts_a_bottom_at_exactly_the_nesting_limit(
        self, pattern: tuple[NestingConstructor, ...]
    ) -> None:
        chain = repeating(pattern, NESTING_LIMIT)

        parsed = read_evidence(constructor_chain_text(chain, "void"))

        assert parsed == constructor_chain_type(chain, NULL_TYPE)

    @pytest.mark.parametrize("pattern", CHAIN_PATTERNS)
    def test_rejects_a_bottom_one_level_above_the_nesting_limit(
        self, pattern: tuple[NestingConstructor, ...]
    ) -> None:
        text = constructor_chain_text(repeating(pattern, NESTING_LIMIT + 1), "void")

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            read_evidence(text)

    @pytest.mark.parametrize("constructor", list(NestingConstructor))
    def test_rejects_a_bottom_under_a_hundred_thousand_levels_in_linear_time(
        self, constructor: NestingConstructor
    ) -> None:
        text = constructor_chain_text([constructor] * DEEP_LEVELS, "void")

        assert (
            seconds_to_reject(EntryPoint.PARSE_EVIDENCE, text)
            < LINEAR_TIME_BUDGET_SECONDS
        )

    @settings(max_examples=40)
    @given(
        chain=constructor_chains(0, NESTING_LIMIT),
        innermost=nesting_innermost_types_with_bottoms,
    )
    def test_render_then_parse_round_trips_up_to_the_limit(
        self, chain: list[NestingConstructor], innermost: HiveType
    ) -> None:
        hive_type = constructor_chain_type(chain, innermost)

        assert read_evidence(hive_type.render()) == hive_type

    @settings(max_examples=40)
    @given(
        chain=constructor_chains(NESTING_LIMIT + 1, 2 * NESTING_LIMIT),
        innermost=nesting_innermost_types_with_bottoms,
    )
    def test_rejects_every_chain_above_the_limit(
        self, chain: list[NestingConstructor], innermost: HiveType
    ) -> None:
        text = constructor_chain_text(chain, innermost.render())

        with pytest.raises(HiveTypeError, match=NESTING_MESSAGE):
            read_evidence(text)


class TestParseStaysStrictBesideEvidence:
    def test_takes_only_the_text_to_parse(self) -> None:
        assert list(signature(HiveTypeParser.parse).parameters) == ["self", "text"]

    def test_still_rejects_a_bottom_after_the_same_parser_read_evidence(self) -> None:
        parser = HiveTypeParser()
        parser.parse_evidence("array<void>")

        with pytest.raises(HiveTypeError, match="unknown type"):
            parser.parse("array<void>")

    def test_still_rejects_a_bottom_after_the_same_parser_rejected_evidence(
        self,
    ) -> None:
        parser = HiveTypeParser()
        with pytest.raises(HiveTypeError):
            parser.parse_evidence("array<void")

        with pytest.raises(HiveTypeError, match="unknown type"):
            parser.parse("void")

    def test_reads_evidence_after_the_same_parser_rejected_a_bottom(self) -> None:
        parser = HiveTypeParser()
        with pytest.raises(HiveTypeError):
            parser.parse("array<void>")

        assert parser.parse_evidence("array<void>") == ArrayType(NULL_TYPE)

    def test_keeps_parsing_ordinary_types_between_evidence_reads(self) -> None:
        parser = HiveTypeParser()
        parser.parse_evidence("void")

        assert parser.parse("int") == INTEGER_TYPE
        assert parser.parse_evidence("map<string,void>") == MapType(
            STRING_TYPE, NULL_TYPE
        )


WIDE_FIELD_COUNT = 50_000
WIDE_STRUCT_SECONDS = 1.0
COLLISION_CASES = [
    pytest.param(
        ["b", "B", "a", "A"], "['a', 'b']", id="two-pairs-met-in-reverse-order"
    ),
    pytest.param(["x", "X", "x"], "['x']", id="three-spellings-of-one-name"),
    pytest.param(["a", "a"], "['a']", id="identical-names"),
    pytest.param(
        ["skuType", "other", "SKUTYPE"], "['skutype']", id="listed-in-lower-case"
    ),
]


def fields_named(names: Sequence[str]) -> tuple[StructField, ...]:
    return tuple(StructField(name, STRING_TYPE) for name in names)


def distinct_names(count: int) -> list[str]:
    return [f"field{index}" for index in range(count)]


def collision_message(duplicates: str) -> str:
    return f"^{re.escape(f'duplicate struct fields ignoring case: {duplicates}')}$"


class TestStructTypeCollisionReport:
    @pytest.mark.parametrize(("names", "duplicates"), COLLISION_CASES)
    def test_lists_each_colliding_name_once_in_sorted_order(
        self, names: list[str], duplicates: str
    ) -> None:
        with pytest.raises(HiveTypeError, match=collision_message(duplicates)):
            StructType(fields_named(names))

    def test_keeps_names_that_differ_beyond_lower_casing(self) -> None:
        names = ["\u00df", "ss"]

        struct = StructType(fields_named(names))

        assert [field.name for field in struct.fields] == names


class TestStructTypeConstructionIsLinear:
    def test_builds_a_wide_struct_within_the_time_budget(self) -> None:
        fields = fields_named(distinct_names(WIDE_FIELD_COUNT))

        started = perf_counter()
        struct = StructType(fields)
        elapsed = perf_counter() - started

        assert struct.fields == fields
        assert elapsed < WIDE_STRUCT_SECONDS

    def test_rejects_collisions_in_a_wide_struct_within_the_time_budget(self) -> None:
        names = [*distinct_names(WIDE_FIELD_COUNT - 2), "FIELD5", "Field49000"]
        fields = fields_named(names)

        started = perf_counter()
        with pytest.raises(
            HiveTypeError, match=collision_message("['field49000', 'field5']")
        ):
            StructType(fields)
        elapsed = perf_counter() - started

        assert elapsed < WIDE_STRUCT_SECONDS
