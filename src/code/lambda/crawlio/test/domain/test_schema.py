import re

import pytest
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    HiveType,
    HiveTypeError,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema, SchemaError, is_blank
from hypothesis import example, given
from hypothesis import strategies as st


def code_point_range(first: int, last: int) -> list[str]:
    return [chr(code_point) for code_point in range(first, last + 1)]


GOLDEN_FINGERPRINT = "4f256b754a59d8c8a120cc69db3140e2ffadbecc3cb2672a8aafa9631cf3fc74"
BLANK_TEXT_CHARACTERS = [
    *code_point_range(0x0009, 0x000D),
    *code_point_range(0x001C, 0x001F),
    "\u0020",
    "\u0085",
    "\u00a0",
    "\u1680",
    *code_point_range(0x2000, 0x200A),
    "\u2028",
    "\u2029",
    "\u202f",
    "\u205f",
    "\u3000",
]
BLANK_CHARACTERS = [
    pytest.param(character, id=f"U+{ord(character):04X}")
    for character in BLANK_TEXT_CHARACTERS
]
BLANK_NAMES = [
    *BLANK_CHARACTERS,
    pytest.param("", id="empty"),
    pytest.param(" \t\n\r\f\v", id="every-ascii-whitespace"),
    pytest.param("\v\f \t", id="mixed-ascii-whitespace"),
    pytest.param("\r\n", id="windows-line-break"),
    pytest.param("\u00a0\u3000\u2003", id="several-unicode-whitespace"),
    pytest.param(" \u00a0\t\u3000\n", id="ascii-mixed-with-unicode-whitespace"),
    pytest.param("".join(BLANK_TEXT_CHARACTERS), id="every-blank-character"),
]
INVISIBLE_NON_WHITESPACE_NAMES = [
    pytest.param("\u200b", id="zero-width-space"),
    pytest.param("\u200c", id="zero-width-non-joiner"),
    pytest.param("\u200d", id="zero-width-joiner"),
    pytest.param("\u2060", id="word-joiner"),
    pytest.param("\u180e", id="mongolian-vowel-separator"),
    pytest.param("\ufeff", id="byte-order-mark"),
    pytest.param("\u200b\ufeff", id="several"),
]
blank_texts = st.text(alphabet=st.sampled_from(BLANK_TEXT_CHARACTERS))
mixed_texts = st.text(
    alphabet=st.sampled_from(
        [*BLANK_TEXT_CHARACTERS, "a", "Z", "_", "\u200b", "\ufeff"]
    )
)


def column(name: str, type_text: str = "string") -> Column:
    return Column.of(name, type_text)


class TestColumn:
    def test_lowercases_top_level_name_but_keeps_nested_case(self) -> None:
        parsed = Column.of("SortScores", "array<struct<sortConfigName:string>>")

        assert parsed.name == "sortscores"
        assert parsed.type == ArrayType(
            StructType((StructField("sortConfigName", PrimitiveType("string")),))
        )

    def test_rejects_blank_names(self) -> None:
        with pytest.raises(SchemaError):
            Column.of("  ", "string")


class TestSchema:
    def test_rejects_duplicate_column_names(self) -> None:
        with pytest.raises(SchemaError, match="duplicate"):
            Schema((column("id"), column("ID")))

    def test_looks_up_columns_case_insensitively(self) -> None:
        schema = Schema((column("id"), column("price", "double")))

        assert schema.column("PRICE") == column("price", "double")
        assert schema.column("missing") is None
        assert schema.names == ("id", "price")

    def test_fingerprint_is_stable_and_order_sensitive(self) -> None:
        first = Schema((column("id"), column("price", "double")))
        same = Schema((Column.of("ID", "STRING"), Column.of("Price", "DOUBLE")))
        reordered = Schema((column("price", "double"), column("id")))

        assert first.fingerprint() == same.fingerprint()
        assert first.fingerprint() != reordered.fingerprint()
        assert len(first.fingerprint()) == 64

    def test_fingerprint_ignores_comments(self) -> None:
        plain = Schema((column("id"),))
        commented = Schema((Column("id", PrimitiveType("string"), "primary key"),))

        assert plain.fingerprint() == commented.fingerprint()

    def test_appends_columns(self) -> None:
        schema = Schema((column("id"),)).with_columns((column("price", "double"),))

        assert schema.names == ("id", "price")


