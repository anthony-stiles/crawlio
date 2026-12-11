from dataclasses import fields

import pytest
from crawlio.domain.counts import RecordCount
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    HiveType,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema
from crawlio.formats.inspection import InspectionResult

RECORD_COUNTS = [
    pytest.param(RecordCount.exact(0), id="exact-zero"),
    pytest.param(RecordCount.exact(5), id="exact-five"),
    pytest.param(RecordCount.estimated(120), id="estimated"),
    pytest.param(RecordCount.unknown(), id="unknown"),
]
SINGLE_COLUMN = Schema((Column.of("sku", "string"),))
SEVERAL_COLUMNS = Schema(
    (
        Column.of("sku", "string"),
        Column.of("quantity", "bigint"),
        Column.of("price", "double"),
    )
)
NESTED_STRUCT_COLUMN = Schema((Column.of("details", "struct<weight:double>"),))
NON_EMPTY_SCHEMAS = [
    pytest.param(SINGLE_COLUMN, id="one-column"),
    pytest.param(SEVERAL_COLUMNS, id="several-columns"),
    pytest.param(NESTED_STRUCT_COLUMN, id="nested-struct-column"),
]


class TestEmptyEvidence:
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_carries_no_columns_and_the_given_record_count(
        self, record_count: RecordCount
    ) -> None:
        result = InspectionResult.empty(record_count)

        assert result.schema == Schema(())
        assert result.schema.columns == ()
        assert result.record_count == record_count

    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_is_empty(self, record_count: RecordCount) -> None:
        result = InspectionResult.empty(record_count)

        assert result.is_empty is True


class TestIsEmpty:
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_a_result_without_columns_is_empty(self, record_count: RecordCount) -> None:
        result = InspectionResult(Schema(()), record_count)

        assert result.is_empty is True

    @pytest.mark.parametrize("schema", NON_EMPTY_SCHEMAS)
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_a_result_with_any_column_is_not_empty(
        self, schema: Schema, record_count: RecordCount
    ) -> None:
        result = InspectionResult(schema, record_count)

        assert result.is_empty is False

    def test_a_result_without_records_but_with_columns_is_not_empty(self) -> None:
        result = InspectionResult(SINGLE_COLUMN, RecordCount.exact(0))

        assert result.is_empty is False


class TestPositionalConstruction:
    def test_keeps_exactly_a_schema_and_a_record_count_as_its_fields(self) -> None:
        assert [field.name for field in fields(InspectionResult)] == [
            "schema",
            "record_count",
        ]

    def test_is_built_from_a_schema_and_a_record_count_in_that_order(self) -> None:
        result = InspectionResult(SEVERAL_COLUMNS, RecordCount.estimated(120))

        assert result.schema == SEVERAL_COLUMNS
        assert result.record_count == RecordCount.estimated(120)


class TestEqualityAndHashing:
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_empty_evidence_equals_a_positionally_built_result_without_columns(
        self, record_count: RecordCount
    ) -> None:
        evidence = InspectionResult.empty(record_count)
        built = InspectionResult(Schema(()), record_count)

        assert evidence == built
        assert hash(evidence) == hash(built)
        assert {evidence, built} == {built}

    @pytest.mark.parametrize("schema", NON_EMPTY_SCHEMAS)
    def test_empty_evidence_differs_from_a_result_with_columns(
        self, schema: Schema
    ) -> None:
        count = RecordCount.exact(5)

        assert InspectionResult.empty(count) != InspectionResult(schema, count)

    def test_empty_evidence_with_different_counts_differs(self) -> None:
        exact_zero = InspectionResult.empty(RecordCount.exact(0))

        assert exact_zero != InspectionResult.empty(RecordCount.exact(1))
        assert exact_zero != InspectionResult.empty(RecordCount.estimated(0))
        assert exact_zero != InspectionResult.empty(RecordCount.unknown())


def struct_of(**field_types: HiveType) -> StructType:
    return StructType(
        tuple(StructField(name, hive_type) for name, hive_type in field_types.items())
    )


def void_column(name: str) -> Column:
    return Column(name, NULL_TYPE)


QUANTITY_COLUMN = Column("quantity", PrimitiveType("bigint"))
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
        Schema((Column("payload", struct_of(unit=NULL_TYPE, note=NULL_TYPE)),)),
        id="struct-with-several-void-fields",
    ),
    pytest.param(
        Schema((Column("payload", struct_of(detail=struct_of(unit=NULL_TYPE))),)),
        id="struct-of-a-struct-of-voids",
    ),
    pytest.param(
        Schema((Column("attributes", MapType(PrimitiveType("string"), NULL_TYPE)),)),
        id="map-with-a-void-value",
    ),
    pytest.param(
        Schema((Column("rows", ArrayType(struct_of(unit=NULL_TYPE))),)),
        id="array-of-structs-of-voids",
    ),
    pytest.param(
        Schema(
            (
                void_column("note"),
                Column("tags", ArrayType(NULL_TYPE)),
                Column("payload", struct_of(unit=NULL_TYPE)),
            )
        ),
        id="every-kind-of-bottom-only-column",
    ),
]
SCHEMAS_WITH_A_TYPED_PART = [
    pytest.param(Schema((void_column("note"), QUANTITY_COLUMN)), id="void-then-typed"),
    pytest.param(Schema((QUANTITY_COLUMN, void_column("note"))), id="typed-then-void"),
    pytest.param(
        Schema(
            (
                void_column("note"),
                Column("tags", ArrayType(NULL_TYPE)),
                QUANTITY_COLUMN,
            )
        ),
        id="several-voids-beside-a-typed-column",
    ),
    pytest.param(
        Schema(
            (
                Column(
                    "payload",
                    struct_of(unit=NULL_TYPE, weight=PrimitiveType("double")),
                ),
            )
        ),
        id="struct-with-a-typed-field-beside-a-void-field",
    ),
    pytest.param(
        Schema(
            (
                Column(
                    "rows",
                    ArrayType(struct_of(unit=NULL_TYPE, sku=PrimitiveType("string"))),
                ),
            )
        ),
        id="array-of-structs-with-a-typed-field",
    ),
]


class TestIsEmptyWithNullTypedColumns:
    @pytest.mark.parametrize("schema", BOTTOM_ONLY_SCHEMAS)
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_a_result_whose_columns_are_all_bottom_only_is_empty(
        self, schema: Schema, record_count: RecordCount
    ) -> None:
        result = InspectionResult(schema, record_count)

        assert result.is_empty is True

    @pytest.mark.parametrize("schema", SCHEMAS_WITH_A_TYPED_PART)
    @pytest.mark.parametrize("record_count", RECORD_COUNTS)
    def test_a_result_with_any_typed_part_is_not_empty(
        self, schema: Schema, record_count: RecordCount
    ) -> None:
        result = InspectionResult(schema, record_count)

        assert result.is_empty is False

    @pytest.mark.parametrize("schema", BOTTOM_ONLY_SCHEMAS)
    def test_keeps_the_bottom_only_columns_in_its_schema(self, schema: Schema) -> None:
        result = InspectionResult(schema, RecordCount.exact(3))

        assert result.schema == schema
        assert result.schema.columns != ()
        assert result.record_count == RecordCount.exact(3)

    @pytest.mark.parametrize("schema", BOTTOM_ONLY_SCHEMAS)
    def test_differs_from_empty_evidence_even_though_both_are_empty(
        self, schema: Schema
    ) -> None:
        count = RecordCount.exact(3)

        assert InspectionResult(schema, count) != InspectionResult.empty(count)