class TestColumnNames:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [("ID", "id"), ("MixedCase", "mixedcase"), ("already_lower", "already_lower")],
    )
    def test_lowercases_top_level_names(self, name: str, expected: str) -> None:
        assert Column(name, PrimitiveType("string")).name == expected
        assert Column.of(name, "string").name == expected

    def test_of_strips_surrounding_whitespace(self) -> None:
        assert Column.of(" Id ", "string").name == "id"

    @pytest.mark.parametrize("name", ["", " ", "   ", "\t\n"])
    def test_rejects_blank_names_on_construction(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column(name, PrimitiveType("string"))

    @pytest.mark.parametrize("name", ["", " ", "   ", "\t\n"])
    def test_of_rejects_blank_names(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column.of(name, "string")

    def test_keeps_nested_field_names_verbatim_under_an_upper_case_column(
        self,
    ) -> None:
        parsed = Column.of("ITEM", "struct<orderId:string,SKU:string>")

        assert parsed.name == "item"
        assert parsed.type == StructType(
            (
                StructField("orderId", PrimitiveType("string")),
                StructField("SKU", PrimitiveType("string")),
            )
        )


class TestSchemaIdentity:
    def test_rejects_names_that_collide_after_lowercasing(self) -> None:
        with pytest.raises(SchemaError):
            Schema((Column.of("ID", "string"), Column.of("id", "int")))

    def test_rejects_an_added_column_that_duplicates_an_existing_one(self) -> None:
        schema = Schema((column("id"),))

        with pytest.raises(SchemaError):
            schema.with_columns((column("ID", "int"),))

    def test_rejects_added_columns_that_duplicate_each_other(self) -> None:
        schema = Schema((column("id"),))

        with pytest.raises(SchemaError):
            schema.with_columns((column("price", "double"), column("Price", "int")))

    @pytest.mark.parametrize("name", ["price", "PRICE", "Price"])
    def test_finds_columns_regardless_of_case(self, name: str) -> None:
        schema = Schema((column("id"), column("price", "double")))

        assert schema.column(name) == column("price", "double")

    def test_names_preserve_column_order(self) -> None:
        schema = Schema((column("zeta"), column("alpha"), column("Middle")))

        assert schema.names == ("zeta", "alpha", "middle")

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            pytest.param(" id", "ID", id="ascii-padding"),
            pytest.param("\u00a0id", "id\u3000", id="unicode-padding-on-both"),
            pytest.param("\u3000ID\u2003", " id\t", id="unicode-against-ascii-padding"),
        ],
    )
    def test_rejects_names_that_collide_after_stripping_and_lowercasing(
        self, first: str, second: str
    ) -> None:
        with pytest.raises(SchemaError, match="duplicate"):
            Schema((Column.of(first, "string"), Column.of(second, "int")))

    def test_keeps_names_apart_that_differ_by_an_invisible_non_whitespace_character(
        self,
    ) -> None:
        schema = Schema((column("id"), column("\u200bid"), column("id\ufeff")))

        assert schema.names == ("id", "\u200bid", "id\ufeff")

    @given(st.text(min_size=1).filter(lambda text: not is_blank(text)))
    @example("\u0130stanbul")
    @example("\u03a3\u0391\u03a3")
    def test_finds_a_column_by_the_name_it_was_built_from_and_by_its_stored_name(
        self, name: str
    ) -> None:
        built = Column(name, PrimitiveType("string"))
        schema = Schema((built,))

        assert schema.column(name) is built
        assert schema.column(built.name) is built

    @given(st.text(min_size=1).filter(lambda text: not is_blank(text)))
    @example("\u0130stanbul")
    @example("\u03a3\u0391\u03a3")
    def test_rebuilding_a_column_from_its_stored_name_keeps_the_name(
        self, name: str
    ) -> None:
        stored_name = Column(name, PrimitiveType("string")).name

        assert Column(stored_name, PrimitiveType("string")).name == stored_name


class TestSchemaFingerprint:
    def test_is_sixty_four_lowercase_hex_characters(self) -> None:
        fingerprint = Schema((column("id"),)).fingerprint()

        assert re.fullmatch(r"[0-9a-f]{64}", fingerprint)

    def test_matches_the_pinned_value_for_persisted_fingerprints(self) -> None:
        schema = Schema(
            (
                column("id"),
                column("price", "decimal(10,2)"),
                column("item", "struct<orderId:string,sku:string>"),
            )
        )

        assert schema.fingerprint() == GOLDEN_FINGERPRINT

    def test_ignores_top_level_name_case(self) -> None:
        upper = Schema((column("ID"),))
        lower = Schema((column("id"),))

        assert upper.fingerprint() == lower.fingerprint()

    def test_ignores_alias_spelling(self) -> None:
        aliased = Schema((column("n", "integer"), column("m", "array<long>")))
        canonical = Schema((column("n", "int"), column("m", "array<bigint>")))

        assert aliased.fingerprint() == canonical.fingerprint()

    def test_ignores_comments(self) -> None:
        plain = Schema((column("id"),))
        commented = Schema((Column("id", PrimitiveType("string"), "primary key"),))

        assert plain.fingerprint() == commented.fingerprint()

    def test_changes_when_column_order_changes(self) -> None:
        first = Schema((column("id"), column("price", "double")))
        reordered = Schema((column("price", "double"), column("id")))

        assert first.fingerprint() != reordered.fingerprint()

    def test_changes_when_a_type_changes(self) -> None:
        narrow = Schema((column("n", "int"),))
        wide = Schema((column("n", "bigint"),))

        assert narrow.fingerprint() != wide.fingerprint()

    def test_changes_when_nested_field_name_case_changes(self) -> None:
        camel = Schema((column("item", "struct<orderId:string>"),))
        lower = Schema((column("item", "struct<orderid:string>"),))

        assert camel.fingerprint() != lower.fingerprint()

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            ("struct<a:int,b:int>", "struct<b:int,a:int>"),
            ("decimal(10,2)", "decimal(10,3)"),
            ("decimal(10,2)", "decimal(11,2)"),
            ("char(5)", "varchar(5)"),
            ("varchar(5)", "varchar(6)"),
            ("map<string,int>", "map<int,string>"),
            ("array<int>", "array<bigint>"),
            ("array<struct<a:int>>", "struct<a:array<int>>"),
        ],
    )
    def test_changes_when_a_nested_or_parameterised_type_changes(
        self, first: str, second: str
    ) -> None:
        assert (
            Schema((column("c", first),)).fingerprint()
            != Schema((column("c", second),)).fingerprint()
        )

    def test_changes_when_a_column_is_renamed_or_added(self) -> None:
        base = Schema((column("id"),))
        renamed = Schema((column("key"),))
        extended = base.with_columns((column("price", "double"),))

        assert (
            len({base.fingerprint(), renamed.fingerprint(), extended.fingerprint()})
            == 3
        )


class TestIsBlank:
    @pytest.mark.parametrize("text", BLANK_NAMES)
    def test_text_made_only_of_blank_characters_is_blank(self, text: str) -> None:
        assert is_blank(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("a", id="letter"),
            pytest.param("0", id="digit"),
            pytest.param("_", id="underscore"),
            pytest.param(" a ", id="letter-between-spaces"),
            pytest.param("\u00a0a\u3000", id="letter-between-unicode-whitespace"),
            pytest.param(" \u200b ", id="zero-width-space-between-spaces"),
            *INVISIBLE_NON_WHITESPACE_NAMES,
        ],
    )
    def test_text_with_any_other_character_is_not_blank(self, text: str) -> None:
        assert is_blank(text) is False

    @given(st.characters())
    def test_a_character_is_blank_exactly_when_it_belongs_to_the_blank_set(
        self, character: str
    ) -> None:
        assert is_blank(character) is (character in BLANK_TEXT_CHARACTERS)

    @given(st.text())
    @example("\u00a0")
    @example("\u3000\n")
    def test_arbitrary_text_is_blank_exactly_when_stripping_leaves_nothing(
        self, text: str
    ) -> None:
        assert is_blank(text) is (text.strip() == "")

    @given(mixed_texts)
    def test_blank_characters_mixed_with_others_follow_the_same_rule(
        self, text: str
    ) -> None:
        assert is_blank(text) is (text.strip() == "")

    @given(blank_texts)
    def test_any_text_of_blank_characters_is_blank(self, text: str) -> None:
        assert is_blank(text) is True


class TestColumnBlankRule:
    @pytest.mark.parametrize("name", BLANK_NAMES)
    def test_rejects_names_made_only_of_whitespace(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column(name, PrimitiveType("string"))

    @pytest.mark.parametrize("name", BLANK_NAMES)
    def test_of_rejects_names_made_only_of_whitespace(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column.of(name, "string")

    @pytest.mark.parametrize("name", INVISIBLE_NON_WHITESPACE_NAMES)
    def test_accepts_names_made_only_of_invisible_characters_that_are_not_whitespace(
        self, name: str
    ) -> None:
        assert Column(name, PrimitiveType("string")).name == name
        assert Column.of(name, "string").name == name

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("\u00a0ID", "\u00a0id"),
            ("ID\u3000", "id\u3000"),
            ("\u2003Id\u2003", "\u2003id\u2003"),
        ],
    )
    def test_construction_lowercases_but_does_not_strip(
        self, name: str, expected: str
    ) -> None:
        assert Column(name, PrimitiveType("string")).name == expected

    @given(blank_texts)
    def test_rejects_any_text_made_only_of_blank_characters(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column(name, PrimitiveType("string"))

    @given(blank_texts)
    def test_of_rejects_any_text_made_only_of_blank_characters(self, name: str) -> None:
        with pytest.raises(SchemaError):
            Column.of(name, "string")


class TestColumnOfStripping:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("  id\t", "id", id="spaces-and-tab"),
            pytest.param("\v\fid\r\n", "id", id="every-other-ascii-whitespace"),
            pytest.param("\u00a0id\u3000", "id", id="no-break-and-ideographic-space"),
            pytest.param("\t\u2003Id ", "id", id="ascii-and-em-space-lowercased"),
            pytest.param("\u0085id\u2028", "id", id="next-line-and-line-separator"),
            pytest.param("\x1cid\x1f", "id", id="file-and-unit-separators"),
            pytest.param("\u1680id\u202f\u205f", "id", id="ogham-and-narrow-spaces"),
            pytest.param(" \u00a0 id \u00a0 ", "id", id="mixed-padding-both-sides"),
            pytest.param("\u00a0a b\u3000c\u00a0", "a b\u3000c", id="inner-kept"),
            pytest.param("my\u00a0id", "my\u00a0id", id="inner-no-break-space"),
            pytest.param("\u200bid\ufeff", "\u200bid\ufeff", id="invisible-kept"),
            pytest.param(
                "\u00a0\u200bid\u200b\u3000", "\u200bid\u200b", id="invisible-edges"
            ),
        ],
    )
    def test_strips_exactly_the_whitespace_around_a_name(
        self, raw: str, expected: str
    ) -> None:
        assert Column.of(raw, "string").name == expected

    @given(mixed_texts.filter(lambda name: name.strip()))
    def test_strips_exactly_the_characters_str_strip_removes(self, name: str) -> None:
        assert Column.of(name, "string").name == name.strip().lower()

    @given(st.text().filter(lambda name: name.strip()))
    def test_strips_arbitrary_names_like_str_strip(self, name: str) -> None:
        assert Column.of(name, "string").name == name.strip().lower()


STRING_TYPE = PrimitiveType("string")
BIGINT_TYPE = PrimitiveType("bigint")
DOUBLE_TYPE = PrimitiveType("double")
PINNED_FINGERPRINT_WITHOUT_BOTTOMS = (
    "accdeb0be36bd9b03dbc9ab30a228c9c8c4c03df8413bc5412ff7fa66dce6d8b"
)
PINNED_FINGERPRINT_WITH_A_NULL_TYPE = (
    "6e98e90605b6081023e49e023a0ef613354f8d15dfe12f49055a72e262d61f3d"
)
PINNED_FINGERPRINT_WITH_NESTED_NULL_TYPES = (
    "927f0f45566cb4f1a198254b3779b7985b8a7b2c7fca4cf180eebe2eb72362c2"
)


def struct_of(**field_types: HiveType) -> StructType:
    return StructType(
        tuple(StructField(name, hive_type) for name, hive_type in field_types.items())
    )


def void_column(name: str) -> Column:
    return Column(name, NULL_TYPE)


BOTTOM_FREE_SCHEMAS = [
    pytest.param(Schema(()), id="empty"),
    pytest.param(Schema((column("sku"),)), id="one-column"),
    pytest.param(
        Schema(
            (
                column("sku"),
                column("quantity", "bigint"),
                column("price", "decimal(10,2)"),
            )
        ),
        id="several-columns",
    ),
    pytest.param(
        Schema(
            (
                column("payload", "struct<weight:double,Unit:array<string>>"),
                Column("note", STRING_TYPE, "free text"),
            )
        ),
        id="nested-and-commented-columns",
    ),
]
BOTTOM_ONLY_SCHEMAS = [
    pytest.param(Schema((void_column("note"),)), id="one-void-column"),
    pytest.param(
        Schema((void_column("note"), void_column("event_time"))),
        id="several-void-columns",
    ),
    pytest.param(Schema((Column("tags", ArrayType(NULL_TYPE)),)), id="array-of-voids"),
    pytest.param(
        Schema((Column("payload", struct_of(unit=NULL_TYPE)),)), id="struct-of-voids"
    ),
    pytest.param(
        Schema((Column("attributes", MapType(STRING_TYPE, NULL_TYPE)),)),
        id="map-with-a-void-value",
    ),
]
MIXED_SCHEMA = Schema(
    (
        column("sku"),
        void_column("note"),
        column("quantity", "bigint"),
        Column("tags", ArrayType(NULL_TYPE)),
        column("price", "double"),
    )
)
COLUMN_TYPE_POOL = [
    NULL_TYPE,
    ArrayType(NULL_TYPE),
    MapType(STRING_TYPE, NULL_TYPE),
    struct_of(note=NULL_TYPE),
    struct_of(sku=STRING_TYPE, note=NULL_TYPE),
    STRING_TYPE,
    BIGINT_TYPE,
    ArrayType(BIGINT_TYPE),
    MapType(STRING_TYPE, ArrayType(DOUBLE_TYPE)),
]
schemas_with_bottoms = st.lists(st.sampled_from(COLUMN_TYPE_POOL), max_size=8).map(
    lambda column_types: Schema(
        tuple(
            Column(f"column_{position}", column_type)
            for position, column_type in enumerate(column_types)
        )
    )
)


class TestColumnWithANullType:
    def test_is_built_directly_and_keeps_its_type(self) -> None:
        built = Column("Event_Time", NULL_TYPE, "never observed")

        assert built.name == "event_time"
        assert built.type == NULL_TYPE
        assert built.comment == "never observed"

    @pytest.mark.parametrize("type_text", ["void", "null", "array<void>"])
    def test_cannot_be_declared_from_type_text(self, type_text: str) -> None:
        with pytest.raises(HiveTypeError):
            Column.of("note", type_text)


class TestSchemaTyped:
    @pytest.mark.parametrize("schema", BOTTOM_FREE_SCHEMAS)
    def test_returns_an_equal_schema_when_there_are_no_bottoms(
        self, schema: Schema
    ) -> None:
        assert schema.typed() == schema

    @pytest.mark.parametrize("schema", BOTTOM_ONLY_SCHEMAS)
    def test_returns_an_empty_schema_when_nothing_typed_remains(
        self, schema: Schema
    ) -> None:
        projected = schema.typed()

        assert projected == Schema(())
        assert projected.columns == ()

    def test_drops_the_columns_that_project_to_nothing_and_keeps_the_order(
        self,
    ) -> None:
        projected = MIXED_SCHEMA.typed()

        assert projected.names == ("sku", "quantity", "price")
        assert projected == Schema(
            (column("sku"), column("quantity", "bigint"), column("price", "double"))
        )

    def test_replaces_a_column_type_with_its_projection(self) -> None:
        schema = Schema(
            (
                Column("payload", struct_of(weight=DOUBLE_TYPE, unit=NULL_TYPE)),
                Column("tags", ArrayType(struct_of(sku=STRING_TYPE, note=NULL_TYPE))),
            )
        )

        assert schema.typed() == Schema(
            (
                column("payload", "struct<weight:double>"),
                column("tags", "array<struct<sku:string>>"),
            )
        )

    def test_keeps_the_comments_of_the_columns_it_keeps(self) -> None:
        schema = Schema(
            (
                Column("sku", STRING_TYPE, "stock keeping unit"),
                Column("note", NULL_TYPE, "never observed"),
                Column(
                    "payload", struct_of(weight=DOUBLE_TYPE, unit=NULL_TYPE), "body"
                ),
            )
        )

        projected = schema.typed()

        assert projected.names == ("sku", "payload")
        assert [kept.comment for kept in projected.columns] == [
            "stock keeping unit",
            "body",
        ]

    @given(schemas_with_bottoms)
    def test_keeps_exactly_the_columns_whose_type_projects_to_something(
        self, schema: Schema
    ) -> None:
        expected_names = tuple(
            kept.name for kept in schema.columns if kept.type.typed() is not None
        )

        assert schema.typed().names == expected_names

    @given(schemas_with_bottoms)
    def test_leaves_no_bottoms_and_projecting_again_changes_nothing(
        self, schema: Schema
    ) -> None:
        projected = schema.typed()

        assert all(kept.type.contains_bottom is False for kept in projected.columns)
        assert projected.typed() == projected


class TestSchemaWithANullType:
    def test_canonical_renders_a_null_type_as_void(self) -> None:
        schema = Schema((column("sku"), void_column("note")))

        assert schema.canonical() == '[["sku","string"],["note","void"]]'

    def test_canonical_renders_nested_null_types_as_void(self) -> None:
        schema = Schema(
            (
                column("sku"),
                void_column("note"),
                Column("tags", ArrayType(NULL_TYPE)),
                Column("payload", struct_of(weight=DOUBLE_TYPE, unit=NULL_TYPE)),
            )
        )

        assert schema.canonical() == (
            '[["sku","string"],["note","void"],["tags","array<void>"],'
            '["payload","struct<weight:double,unit:void>"]]'
        )

    def test_fingerprint_matches_the_pinned_value_for_a_null_type_column(self) -> None:
        schema = Schema((column("sku"), void_column("note")))

        assert schema.fingerprint() == PINNED_FINGERPRINT_WITH_A_NULL_TYPE

    def test_fingerprint_matches_the_pinned_value_for_nested_null_types(self) -> None:
        schema = Schema(
            (
                column("sku"),
                void_column("note"),
                Column("tags", ArrayType(NULL_TYPE)),
                Column("payload", struct_of(weight=DOUBLE_TYPE, unit=NULL_TYPE)),
            )
        )

        assert schema.fingerprint() == PINNED_FINGERPRINT_WITH_NESTED_NULL_TYPES

    def test_fingerprint_covers_the_null_typed_columns(self) -> None:
        with_bottom = Schema((column("sku"), void_column("note")))
        without_bottom = Schema((column("sku"),))

        assert with_bottom.fingerprint() != without_bottom.fingerprint()
        assert with_bottom.fingerprint() != with_bottom.typed().fingerprint()

    def test_the_projection_has_the_canonical_form_of_a_schema_built_without_bottoms(
        self,
    ) -> None:
        projected = MIXED_SCHEMA.typed()
        built = Schema(
            (column("sku"), column("quantity", "bigint"), column("price", "double"))
        )

        assert projected.canonical() == built.canonical()
        assert projected.fingerprint() == built.fingerprint()

    def test_projecting_a_schema_without_bottoms_keeps_its_pinned_fingerprint(
        self,
    ) -> None:
        schema = Schema(
            (
                column("sku"),
                column("price", "decimal(10,2)"),
                column("details", "struct<weight:double,unit:string>"),
            )
        )

        assert schema.typed().canonical() == schema.canonical()
        assert schema.typed().fingerprint() == PINNED_FINGERPRINT_WITHOUT_BOTTOMS
