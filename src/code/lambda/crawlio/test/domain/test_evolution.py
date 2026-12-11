from collections.abc import Mapping
from dataclasses import FrozenInstanceError, fields
from types import MappingProxyType

import pytest
from crawlio.domain.evolution import (
    ChangeKind,
    EmptyBootstrapError,
    EvolutionAction,
    EvolutionDecision,
    EvolutionOutcome,
    EvolutionPolicy,
    EvolutionPreset,
    PolicyError,
    Relation,
    ResolutionMode,
    ResolvedChange,
    SchemaChange,
    SchemaComparator,
    SchemaEvolver,
    SchemaMerger,
    TypeLattice,
)
from crawlio.domain.file_format import CsvFormat, FileFormat, JsonFormat, ParquetFormat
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
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema, SchemaError
from hypothesis import given
from hypothesis import strategies as st

BY_NAME = SchemaComparator(ResolutionMode.BY_NAME)
PARQUET = ParquetFormat()
CSV = CsvFormat()
JSON = JsonFormat()
ATHENA_V3 = ReaderSet((Reader.ATHENA_V3,))
SPARK_3_5 = ReaderSet((Reader.SPARK_3_5,))
SPARK_4 = ReaderSet((Reader.SPARK_4,))
PARSER = HiveTypeParser()
UNSAFE_PARQUET_WIDENING = "readerUnsafe:parquet:int->bigint"


def schema(*columns: tuple[str, str]) -> Schema:
    return Schema(tuple(Column.of(name, type_text) for name, type_text in columns))


def kinds(diff_changes: tuple[SchemaChange, ...]) -> list[tuple[str, str]]:
    return [(change.kind.value, change.path) for change in diff_changes]


def hive_type(text: str | None) -> HiveType | None:
    return None if text is None else PARSER.parse(text)


def schema_change(
    kind: ChangeKind,
    path: str,
    catalog_type: str | None = None,
    observed_type: str | None = None,
) -> SchemaChange:
    return SchemaChange(kind, path, hive_type(catalog_type), hive_type(observed_type))


def widening(path: str, catalog_type: str, observed_type: str) -> SchemaChange:
    return schema_change(ChangeKind.TYPE_WIDENED, path, catalog_type, observed_type)


def narrower_in_file(path: str, catalog_type: str, observed_type: str) -> SchemaChange:
    return schema_change(
        ChangeKind.TYPE_NARROWER_IN_FILE, path, catalog_type, observed_type
    )


WIDENED_COLUMN = widening("n", "int", "bigint")


def auto_policy(readers: ReaderSet) -> EvolutionPolicy:
    return EvolutionPolicy.from_preset(EvolutionPreset.AUTO, readers=readers)


def decide_one_column(
    policy: EvolutionPolicy,
    storage: FileFormat,
    catalog_type: str,
    observed_type: str,
) -> EvolutionDecision:
    return SchemaEvolver(policy, storage).decide(
        schema(("n", catalog_type)), schema(("n", observed_type)), BY_NAME
    )


class TestSchemaComparatorByName:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_NAME)

    def test_identical_schemas_have_no_changes(self) -> None:
        assert (
            self.comparator.compare(
                schema(("id", "string")), schema(("ID", "string"))
            ).changes
            == ()
        )

    def test_reordering_is_not_a_change_by_name(self) -> None:
        catalog = schema(("id", "string"), ("price", "double"))
        observed = schema(("price", "double"), ("id", "string"))

        assert self.comparator.compare(catalog, observed).changes == ()

    def test_detects_added_and_missing_columns(self) -> None:
        diff = self.comparator.compare(
            schema(("id", "string"), ("old", "int")),
            schema(("id", "string"), ("new", "bigint")),
        )

        assert kinds(diff.changes) == [
            ("column_added", "new"),
            ("column_missing", "old"),
        ]

    def test_detects_nested_field_additions_and_missing_fields(self) -> None:
        catalog = schema(
            ("item", "struct<type:string,product:struct<sku:string,orderId:string>>")
        )
        observed = schema(
            ("item", "struct<type:string,product:struct<sku:string,color:string>>")
        )

        diff = self.comparator.compare(catalog, observed)

        assert kinds(diff.changes) == [
            ("field_added", "item.product.color"),
            ("field_missing", "item.product.orderId"),
        ]

    def test_walks_arrays_and_maps(self) -> None:
        catalog = schema(
            ("scores", "array<struct<name:string>>"), ("tags", "map<string,int>")
        )
        observed = schema(
            ("scores", "array<struct<name:string,score:double>>"),
            ("tags", "map<string,bigint>"),
        )

        diff = self.comparator.compare(catalog, observed)

        assert kinds(diff.changes) == [
            ("field_added", "scores.element.score"),
            ("type_widened", "tags.value"),
        ]

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "kind"),
        [
            ("int", "bigint", "type_widened"),
            ("tinyint", "int", "type_widened"),
            ("float", "double", "type_widened"),
            ("decimal(10,2)", "decimal(12,2)", "type_widened"),
            ("decimal(10,2)", "decimal(11,3)", "type_widened"),
            ("varchar(10)", "varchar(20)", "type_widened"),
            ("varchar(10)", "string", "type_widened"),
            ("char(2)", "string", "type_widened"),
            ("bigint", "int", "type_narrower_in_file"),
            ("string", "varchar(5)", "type_narrower_in_file"),
            ("decimal(12,2)", "decimal(10,2)", "type_narrower_in_file"),
            ("string", "bigint", "type_conflict"),
            ("int", "double", "type_conflict"),
            ("decimal(10,2)", "decimal(10,3)", "type_conflict"),
            ("array<int>", "int", "type_conflict"),
            ("struct<a:int>", "map<string,int>", "type_conflict"),
        ],
    )
    def test_classifies_type_relations(
        self, catalog_type: str, observed_type: str, kind: str
    ) -> None:
        diff = self.comparator.compare(
            schema(("c", catalog_type)), schema(("c", observed_type))
        )

        assert kinds(diff.changes) == [(kind, "c")]

    def test_lenient_string_accepts_any_primitive(self) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_NAME, lenient_string=True)

        assert (
            comparator.compare(schema(("c", "string")), schema(("c", "bigint"))).changes
            == ()
        )
        assert kinds(
            comparator.compare(
                schema(("c", "string")), schema(("c", "struct<a:int>"))
            ).changes
        ) == [("type_conflict", "c")]


class TestSchemaComparatorByPosition:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_POSITION)

    def test_matching_header_has_no_changes_and_ignores_types(self) -> None:
        catalog = schema(("comp_cd", "string"), ("default", "double"))

        assert (
            self.comparator.compare(
                catalog, schema(("COMP_CD", "string"), ("default", "string"))
            ).changes
            == ()
        )

    def test_trailing_columns_are_additions(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string")), schema(("a", "string"), ("b", "string"))
        )

        assert kinds(diff.changes) == [("column_added", "b")]

    def test_missing_trailing_columns(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "string")), schema(("a", "string"))
        )

        assert kinds(diff.changes) == [("column_missing", "b")]

    def test_reorder_or_rename_is_a_position_mismatch(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "string")),
            schema(("b", "string"), ("a", "string")),
        )

        assert kinds(diff.changes) == [
            ("position_mismatch", "a"),
            ("position_mismatch", "b"),
        ]

    def test_unnamed_observation_compares_counts_only(self) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False)

        diff = comparator.compare(
            schema(("a", "string")), schema(("_col0", "string"), ("_col1", "string"))
        )

        assert kinds(diff.changes) == [("column_added", "_col1")]


class TestEvolutionPolicy:
    @pytest.mark.parametrize(
        "kind",
        [
            ChangeKind.TYPE_CONFLICT,
            ChangeKind.POSITION_MISMATCH,
            ChangeKind.COLUMN_MISSING,
        ],
    )
    def test_refuses_to_apply_destructive_changes(self, kind: ChangeKind) -> None:
        with pytest.raises(PolicyError):
            EvolutionPolicy({kind: EvolutionAction.APPLY})


class TestSchemaEvolver:
    def test_unchanged_schema_registers_without_evolution(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("id", "string")), schema(("id", "string")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == schema(("id", "string"))
        assert decision.registers_data

    def test_applies_additions_when_permitted(self) -> None:
        policy = EvolutionPolicy(
            {
                ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
                ChangeKind.FIELD_ADDED: EvolutionAction.APPLY,
            }
        )
        catalog = schema(("id", "string"), ("item", "struct<type:string>"))
        observed = schema(
            ("item", "struct<type:string,sku:string>"),
            ("id", "string"),
            ("price", "double"),
        )

        decision = SchemaEvolver(policy, PARQUET).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(
            ("id", "string"),
            ("item", "struct<type:string,sku:string>"),
            ("price", "double"),
        )
        assert [change.path for change in decision.applied] == ["item.sku", "price"]

    def test_widens_types_when_permitted(self) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY}, readers=SPARK_4
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("n", "int"), ("m", "map<string,array<float>>")),
            schema(("n", "bigint"), ("m", "map<string,array<double>>")),
            BY_NAME,
        )

        assert decision.target == schema(
            ("n", "bigint"), ("m", "map<string,array<double>>")
        )

    def test_proposals_keep_catalog_schema_and_still_register(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.MANUAL), PARQUET
        ).decide(
            schema(("id", "string")),
            schema(("id", "string"), ("extra", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == schema(("id", "string"))
        assert [change.path for change in decision.proposed] == ["extra"]
        assert decision.registers_data

    def test_any_quarantine_blocks_everything(self) -> None:
        policy = EvolutionPolicy({ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY})

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("id", "string")),
            schema(("id", "bigint"), ("extra", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.target == schema(("id", "string"))
        assert [change.path for change in decision.blocking] == ["id"]

    def test_missing_catalog_schema_bootstraps_when_allowed(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, schema(("id", "string")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.CREATE
        assert decision.target == schema(("id", "string"))

    def test_missing_catalog_schema_quarantines_by_default(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            None, schema(("id", "string")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target is None


class TestNestedChangePaths:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_NAME)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "expected"),
        [
            (
                "map<string,array<struct<id:int>>>",
                "map<string,array<struct<id:bigint,extra:string>>>",
                [
                    ("type_widened", "m.value.element.id"),
                    ("field_added", "m.value.element.extra"),
                ],
            ),
            (
                "struct<items:array<struct<n:int>>>",
                "struct<items:array<struct<n:bigint,tag:string>>>",
                [
                    ("type_widened", "m.items.element.n"),
                    ("field_added", "m.items.element.tag"),
                ],
            ),
            (
                "map<int,string>",
                "map<bigint,string>",
                [("type_widened", "m.key")],
            ),
            (
                "map<int,int>",
                "map<bigint,bigint>",
                [("type_widened", "m.key"), ("type_widened", "m.value")],
            ),
            (
                "map<string,array<struct<id:int,old:int>>>",
                "map<string,array<struct<id:int>>>",
                [("field_missing", "m.value.element.old")],
            ),
            (
                "array<array<int>>",
                "array<array<bigint>>",
                [("type_widened", "m.element.element")],
            ),
        ],
    )
    def test_names_the_path_through_containers_and_fields(
        self, catalog_type: str, observed_type: str, expected: list[tuple[str, str]]
    ) -> None:
        diff = self.comparator.compare(
            schema(("m", catalog_type)), schema(("m", observed_type))
        )

        assert kinds(diff.changes) == expected


class TestTypeRelationClassification:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_NAME)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "kind"),
        [
            ("smallint", "bigint", "type_widened"),
            ("tinyint", "bigint", "type_widened"),
            ("double", "float", "type_narrower_in_file"),
            ("boolean", "int", "type_conflict"),
            ("date", "timestamp", "type_conflict"),
            ("binary", "string", "type_conflict"),
            ("char(5)", "char(10)", "type_widened"),
            ("decimal(10,2)", "decimal(38,2)", "type_widened"),
            ("decimal(10,2)", "bigint", "type_conflict"),
            ("int", "decimal(10,0)", "type_conflict"),
        ],
    )
    def test_classifies_additional_type_relations(
        self, catalog_type: str, observed_type: str, kind: str
    ) -> None:
        diff = self.comparator.compare(
            schema(("c", catalog_type)), schema(("c", observed_type))
        )

        assert kinds(diff.changes) == [(kind, "c")]


class TestSchemaComparatorByPositionNames:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_POSITION)

    def test_names_are_compared_after_lowercasing(self) -> None:
        catalog = Schema((Column("comp_cd", PrimitiveType("string")),))
        observed = Schema((Column("COMP_CD", PrimitiveType("string")),))

        assert self.comparator.compare(catalog, observed).changes == ()

    def test_unnamed_observation_with_equal_counts_has_no_changes(self) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False)

        diff = comparator.compare(
            schema(("a", "string"), ("b", "int")),
            schema(("_col0", "string"), ("_col1", "string")),
        )

        assert diff.changes == ()

    def test_unnamed_observation_with_fewer_columns_reports_missing_trailing(
        self,
    ) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False)

        diff = comparator.compare(
            schema(("a", "string"), ("b", "int")), schema(("_col0", "string"))
        )

        assert kinds(diff.changes) == [("column_missing", "b")]

    def test_equal_counts_with_different_names_mismatch_per_differing_position(
        self,
    ) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "string"), ("c", "string")),
            schema(("a", "string"), ("x", "string"), ("y", "string")),
        )

        assert kinds(diff.changes) == [
            ("position_mismatch", "b"),
            ("position_mismatch", "c"),
        ]

    def test_position_mismatch_carries_both_types(self) -> None:
        diff = self.comparator.compare(schema(("a", "string")), schema(("x", "int")))

        assert diff.changes == (
            SchemaChange(
                ChangeKind.POSITION_MISMATCH,
                "a",
                PrimitiveType("string"),
                PrimitiveType("int"),
            ),
        )

    def test_header_extras_after_a_mismatch_are_not_added(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "string")),
            schema(("a", "string"), ("x", "string"), ("y", "string")),
        )

        assert kinds(diff.changes) == [("position_mismatch", "b")]


def string_columns(*names: str) -> Schema:
    return schema(*((name, "string") for name in names))


class TestSchemaComparatorByPositionHeaderPrefix:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_POSITION)

    def change_kinds(
        self, table: tuple[str, ...], header: tuple[str, ...]
    ) -> list[tuple[str, str]]:
        diff = self.comparator.compare(string_columns(*table), string_columns(*header))

        return kinds(diff.changes)

    def test_header_extending_the_table_adds_each_extra_column_with_its_type(
        self,
    ) -> None:
        diff = self.comparator.compare(
            schema(("a", "string")),
            schema(("a", "string"), ("b", "int"), ("c", "double")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_ADDED, "b", None, PrimitiveType("int")),
            SchemaChange(ChangeKind.COLUMN_ADDED, "c", None, PrimitiveType("double")),
        )

    def test_header_that_is_a_prefix_of_the_table_misses_each_remaining_column(
        self,
    ) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "int"), ("c", "double")),
            schema(("a", "string")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_MISSING, "b", PrimitiveType("int"), None),
            SchemaChange(ChangeKind.COLUMN_MISSING, "c", PrimitiveType("double"), None),
        )

    def test_column_missing_from_the_middle_is_one_position_mismatch(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "int"), ("c", "double")),
            schema(("a", "string"), ("c", "double")),
        )

        assert diff.changes == (
            SchemaChange(
                ChangeKind.POSITION_MISMATCH,
                "b",
                PrimitiveType("int"),
                PrimitiveType("double"),
            ),
        )

    def test_column_inserted_in_the_middle_is_one_position_mismatch(self) -> None:
        changes = self.change_kinds(table=("a", "b"), header=("a", "x", "b"))

        assert changes == [("position_mismatch", "b")]

    def test_reordered_columns_report_only_the_misaligned_positions(self) -> None:
        changes = self.change_kinds(table=("a", "b", "c"), header=("c", "b", "a"))

        assert changes == [("position_mismatch", "a"), ("position_mismatch", "c")]

    def test_renamed_last_column_with_an_extra_is_one_position_mismatch(self) -> None:
        changes = self.change_kinds(table=("a", "b"), header=("a", "z", "c"))

        assert changes == [("position_mismatch", "b")]

    def test_renamed_column_with_a_longer_header_adds_nothing(self) -> None:
        changes = self.change_kinds(table=("a",), header=("x", "y"))

        assert changes == [("position_mismatch", "a")]

    def test_renamed_column_with_a_shorter_header_misses_nothing(self) -> None:
        changes = self.change_kinds(table=("a", "b", "c"), header=("a", "x"))

        assert changes == [("position_mismatch", "b")]

    def test_header_with_no_shared_prefix_and_fewer_columns_misses_nothing(
        self,
    ) -> None:
        changes = self.change_kinds(table=("a", "b", "c"), header=("b",))

        assert changes == [("position_mismatch", "a")]

    def test_mismatches_follow_position_order_and_never_add_extras(self) -> None:
        changes = self.change_kinds(
            table=("a", "b", "c", "d", "e"), header=("a", "x", "c", "y", "e", "f")
        )

        assert changes == [("position_mismatch", "b"), ("position_mismatch", "d")]

    def test_prefix_check_ignores_name_case(self) -> None:
        changes = self.change_kinds(table=("a", "b"), header=("A", "B", "C"))

        assert changes == [("column_added", "c")]

    def test_aligned_types_are_ignored_while_extra_columns_carry_theirs(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "int"), ("b", "double")),
            schema(("a", "string"), ("b", "bigint"), ("c", "int")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_ADDED, "c", None, PrimitiveType("int")),
        )

    def test_aligned_types_are_ignored_for_a_header_shorter_than_the_table(
        self,
    ) -> None:
        diff = self.comparator.compare(
            schema(("a", "int"), ("b", "int"), ("c", "int")),
            schema(("a", "string"), ("b", "string")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_MISSING, "c", PrimitiveType("int"), None),
        )


class TestSchemaComparatorByPositionWithoutHeader:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(
            ResolutionMode.BY_POSITION, compare_names=False
        )

    def test_extra_columns_are_each_added_in_order(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string")),
            schema(("_col0", "string"), ("_col1", "int"), ("_col2", "double")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_ADDED, "_col1", None, PrimitiveType("int")),
            SchemaChange(
                ChangeKind.COLUMN_ADDED, "_col2", None, PrimitiveType("double")
            ),
        )

    def test_fewer_columns_are_each_missing_in_order(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "string"), ("b", "int"), ("c", "double")),
            schema(("_col0", "string")),
        )

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_MISSING, "b", PrimitiveType("int"), None),
            SchemaChange(ChangeKind.COLUMN_MISSING, "c", PrimitiveType("double"), None),
        )

    def test_differing_names_and_types_with_extras_only_add_columns(self) -> None:
        diff = self.comparator.compare(
            schema(("a", "int"), ("b", "int")),
            schema(("x", "string"), ("y", "string"), ("z", "string")),
        )

        assert kinds(diff.changes) == [("column_added", "z")]


class TestFieldCaseMismatch:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_NAME)

    def test_change_kind_is_serialised_as_field_case_mismatch(self) -> None:
        assert ChangeKind.FIELD_CASE_MISMATCH.value == "field_case_mismatch"

    def test_reports_one_change_for_a_case_only_field_rename(self) -> None:
        diff = self.comparator.compare(
            schema(("item", "struct<orderId:string>")),
            schema(("item", "struct<orderid:string>")),
        )

        assert diff.changes == (
            SchemaChange(
                ChangeKind.FIELD_CASE_MISMATCH,
                "item.orderId",
                PrimitiveType("string"),
                PrimitiveType("string"),
            ),
        )

    def test_identical_field_names_have_no_change(self) -> None:
        diff = self.comparator.compare(
            schema(("item", "struct<orderId:string>")),
            schema(("item", "struct<orderId:string>")),
        )

        assert diff.changes == ()

    def test_still_compares_the_types_of_the_mismatched_pair(self) -> None:
        diff = self.comparator.compare(
            schema(("items", "array<struct<productId:int>>")),
            schema(("items", "array<struct<ProductId:bigint>>")),
        )

        assert kinds(diff.changes) == [
            ("field_case_mismatch", "items.element.productId"),
            ("type_widened", "items.element.productId"),
        ]

    def test_reports_mismatches_at_every_nesting_level(self) -> None:
        diff = self.comparator.compare(
            schema(("c", "struct<Outer:struct<Inner:int>>")),
            schema(("c", "struct<outer:struct<inner:int>>")),
        )

        assert diff.changes == (
            SchemaChange(
                ChangeKind.FIELD_CASE_MISMATCH,
                "c.Outer",
                StructType((StructField("Inner", PrimitiveType("int")),)),
                StructType((StructField("inner", PrimitiveType("int")),)),
            ),
            SchemaChange(
                ChangeKind.FIELD_CASE_MISMATCH,
                "c.Outer.Inner",
                PrimitiveType("int"),
                PrimitiveType("int"),
            ),
        )

    def test_reports_mismatches_inside_map_values(self) -> None:
        diff = self.comparator.compare(
            schema(("m", "map<string,struct<Id:int>>")),
            schema(("m", "map<string,struct<id:int>>")),
        )

        assert kinds(diff.changes) == [("field_case_mismatch", "m.value.Id")]

    def test_orders_pair_changes_then_additions_then_missing_fields(self) -> None:
        diff = self.comparator.compare(
            schema(("s", "struct<aB:int,cD:int,gone1:int,gone2:int>")),
            schema(("s", "struct<zeta:int,CD:bigint,Ab:int,alpha:int>")),
        )

        assert kinds(diff.changes) == [
            ("field_case_mismatch", "s.aB"),
            ("field_case_mismatch", "s.cD"),
            ("type_widened", "s.cD"),
            ("field_added", "s.zeta"),
            ("field_added", "s.alpha"),
            ("field_missing", "s.gone1"),
            ("field_missing", "s.gone2"),
        ]

    def test_describes_the_mismatch_with_both_types(self) -> None:
        diff = self.comparator.compare(
            schema(("item", "struct<orderId:string>")),
            schema(("item", "struct<orderid:string>")),
        )

        assert (
            diff.changes[0].describe()
            == "field_case_mismatch item.orderId (string -> string)"
        )


AUTO_ACTIONS = {
    ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
    ChangeKind.FIELD_ADDED: EvolutionAction.APPLY,
    ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
    ChangeKind.TYPE_CONFLICT: EvolutionAction.QUARANTINE,
    ChangeKind.POSITION_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    ChangeKind.FIELD_MISSING: EvolutionAction.IGNORE,
    ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE,
}
ADDITIVE_ACTIONS = {
    ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
    ChangeKind.FIELD_ADDED: EvolutionAction.APPLY,
    ChangeKind.TYPE_WIDENED: EvolutionAction.PROPOSE,
    ChangeKind.TYPE_CONFLICT: EvolutionAction.QUARANTINE,
    ChangeKind.POSITION_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    ChangeKind.FIELD_MISSING: EvolutionAction.IGNORE,
    ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE,
}
MANUAL_ACTIONS = {
    ChangeKind.COLUMN_ADDED: EvolutionAction.PROPOSE,
    ChangeKind.FIELD_ADDED: EvolutionAction.PROPOSE,
    ChangeKind.TYPE_WIDENED: EvolutionAction.PROPOSE,
    ChangeKind.TYPE_CONFLICT: EvolutionAction.QUARANTINE,
    ChangeKind.POSITION_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    ChangeKind.FIELD_MISSING: EvolutionAction.IGNORE,
    ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE,
}
STRICT_ACTIONS = {
    ChangeKind.COLUMN_ADDED: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_ADDED: EvolutionAction.QUARANTINE,
    ChangeKind.TYPE_WIDENED: EvolutionAction.QUARANTINE,
    ChangeKind.TYPE_CONFLICT: EvolutionAction.QUARANTINE,
    ChangeKind.POSITION_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    ChangeKind.FIELD_MISSING: EvolutionAction.IGNORE,
    ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE,
}
PRESET_ACTIONS = {
    EvolutionPreset.AUTO: AUTO_ACTIONS,
    EvolutionPreset.ADDITIVE: ADDITIVE_ACTIONS,
    EvolutionPreset.MANUAL: MANUAL_ACTIONS,
    EvolutionPreset.STRICT: STRICT_ACTIONS,
}
UNAPPLICABLE_KINDS = [
    ChangeKind.COLUMN_MISSING,
    ChangeKind.FIELD_MISSING,
    ChangeKind.TYPE_NARROWER_IN_FILE,
    ChangeKind.TYPE_CONFLICT,
    ChangeKind.POSITION_MISMATCH,
    ChangeKind.FIELD_CASE_MISMATCH,
]
APPLICABLE_KINDS = [
    ChangeKind.COLUMN_ADDED,
    ChangeKind.FIELD_ADDED,
    ChangeKind.TYPE_WIDENED,
]


class TestEvolutionPreset:
    @pytest.mark.parametrize(
        ("preset", "value"),
        [
            (EvolutionPreset.AUTO, "auto"),
            (EvolutionPreset.ADDITIVE, "additive"),
            (EvolutionPreset.MANUAL, "manual"),
            (EvolutionPreset.STRICT, "strict"),
        ],
    )
    def test_is_serialised_as_its_name(
        self, preset: EvolutionPreset, value: str
    ) -> None:
        assert preset.value == value
        assert EvolutionPreset(value) is preset

    def test_offers_exactly_four_presets(self) -> None:
        assert [preset.value for preset in EvolutionPreset] == [
            "auto",
            "additive",
            "manual",
            "strict",
        ]

    def test_no_longer_accepts_the_locked_name(self) -> None:
        with pytest.raises(ValueError, match="locked"):
            EvolutionPreset("locked")

    @pytest.mark.parametrize("kind", list(ChangeKind))
    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_assigns_the_documented_action_to_every_change_kind(
        self, preset: EvolutionPreset, kind: ChangeKind
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset)

        assert policy.action(kind) is PRESET_ACTIONS[preset][kind]

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_remembers_which_preset_built_the_policy(
        self, preset: EvolutionPreset
    ) -> None:
        assert EvolutionPolicy.from_preset(preset).preset is preset

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_preset_field_drives_actions_when_constructed_directly(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy(preset=preset)

        assert (
            policy.action(ChangeKind.COLUMN_ADDED)
            is (PRESET_ACTIONS[preset][ChangeKind.COLUMN_ADDED])
        )

    @pytest.mark.parametrize(
        ("preset", "kind", "action"),
        [
            (
                EvolutionPreset.STRICT,
                ChangeKind.TYPE_WIDENED,
                EvolutionAction.APPLY,
            ),
            (
                EvolutionPreset.ADDITIVE,
                ChangeKind.COLUMN_ADDED,
                EvolutionAction.PROPOSE,
            ),
            (
                EvolutionPreset.ADDITIVE,
                ChangeKind.FIELD_ADDED,
                EvolutionAction.IGNORE,
            ),
            (
                EvolutionPreset.MANUAL,
                ChangeKind.FIELD_CASE_MISMATCH,
                EvolutionAction.IGNORE,
            ),
            (
                EvolutionPreset.STRICT,
                ChangeKind.COLUMN_MISSING,
                EvolutionAction.QUARANTINE,
            ),
        ],
    )
    def test_overrides_win_over_the_preset(
        self, preset: EvolutionPreset, kind: ChangeKind, action: EvolutionAction
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, overrides={kind: action})

        assert policy.action(kind) is action

    def test_overrides_leave_other_kinds_with_the_preset_action(self) -> None:
        policy = EvolutionPolicy.from_preset(
            EvolutionPreset.STRICT,
            overrides={ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY},
        )

        assert policy.action(ChangeKind.COLUMN_ADDED) is EvolutionAction.QUARANTINE

    @pytest.mark.parametrize("kind", APPLICABLE_KINDS)
    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_permits_applying_additive_and_widening_kinds(
        self, preset: EvolutionPreset, kind: ChangeKind
    ) -> None:
        policy = EvolutionPolicy.from_preset(
            preset, overrides={kind: EvolutionAction.APPLY}
        )

        assert policy.action(kind) is EvolutionAction.APPLY

    @pytest.mark.parametrize("kind", UNAPPLICABLE_KINDS)
    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_refuses_to_apply_any_other_kind(
        self, preset: EvolutionPreset, kind: ChangeKind
    ) -> None:
        with pytest.raises(PolicyError):
            EvolutionPolicy.from_preset(preset, overrides={kind: EvolutionAction.APPLY})

    def test_refuses_to_apply_a_destructive_kind_when_constructed_directly(
        self,
    ) -> None:
        with pytest.raises(PolicyError):
            EvolutionPolicy(
                {ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.APPLY},
                preset=EvolutionPreset.ADDITIVE,
            )

    def test_default_policy_is_the_auto_preset(self) -> None:
        assert EvolutionPolicy() == EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
        assert EvolutionPolicy().preset is EvolutionPreset.AUTO

    def test_field_case_mismatch_is_quarantined_by_default(self) -> None:
        policy = EvolutionPolicy()

        assert policy.action(ChangeKind.FIELD_CASE_MISMATCH) is (
            EvolutionAction.QUARANTINE
        )

    def test_from_preset_passes_bootstrap_through(self) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.MANUAL, bootstrap=True)

        assert policy.bootstrap is True
        assert EvolutionPolicy.from_preset(EvolutionPreset.MANUAL).bootstrap is False

    def test_from_preset_treats_missing_overrides_as_empty(self) -> None:
        assert EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE, overrides=None
        ) == EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE, overrides={})

    def test_fields_keep_their_order_and_stay_positional(self) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY},
            True,
            EvolutionPreset.ADDITIVE,
            SPARK_4,
        )

        assert [field.name for field in fields(EvolutionPolicy)] == [
            "overrides",
            "bootstrap",
            "preset",
            "readers",
        ]
        assert policy.bootstrap is True
        assert policy.preset is EvolutionPreset.ADDITIVE
        assert policy.readers == SPARK_4
        assert policy.action(ChangeKind.TYPE_WIDENED) is EvolutionAction.APPLY


class TestEvolutionPolicyReaders:
    def test_readers_are_unknown_by_default(self) -> None:
        assert EvolutionPolicy().readers == ReaderSet.unknown()
        assert EvolutionPolicy.from_preset(EvolutionPreset.MANUAL).readers == (
            ReaderSet.unknown()
        )

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_from_preset_stores_the_readers(self, preset: EvolutionPreset) -> None:
        readers = ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4))

        policy = EvolutionPolicy.from_preset(preset, readers=readers)

        assert policy.readers == readers
        assert policy.preset is preset

    def test_from_preset_keeps_readers_beside_overrides_and_bootstrap(self) -> None:
        policy = EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY},
            True,
            SPARK_3_5,
        )

        assert policy.readers == SPARK_3_5
        assert policy.bootstrap is True
        assert policy.action(ChangeKind.TYPE_WIDENED) is EvolutionAction.APPLY

    def test_policies_differing_only_in_readers_are_different(self) -> None:
        spark_3_5 = EvolutionPolicy(readers=SPARK_3_5)
        spark_4 = EvolutionPolicy(readers=SPARK_4)

        assert spark_3_5 != spark_4
        assert spark_3_5 != EvolutionPolicy()
        assert len({spark_3_5, spark_4, EvolutionPolicy()}) == 3

    def test_policies_with_the_same_readers_in_another_order_are_equal(self) -> None:
        first = EvolutionPolicy(readers=ReaderSet((Reader.SPARK_4, Reader.ATHENA_V3)))
        second = EvolutionPolicy(readers=ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4)))

        assert first == second
        assert hash(first) == hash(second)

    def test_readers_do_not_change_the_requested_actions(self) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.AUTO, readers=SPARK_3_5)

        assert policy.action(ChangeKind.TYPE_WIDENED) is EvolutionAction.APPLY


class TestEvolutionPolicyImmutability:
    def test_equal_overrides_give_equal_policies_with_equal_hashes(self) -> None:
        first = EvolutionPolicy(
            {
                ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
                ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
            }
        )
        second = EvolutionPolicy(
            {
                ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
                ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
            }
        )

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    def test_different_overrides_give_different_policies(self) -> None:
        applying = EvolutionPolicy({ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY})
        proposing = EvolutionPolicy({ChangeKind.COLUMN_ADDED: EvolutionAction.PROPOSE})

        assert applying != proposing
        assert len({applying, proposing}) == 2

    def test_changing_the_source_dictionary_does_not_change_the_policy(self) -> None:
        overrides = {ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY}
        policy = EvolutionPolicy(overrides, preset=EvolutionPreset.MANUAL)

        overrides[ChangeKind.COLUMN_ADDED] = EvolutionAction.QUARANTINE
        overrides[ChangeKind.FIELD_ADDED] = EvolutionAction.APPLY

        assert policy.action(ChangeKind.COLUMN_ADDED) is EvolutionAction.APPLY
        assert policy.action(ChangeKind.FIELD_ADDED) is EvolutionAction.PROPOSE

    def test_exposes_overrides_as_a_mapping_without_item_assignment(self) -> None:
        policy = EvolutionPolicy({ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY})

        assert isinstance(policy.overrides, Mapping)
        assert policy.overrides[ChangeKind.COLUMN_ADDED] is EvolutionAction.APPLY
        assert not hasattr(policy.overrides, "__setitem__")

    def test_attributes_cannot_be_reassigned(self) -> None:
        policy = EvolutionPolicy()
        attribute = "bootstrap"

        with pytest.raises(FrozenInstanceError):
            setattr(policy, attribute, True)

    def test_has_no_instance_dictionary(self) -> None:
        assert not hasattr(EvolutionPolicy(), "__dict__")


class TestSchemaEvolverFieldCaseMismatch:
    def test_default_policy_quarantines_a_case_only_field_rename(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("item", "struct<orderId:string>")),
            schema(("item", "struct<orderid:string>")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert [change.path for change in decision.blocking] == ["item.orderId"]

    def test_ignored_mismatch_keeps_the_catalog_field_name_while_adding_fields(
        self,
    ) -> None:
        policy = EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            overrides={ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.IGNORE},
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("item", "struct<orderId:string>")),
            schema(("item", "struct<orderid:string,color:string>")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(
            ("item", "struct<orderId:string,color:string>")
        )
        assert [change.path for change in decision.ignored] == ["item.orderId"]
        assert [change.path for change in decision.applied] == ["item.color"]

    def test_applied_widening_keeps_the_catalog_field_name(self) -> None:
        policy = EvolutionPolicy(
            {
                ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
                ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.IGNORE,
            },
            readers=SPARK_4,
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("item", "struct<orderId:int>")),
            schema(("item", "struct<orderid:bigint>")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("item", "struct<orderId:bigint>"))


class TestSchemaEvolverPresets:
    def test_additive_preset_applies_a_new_top_level_column(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(
            schema(("id", "string")),
            schema(("id", "string"), ("extra", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("id", "string"), ("extra", "int"))
        assert [change.path for change in decision.applied] == ["extra"]

    def test_additive_preset_applies_a_new_nested_field(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(
            schema(("item", "struct<type:string>")),
            schema(("item", "struct<type:string,sku:string>")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("item", "struct<type:string,sku:string>"))

    def test_additive_preset_proposes_a_widening(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(schema(("n", "int")), schema(("n", "bigint")), BY_NAME)

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == schema(("n", "int"))
        assert [change.path for change in decision.proposed] == ["n"]
        assert decision.blocking == ()

    @pytest.mark.parametrize(
        ("catalog", "observed", "blocking_path"),
        [
            (
                schema(("id", "string")),
                schema(("id", "string"), ("extra", "int")),
                "extra",
            ),
            (
                schema(("item", "struct<type:string>")),
                schema(("item", "struct<type:string,sku:string>")),
                "item.sku",
            ),
        ],
    )
    def test_strict_preset_quarantines_additions(
        self, catalog: Schema, observed: Schema, blocking_path: str
    ) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.STRICT), PARQUET
        ).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target == catalog
        assert [change.path for change in decision.blocking] == [blocking_path]

    def test_strict_preset_accepts_an_unchanged_schema(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.STRICT), PARQUET
        ).decide(
            schema(("id", "string"), ("old", "int")),
            schema(("id", "string")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert [change.path for change in decision.ignored] == ["old"]


class TestFieldCaseMismatchThroughContainers:
    def setup_method(self) -> None:
        self.comparator = SchemaComparator(ResolutionMode.BY_NAME)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "expected"),
        [
            (
                "map<struct<Id:int>,string>",
                "map<struct<id:int>,string>",
                [("field_case_mismatch", "m.key.Id")],
            ),
            (
                "map<struct<Id:int>,struct<Name:string>>",
                "map<struct<id:int>,struct<name:string>>",
                [
                    ("field_case_mismatch", "m.key.Id"),
                    ("field_case_mismatch", "m.value.Name"),
                ],
            ),
            (
                "array<array<struct<Id:int>>>",
                "array<array<struct<id:int>>>",
                [("field_case_mismatch", "m.element.element.Id")],
            ),
            (
                "map<string,array<struct<Id:int>>>",
                "map<string,array<struct<id:int>>>",
                [("field_case_mismatch", "m.value.element.Id")],
            ),
        ],
    )
    def test_names_the_catalog_path_through_every_container(
        self, catalog_type: str, observed_type: str, expected: list[tuple[str, str]]
    ) -> None:
        diff = self.comparator.compare(
            schema(("m", catalog_type)), schema(("m", observed_type))
        )

        assert kinds(diff.changes) == expected

    def test_orders_nested_changes_after_the_mismatch_of_their_parent_field(
        self,
    ) -> None:
        diff = self.comparator.compare(
            schema(("s", "struct<a:struct<b:int>,z:int>")),
            schema(("s", "struct<A:struct<B:bigint,c:int>,new:int>")),
        )

        assert kinds(diff.changes) == [
            ("field_case_mismatch", "s.a"),
            ("field_case_mismatch", "s.a.b"),
            ("type_widened", "s.a.b"),
            ("field_added", "s.a.c"),
            ("field_added", "s.new"),
            ("field_missing", "s.z"),
        ]

    def test_lenient_string_still_reports_the_case_mismatch(self) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_NAME, lenient_string=True)

        diff = comparator.compare(
            schema(("s", "struct<Id:string>")), schema(("s", "struct<id:bigint>"))
        )

        assert kinds(diff.changes) == [("field_case_mismatch", "s.Id")]


class TestSchemaMergerThroughContainers:
    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "target_type"),
        [
            (
                "array<struct<id:int,name:string>>",
                "array<struct<name:string,id:int,extra:double>>",
                "array<struct<id:int,name:string,extra:double>>",
            ),
            (
                "map<string,struct<id:int>>",
                "map<string,struct<id:int,extra:string>>",
                "map<string,struct<id:int,extra:string>>",
            ),
            (
                "map<string,array<struct<id:int>>>",
                "map<string,array<struct<id:int,Extra:struct<Deep:int>>>>",
                "map<string,array<struct<id:int,Extra:struct<Deep:int>>>>",
            ),
            (
                "struct<items:array<struct<id:int>>,tail:int>",
                "struct<tail:int,items:array<struct<id:int,extra:int>>>",
                "struct<items:array<struct<id:int,extra:int>>,tail:int>",
            ),
            (
                "struct<b:int,a:int>",
                "struct<a:int,first:int,b:int,second:int>",
                "struct<b:int,a:int,first:int,second:int>",
            ),
            (
                "map<struct<id:int>,string>",
                "map<struct<id:int,extra:int>,string>",
                "map<struct<id:int,extra:int>,string>",
            ),
        ],
    )
    def test_additive_preset_appends_new_fields_to_the_struct_that_gained_them(
        self, catalog_type: str, observed_type: str, target_type: str
    ) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE)

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("id", "string"), ("c", catalog_type)),
            schema(("c", observed_type), ("id", "string")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("id", "string"), ("c", target_type))

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "target_type"),
        [
            ("map<int,string>", "map<bigint,string>", "map<bigint,string>"),
            ("array<array<int>>", "array<array<bigint>>", "array<array<bigint>>"),
            ("array<decimal(10,2)>", "array<decimal(12,2)>", "array<decimal(12,2)>"),
            ("map<string,varchar(5)>", "map<string,string>", "map<string,string>"),
            (
                "map<string,struct<a:int,b:float>>",
                "map<string,struct<a:bigint,b:double>>",
                "map<string,struct<a:bigint,b:double>>",
            ),
        ],
    )
    def test_applied_widenings_reach_keys_elements_and_values(
        self, catalog_type: str, observed_type: str, target_type: str
    ) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY}, readers=SPARK_4
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("c", target_type))

    def test_ignored_mismatch_keeps_catalog_names_when_a_field_is_added_deep(
        self,
    ) -> None:
        policy = EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            overrides={ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.IGNORE},
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", "map<string,array<struct<orderId:string>>>")),
            schema(("c", "map<string,array<struct<orderid:string,Color:string>>>")),
            BY_NAME,
        )

        assert decision.target == schema(
            ("c", "map<string,array<struct<orderId:string,Color:string>>>")
        )
        assert kinds(decision.ignored) == [
            ("field_case_mismatch", "c.value.element.orderId")
        ]

    def test_ignored_mismatch_keeps_catalog_names_when_a_type_widens_deep(
        self,
    ) -> None:
        policy = EvolutionPolicy(
            {
                ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
                ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.IGNORE,
            },
            readers=SPARK_4,
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", "map<string,array<struct<productId:int,keep:int>>>")),
            schema(("c", "map<string,array<struct<PRODUCTID:bigint,keep:int>>>")),
            BY_NAME,
        )

        assert decision.target == schema(
            ("c", "map<string,array<struct<productId:bigint,keep:int>>>")
        )

    def test_applies_an_addition_and_a_widening_in_one_decision(self) -> None:
        policy = EvolutionPolicy.from_preset(
            EvolutionPreset.ADDITIVE,
            overrides={ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY},
            readers=SPARK_4,
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("n", "int"), ("item", "struct<type:string>")),
            schema(("n", "bigint"), ("item", "struct<type:string,sku:string>")),
            BY_NAME,
        )

        assert decision.target == schema(
            ("n", "bigint"), ("item", "struct<type:string,sku:string>")
        )
        assert kinds(decision.applied) == [
            ("type_widened", "n"),
            ("field_added", "item.sku"),
        ]


class TestSchemaEvolverDecisionContent:
    def test_strict_preset_blocks_additions_and_widenings_and_proposes_nothing(
        self,
    ) -> None:
        catalog = schema(
            ("id", "string"),
            ("n", "int"),
            ("item", "struct<type:string>"),
            ("old", "int"),
        )
        observed = schema(
            ("id", "string"),
            ("n", "bigint"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.STRICT), PARQUET
        ).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target == catalog
        assert kinds(decision.blocking) == [
            ("type_widened", "n"),
            ("field_added", "item.sku"),
            ("column_added", "extra"),
        ]
        assert decision.applied == ()
        assert decision.proposed == ()
        assert kinds(decision.ignored) == [("column_missing", "old")]

    def test_additive_preset_applies_nothing_beside_a_blocking_type_conflict(
        self,
    ) -> None:
        catalog = schema(("n", "int"), ("item", "struct<type:string>"))
        observed = schema(
            ("n", "string"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target == catalog
        assert kinds(decision.blocking) == [("type_conflict", "n")]
        assert decision.applied == ()
        assert kinds(decision.proposed) == [
            ("field_added", "item.sku"),
            ("column_added", "extra"),
        ]

    def test_additive_preset_applies_additions_beside_a_proposed_widening(
        self,
    ) -> None:
        catalog = schema(("n", "int"), ("item", "struct<type:string>"))
        observed = schema(
            ("n", "bigint"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(
            ("n", "int"), ("item", "struct<type:string,sku:string>"), ("extra", "int")
        )
        assert kinds(decision.proposed) == [("type_widened", "n")]
        assert kinds(decision.applied) == [
            ("field_added", "item.sku"),
            ("column_added", "extra"),
        ]
        assert decision.blocking == ()

    def test_additive_preset_applies_nothing_beside_a_case_mismatch(self) -> None:
        catalog = schema(("item", "struct<orderId:string>"))
        observed = schema(("item", "struct<orderid:string,color:string>"))

        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE), PARQUET
        ).decide(catalog, observed, BY_NAME)

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target == catalog
        assert decision.applied == ()
        assert kinds(decision.blocking) == [("field_case_mismatch", "item.orderId")]
        assert kinds(decision.proposed) == [("field_added", "item.color")]

    def test_ignored_mismatch_alone_leaves_the_catalog_unchanged(self) -> None:
        catalog = schema(("item", "struct<orderId:string>"))
        policy = EvolutionPolicy(
            {ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.IGNORE}
        )

        decision = SchemaEvolver(policy, PARQUET).decide(
            catalog, schema(("item", "struct<orderid:string>")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == catalog
        assert not decision.changes_schema
        assert kinds(decision.ignored) == [("field_case_mismatch", "item.orderId")]


class TestEvolutionDecisionFlags:
    @pytest.mark.parametrize(
        ("outcome", "registers_data", "changes_schema"),
        [
            (EvolutionOutcome.UNCHANGED, True, False),
            (EvolutionOutcome.EVOLVE, True, True),
            (EvolutionOutcome.CREATE, True, True),
            (EvolutionOutcome.QUARANTINE, False, False),
        ],
    )
    def test_reports_whether_data_registers_and_the_schema_changes(
        self, outcome: EvolutionOutcome, registers_data: bool, changes_schema: bool
    ) -> None:
        decision = EvolutionDecision(outcome, None)

        assert decision.registers_data is registers_data
        assert decision.changes_schema is changes_schema

    def test_resolves_nothing_unless_told_otherwise(self) -> None:
        assert EvolutionDecision(EvolutionOutcome.UNCHANGED, None).resolved == ()

    def test_keeps_the_resolved_changes_it_was_built_with(self) -> None:
        resolved = ResolvedChange(
            WIDENED_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
        )

        decision = EvolutionDecision(
            EvolutionOutcome.UNCHANGED, None, resolved=(resolved,)
        )

        assert decision.resolved == (resolved,)


class TestEvolutionPolicyIdentityAndSource:
    def test_policies_with_different_presets_are_different(self) -> None:
        manual = EvolutionPolicy.from_preset(EvolutionPreset.MANUAL)
        additive = EvolutionPolicy.from_preset(EvolutionPreset.ADDITIVE)

        assert manual != additive
        assert len({manual, additive}) == 2

    def test_policies_with_different_bootstrap_are_different(self) -> None:
        closed = EvolutionPolicy()
        open_ = EvolutionPolicy(bootstrap=True)

        assert closed != open_
        assert len({closed, open_}) == 2

    def test_accepts_any_mapping_of_overrides(self) -> None:
        overrides = {ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY}

        from_proxy = EvolutionPolicy(
            MappingProxyType(overrides), preset=EvolutionPreset.MANUAL
        )
        from_preset = EvolutionPolicy.from_preset(
            EvolutionPreset.MANUAL, MappingProxyType(overrides)
        )

        assert from_proxy.action(ChangeKind.COLUMN_ADDED) is EvolutionAction.APPLY
        assert (
            from_proxy
            == EvolutionPolicy(overrides, preset=EvolutionPreset.MANUAL)
            == from_preset
        )

    def test_does_not_follow_later_changes_to_a_backing_dictionary(self) -> None:
        backing = {ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY}
        policy = EvolutionPolicy(
            MappingProxyType(backing), preset=EvolutionPreset.MANUAL
        )
        hash_before = hash(policy)

        backing[ChangeKind.COLUMN_ADDED] = EvolutionAction.QUARANTINE
        backing[ChangeKind.FIELD_ADDED] = EvolutionAction.APPLY

        assert policy.action(ChangeKind.COLUMN_ADDED) is EvolutionAction.APPLY
        assert policy.action(ChangeKind.FIELD_ADDED) is EvolutionAction.PROPOSE
        assert hash(policy) == hash_before

    @pytest.mark.parametrize("kind", UNAPPLICABLE_KINDS)
    def test_policy_error_names_the_refused_change_kind(self, kind: ChangeKind) -> None:
        with pytest.raises(PolicyError, match=kind.value):
            EvolutionPolicy({kind: EvolutionAction.APPLY})


ALL_NAMED_READERS = ReaderSet(
    (Reader.ATHENA_V3, Reader.SPARK_3_5, Reader.SPARK_4, Reader.HIVE_3)
)
STORAGES = [
    pytest.param(PARQUET, id="parquet"),
    pytest.param(CSV, id="csv"),
    pytest.param(JSON, id="json"),
]
STORAGES_BY_NAME = [
    pytest.param(PARQUET, "parquet", id="parquet"),
    pytest.param(CSV, "csv", id="csv"),
    pytest.param(JSON, "json", id="json"),
]
SMALL_INTEGER_WIDENINGS = [
    pytest.param("tinyint", "smallint", id="tinyint-to-smallint"),
    pytest.param("smallint", "int", id="smallint-to-int"),
    pytest.param("tinyint", "int", id="tinyint-to-int"),
]
WIDENINGS_APPLIED = [
    pytest.param(PARQUET, ATHENA_V3, "int", "bigint", id="parquet-athena-bigint"),
    pytest.param(PARQUET, SPARK_4, "float", "double", id="parquet-spark-4-double"),
    pytest.param(
        PARQUET, SPARK_4, "decimal(10,2)", "decimal(12,2)", id="parquet-spark-4-decimal"
    ),
    pytest.param(PARQUET, SPARK_3_5, "tinyint", "int", id="parquet-spark-3-5-small"),
    pytest.param(
        PARQUET, SPARK_3_5, "varchar(10)", "string", id="parquet-spark-3-5-varchar"
    ),
    pytest.param(CSV, SPARK_3_5, "int", "bigint", id="csv-spark-3-5-bigint"),
    pytest.param(
        JSON,
        ALL_NAMED_READERS,
        "decimal(10,2)",
        "decimal(12,2)",
        id="json-every-reader-decimal",
    ),
    pytest.param(
        PARQUET, ReaderSet.unknown(), "smallint", "int", id="parquet-unknown-small"
    ),
    pytest.param(
        CSV, ReaderSet.unknown(), "tinyint", "smallint", id="csv-unknown-small"
    ),
]
WIDENINGS_DOWNGRADED = [
    pytest.param(
        PARQUET,
        SPARK_3_5,
        "int",
        "bigint",
        "readerUnsafe:parquet:int->bigint",
        id="parquet-spark-3-5-bigint",
    ),
    pytest.param(
        PARQUET,
        SPARK_3_5,
        "float",
        "double",
        "readerUnsafe:parquet:float->double",
        id="parquet-spark-3-5-double",
    ),
    pytest.param(
        PARQUET,
        SPARK_3_5,
        "decimal(10,2)",
        "decimal(12,2)",
        "readerUnsafe:parquet:decimal(10,2)->decimal(12,2)",
        id="parquet-spark-3-5-decimal",
    ),
    pytest.param(
        PARQUET,
        ATHENA_V3,
        "decimal(10,2)",
        "decimal(12,2)",
        "readerUnsafe:parquet:decimal(10,2)->decimal(12,2)",
        id="parquet-athena-decimal-is-unverified",
    ),
    pytest.param(
        PARQUET,
        ReaderSet((Reader.HIVE_3,)),
        "int",
        "bigint",
        "readerUnsafe:parquet:int->bigint",
        id="parquet-hive-3-bigint-is-unverified",
    ),
    pytest.param(
        PARQUET,
        ReaderSet((Reader.ATHENA_V3, Reader.SPARK_3_5)),
        "int",
        "bigint",
        "readerUnsafe:parquet:int->bigint",
        id="parquet-one-unsafe-reader-among-several",
    ),
    pytest.param(
        PARQUET,
        SPARK_4,
        "char(5)",
        "string",
        "readerUnsafe:parquet:char(5)->string",
        id="parquet-char-is-never-safe",
    ),
    pytest.param(
        CSV,
        SPARK_4,
        "char(5)",
        "char(10)",
        "readerUnsafe:csv:char(5)->char(10)",
        id="csv-char-is-never-safe",
    ),
    pytest.param(
        CSV,
        ReaderSet.unknown(),
        "int",
        "bigint",
        "readerUnsafe:csv:int->bigint",
        id="csv-unknown-bigint",
    ),
    pytest.param(
        JSON,
        ReaderSet.unknown(),
        "float",
        "double",
        "readerUnsafe:json:float->double",
        id="json-unknown-double",
    ),
    pytest.param(
        PARQUET,
        ReaderSet.unknown(),
        "varchar(10)",
        "varchar(20)",
        "readerUnsafe:parquet:varchar(10)->varchar(20)",
        id="parquet-unknown-varchar",
    ),
]
NARROWER_IN_FILE_IGNORED = [
    pytest.param(PARQUET, SPARK_4, "bigint", "int", id="parquet-spark-4-bigint"),
    pytest.param(PARQUET, ATHENA_V3, "bigint", "int", id="parquet-athena-bigint"),
    pytest.param(CSV, SPARK_3_5, "bigint", "int", id="csv-spark-3-5-bigint"),
    pytest.param(JSON, SPARK_3_5, "bigint", "int", id="json-spark-3-5-bigint"),
    pytest.param(
        PARQUET, SPARK_4, "decimal(12,2)", "decimal(10,2)", id="parquet-spark-4-decimal"
    ),
    pytest.param(CSV, SPARK_4, "string", "varchar(5)", id="csv-spark-4-varchar"),
    pytest.param(PARQUET, ReaderSet.unknown(), "int", "tinyint", id="unknown-small"),
]
NARROWER_IN_FILE_QUARANTINED = [
    pytest.param(
        PARQUET,
        SPARK_3_5,
        "bigint",
        "int",
        "readerUnsafe:parquet:int->bigint",
        id="parquet-spark-3-5-bigint",
    ),
    pytest.param(
        PARQUET,
        ATHENA_V3,
        "decimal(12,2)",
        "decimal(10,2)",
        "readerUnsafe:parquet:decimal(10,2)->decimal(12,2)",
        id="parquet-athena-decimal-is-unverified",
    ),
    pytest.param(
        CSV,
        ReaderSet.unknown(),
        "bigint",
        "int",
        "readerUnsafe:csv:int->bigint",
        id="csv-unknown-bigint",
    ),
    pytest.param(
        PARQUET,
        ReaderSet.unknown(),
        "string",
        "varchar(5)",
        "readerUnsafe:parquet:varchar(5)->string",
        id="parquet-unknown-varchar",
    ),
    pytest.param(
        CSV,
        SPARK_4,
        "string",
        "char(5)",
        "readerUnsafe:csv:char(5)->string",
        id="csv-char-is-never-safe",
    ),
]
NESTED_WIDENINGS = [
    pytest.param("struct<n:int>", "struct<n:bigint>", "c.n", id="struct-field"),
    pytest.param("array<int>", "array<bigint>", "c.element", id="array-element"),
    pytest.param("map<string,int>", "map<string,bigint>", "c.value", id="map-value"),
    pytest.param("map<int,string>", "map<bigint,string>", "c.key", id="map-key"),
    pytest.param(
        "struct<items:array<struct<n:int>>>",
        "struct<items:array<struct<n:bigint>>>",
        "c.items.element.n",
        id="deeply-nested-field",
    ),
]


class TestResolvedChange:
    def test_keeps_the_change_and_both_actions(self) -> None:
        resolved = ResolvedChange(
            WIDENED_COLUMN, EvolutionAction.APPLY, EvolutionAction.APPLY
        )

        assert resolved.change == WIDENED_COLUMN
        assert resolved.requested is EvolutionAction.APPLY
        assert resolved.effective is EvolutionAction.APPLY
        assert resolved.reason is None

    @pytest.mark.parametrize(
        ("requested", "effective"),
        [
            (EvolutionAction.APPLY, EvolutionAction.PROPOSE),
            (EvolutionAction.IGNORE, EvolutionAction.QUARANTINE),
        ],
    )
    def test_keeps_the_reason_when_the_effective_action_differs(
        self, requested: EvolutionAction, effective: EvolutionAction
    ) -> None:
        resolved = ResolvedChange(
            WIDENED_COLUMN, requested, effective, UNSAFE_PARQUET_WIDENING
        )

        assert resolved.requested is requested
        assert resolved.effective is effective
        assert resolved.reason == UNSAFE_PARQUET_WIDENING

    @pytest.mark.parametrize(
        "reason",
        [
            pytest.param(None, id="missing"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="blank"),
        ],
    )
    def test_requires_a_reason_when_the_effective_action_differs(
        self, reason: str | None
    ) -> None:
        with pytest.raises(PolicyError):
            ResolvedChange(
                WIDENED_COLUMN, EvolutionAction.APPLY, EvolutionAction.PROPOSE, reason
            )

    @pytest.mark.parametrize("action", list(EvolutionAction))
    def test_rejects_a_reason_when_the_actions_match(
        self, action: EvolutionAction
    ) -> None:
        with pytest.raises(PolicyError):
            ResolvedChange(WIDENED_COLUMN, action, action, UNSAFE_PARQUET_WIDENING)

    def test_attributes_cannot_be_reassigned(self) -> None:
        resolved = ResolvedChange(
            WIDENED_COLUMN, EvolutionAction.APPLY, EvolutionAction.APPLY
        )
        attribute = "effective"

        with pytest.raises(FrozenInstanceError):
            setattr(resolved, attribute, EvolutionAction.PROPOSE)


class TestSchemaEvolverResolvedChanges:
    def test_lists_every_compared_change_once_in_comparator_order(self) -> None:
        catalog = schema(
            ("id", "string"),
            ("n", "int"),
            ("item", "struct<type:string>"),
            ("old", "int"),
        )
        observed = schema(
            ("id", "string"),
            ("n", "bigint"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            catalog, observed, BY_NAME
        )

        assert decision.resolved == (
            ResolvedChange(
                widening("n", "int", "bigint"),
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                UNSAFE_PARQUET_WIDENING,
            ),
            ResolvedChange(
                schema_change(ChangeKind.FIELD_ADDED, "item.sku", None, "string"),
                EvolutionAction.APPLY,
                EvolutionAction.APPLY,
            ),
            ResolvedChange(
                schema_change(ChangeKind.COLUMN_ADDED, "extra", None, "int"),
                EvolutionAction.APPLY,
                EvolutionAction.APPLY,
            ),
            ResolvedChange(
                schema_change(ChangeKind.COLUMN_MISSING, "old", "int", None),
                EvolutionAction.IGNORE,
                EvolutionAction.IGNORE,
            ),
        )

    def test_resolves_changes_of_a_quarantined_decision_too(self) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_4), PARQUET).decide(
            schema(("id", "string"), ("tag", "string")),
            schema(("id", "bigint"), ("tag", "string"), ("extra", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.resolved == (
            ResolvedChange(
                schema_change(ChangeKind.TYPE_CONFLICT, "id", "string", "bigint"),
                EvolutionAction.QUARANTINE,
                EvolutionAction.QUARANTINE,
            ),
            ResolvedChange(
                schema_change(ChangeKind.COLUMN_ADDED, "extra", None, "int"),
                EvolutionAction.APPLY,
                EvolutionAction.APPLY,
            ),
        )

    def test_groups_changes_by_their_effective_action(self) -> None:
        catalog = schema(("n", "int"), ("old", "int"), ("item", "struct<type:string>"))
        observed = schema(
            ("n", "bigint"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            catalog, observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert kinds(decision.applied) == [
            ("field_added", "item.sku"),
            ("column_added", "extra"),
        ]
        assert kinds(decision.proposed) == [("type_widened", "n")]
        assert decision.blocking == ()
        assert kinds(decision.ignored) == [("column_missing", "old")]
        assert decision.target == schema(
            ("n", "int"),
            ("old", "int"),
            ("item", "struct<type:string,sku:string>"),
            ("extra", "int"),
        )

    def test_unchanged_schema_resolves_nothing(self) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_4), PARQUET).decide(
            schema(("id", "string")), schema(("id", "string")), BY_NAME
        )

        assert decision.resolved == ()

    def test_bootstrap_creation_resolves_nothing(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, schema(("id", "string")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.CREATE
        assert decision.resolved == ()

    def test_missing_table_quarantine_resolves_nothing(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            None, schema(("id", "string")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.resolved == ()


class TestSchemaEvolverReaderSafetyForWidenings:
    @pytest.mark.parametrize(
        ("storage", "readers", "catalog_type", "observed_type"), WIDENINGS_APPLIED
    )
    def test_auto_applies_a_widening_every_reader_can_read(
        self,
        storage: FileFormat,
        readers: ReaderSet,
        catalog_type: str,
        observed_type: str,
    ) -> None:
        decision = decide_one_column(
            auto_policy(readers), storage, catalog_type, observed_type
        )

        change = widening("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("n", observed_type))
        assert decision.applied == (change,)
        assert decision.proposed == ()
        assert decision.resolved == (
            ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY),
        )

    @pytest.mark.parametrize(
        ("storage", "readers", "catalog_type", "observed_type", "reason"),
        WIDENINGS_DOWNGRADED,
    )
    def test_auto_proposes_instead_of_applying_a_widening_some_reader_cannot_read(
        self,
        storage: FileFormat,
        readers: ReaderSet,
        catalog_type: str,
        observed_type: str,
        reason: str,
    ) -> None:
        decision = decide_one_column(
            auto_policy(readers), storage, catalog_type, observed_type
        )

        change = widening("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.registers_data
        assert decision.target == schema(("n", catalog_type))
        assert decision.applied == ()
        assert decision.proposed == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change, EvolutionAction.APPLY, EvolutionAction.PROPOSE, reason
            ),
        )

    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_explicit_apply_override_does_not_bypass_reader_safety(
        self, storage: FileFormat, format_name: str
    ) -> None:
        policy = EvolutionPolicy({ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY})

        decision = decide_one_column(policy, storage, "int", "bigint")

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.applied == ()
        assert decision.proposed == (WIDENED_COLUMN,)
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                f"readerUnsafe:{format_name}:int->bigint",
            ),
        )

    def test_explicit_apply_override_applies_when_every_reader_is_safe(self) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY}, readers=SPARK_4
        )

        decision = decide_one_column(policy, PARQUET, "int", "bigint")

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (WIDENED_COLUMN,)

    @pytest.mark.parametrize("storage", STORAGES)
    @pytest.mark.parametrize(("catalog_type", "observed_type"), SMALL_INTEGER_WIDENINGS)
    def test_auto_applies_small_integer_widenings_for_unknown_readers(
        self,
        storage: FileFormat,
        catalog_type: str,
        observed_type: str,
    ) -> None:
        decision = decide_one_column(
            auto_policy(ReaderSet.unknown()), storage, catalog_type, observed_type
        )

        change = widening("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (change,)
        assert decision.resolved == (
            ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY),
        )

    @pytest.mark.parametrize(
        "preset", [EvolutionPreset.ADDITIVE, EvolutionPreset.MANUAL]
    )
    @pytest.mark.parametrize("readers", [ReaderSet.unknown(), SPARK_4])
    def test_presets_that_only_propose_widenings_do_not_blame_the_readers(
        self, preset: EvolutionPreset, readers: ReaderSet
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, readers=readers)

        decision = decide_one_column(policy, PARQUET, "int", "bigint")

        assert decision.proposed == (WIDENED_COLUMN,)
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
            ),
        )

    @pytest.mark.parametrize("readers", [ReaderSet.unknown(), SPARK_3_5, SPARK_4])
    def test_strict_preset_still_quarantines_widenings(
        self, readers: ReaderSet
    ) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.STRICT, readers=readers)

        decision = decide_one_column(policy, PARQUET, "int", "bigint")

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (WIDENED_COLUMN,)
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
            ),
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"),
        NESTED_WIDENINGS,
    )
    def test_nested_widenings_are_judged_by_the_field_types(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        change = widening(path, "int", "bigint")
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.proposed == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    def test_nested_widenings_apply_when_every_reader_can_read_the_field_types(
        self,
    ) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_4), PARQUET).decide(
            schema(("c", "struct<n:int>")), schema(("c", "struct<n:bigint>")), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("c", "struct<n:bigint>"))
        assert decision.applied == (widening("c.n", "int", "bigint"),)


class TestSchemaEvolverReaderSafetyForNarrowerFiles:
    @pytest.mark.parametrize(
        ("storage", "readers", "catalog_type", "observed_type"),
        NARROWER_IN_FILE_IGNORED,
    )
    def test_ignores_a_narrower_file_every_reader_can_read(
        self,
        storage: FileFormat,
        readers: ReaderSet,
        catalog_type: str,
        observed_type: str,
    ) -> None:
        policy = EvolutionPolicy(readers=readers)

        decision = decide_one_column(policy, storage, catalog_type, observed_type)

        change = narrower_in_file("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.registers_data
        assert decision.ignored == (change,)
        assert decision.blocking == ()
        assert decision.resolved == (
            ResolvedChange(change, EvolutionAction.IGNORE, EvolutionAction.IGNORE),
        )

    @pytest.mark.parametrize(
        ("storage", "readers", "catalog_type", "observed_type", "reason"),
        NARROWER_IN_FILE_QUARANTINED,
    )
    def test_quarantines_a_narrower_file_some_reader_cannot_read(
        self,
        storage: FileFormat,
        readers: ReaderSet,
        catalog_type: str,
        observed_type: str,
        reason: str,
    ) -> None:
        policy = EvolutionPolicy(readers=readers)

        decision = decide_one_column(policy, storage, catalog_type, observed_type)

        change = narrower_in_file("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.target == schema(("n", catalog_type))
        assert decision.blocking == (change,)
        assert decision.ignored == ()
        assert decision.resolved == (
            ResolvedChange(
                change, EvolutionAction.IGNORE, EvolutionAction.QUARANTINE, reason
            ),
        )

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_every_preset_quarantines_an_unsafe_narrower_file(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, readers=SPARK_3_5)

        decision = decide_one_column(policy, PARQUET, "bigint", "int")

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (narrower_in_file("n", "bigint", "int"),)

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_every_preset_ignores_a_safe_narrower_file(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, readers=SPARK_4)

        decision = decide_one_column(policy, PARQUET, "bigint", "int")

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.ignored == (narrower_in_file("n", "bigint", "int"),)

    def test_nested_narrower_files_are_judged_by_the_field_types(self) -> None:
        policy = EvolutionPolicy(readers=SPARK_3_5)

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", "struct<n:bigint>")), schema(("c", "struct<n:int>")), BY_NAME
        )

        change = narrower_in_file("c.n", "bigint", "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.IGNORE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    def test_an_unsafe_narrower_file_blocks_the_additions_beside_it(self) -> None:
        decision = SchemaEvolver(
            EvolutionPolicy.from_preset(EvolutionPreset.AUTO, readers=SPARK_3_5),
            PARQUET,
        ).decide(
            schema(("n", "bigint")),
            schema(("n", "int"), ("extra", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.applied == ()
        assert kinds(decision.blocking) == [("type_narrower_in_file", "n")]
        assert kinds(decision.proposed) == [("column_added", "extra")]


NARROWER_COLUMN = narrower_in_file("n", "bigint", "int")
POSITIONAL = SchemaComparator(ResolutionMode.BY_POSITION)
POSITIONAL_COMPARATORS = [
    pytest.param(POSITIONAL, id="named"),
    pytest.param(
        SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False), id="unnamed"
    ),
]
TEXT_STORAGES = [
    pytest.param(CSV, "csv", id="csv"),
    pytest.param(JSON, "json", id="json"),
]
READERS_OF_EVERY_KIND = [
    pytest.param(ReaderSet.unknown(), id="unknown"),
    pytest.param(SPARK_3_5, id="spark-3.5"),
    pytest.param(SPARK_4, id="spark-4"),
]
OVERRIDES_THAT_SKIP_READER_SAFETY = [
    pytest.param(
        ChangeKind.TYPE_WIDENED,
        EvolutionAction.PROPOSE,
        WIDENED_COLUMN,
        id="widening-proposed",
    ),
    pytest.param(
        ChangeKind.TYPE_WIDENED,
        EvolutionAction.QUARANTINE,
        WIDENED_COLUMN,
        id="widening-quarantined",
    ),
    pytest.param(
        ChangeKind.TYPE_WIDENED,
        EvolutionAction.IGNORE,
        WIDENED_COLUMN,
        id="widening-ignored",
    ),
    pytest.param(
        ChangeKind.TYPE_NARROWER_IN_FILE,
        EvolutionAction.QUARANTINE,
        NARROWER_COLUMN,
        id="narrower-quarantined",
    ),
]
KINDS_WITHOUT_READER_SAFETY = [
    kind
    for kind in ChangeKind
    if kind not in (ChangeKind.TYPE_WIDENED, ChangeKind.TYPE_NARROWER_IN_FILE)
]
NESTED_NARROWER_FILES = [
    pytest.param("struct<n:bigint>", "struct<n:int>", "c.n", id="struct-field"),
    pytest.param("array<bigint>", "array<int>", "c.element", id="array-element"),
    pytest.param("map<string,bigint>", "map<string,int>", "c.value", id="map-value"),
    pytest.param("map<bigint,string>", "map<int,string>", "c.key", id="map-key"),
    pytest.param(
        "struct<items:array<struct<n:bigint>>>",
        "struct<items:array<struct<n:int>>>",
        "c.items.element.n",
        id="deeply-nested-field",
    ),
]
NESTED_LEAF_WIDENINGS = [
    pytest.param(
        "array<float>",
        "array<double>",
        "c.element",
        "float",
        "double",
        id="array-float",
    ),
    pytest.param(
        "map<string,decimal(10,2)>",
        "map<string,decimal(12,2)>",
        "c.value",
        "decimal(10,2)",
        "decimal(12,2)",
        id="map-decimal",
    ),
    pytest.param(
        "struct<a:struct<d:decimal(10,2)>>",
        "struct<a:struct<d:decimal(12,2)>>",
        "c.a.d",
        "decimal(10,2)",
        "decimal(12,2)",
        id="struct-decimal",
    ),
]
NESTED_VARCHAR_WIDENINGS = [
    pytest.param(
        "array<varchar(5)>",
        "array<string>",
        "c.element",
        "varchar(5)",
        "string",
        id="array-element",
    ),
    pytest.param(
        "map<string,varchar(5)>",
        "map<string,varchar(9)>",
        "c.value",
        "varchar(5)",
        "varchar(9)",
        id="map-value",
    ),
    pytest.param(
        "struct<s:varchar(5)>",
        "struct<s:string>",
        "c.s",
        "varchar(5)",
        "string",
        id="struct-field",
    ),
]
CHAR_AND_VARCHAR_NARROWER_FILES = [
    pytest.param(
        "varchar(10)",
        "char(10)",
        "readerUnsafe:parquet:char(10)->varchar(10)",
        id="char-file-into-varchar-table",
    ),
    pytest.param(
        "char(10)",
        "varchar(10)",
        "readerUnsafe:parquet:varchar(10)->char(10)",
        id="varchar-file-into-char-table",
    ),
    pytest.param(
        "varchar(10)",
        "char(3)",
        "readerUnsafe:parquet:char(3)->varchar(10)",
        id="shorter-char-file-into-varchar-table",
    ),
    pytest.param(
        "char(5)",
        "char(3)",
        "readerUnsafe:parquet:char(3)->char(5)",
        id="shorter-char-file-into-char-table",
    ),
]
CHAR_AND_VARCHAR_WIDENINGS = [
    pytest.param(
        "char(3)",
        "varchar(10)",
        "readerUnsafe:parquet:char(3)->varchar(10)",
        id="char-to-varchar",
    ),
    pytest.param(
        "varchar(10)",
        "char(20)",
        "readerUnsafe:parquet:varchar(10)->char(20)",
        id="varchar-to-char",
    ),
]
column_names = st.lists(
    st.sampled_from(["a", "b", "c", "d", "e", "f"]), unique=True, max_size=5
)


class TestTypeLatticeRelation:
    @pytest.mark.parametrize(
        "type_text",
        [
            "int",
            "bigint",
            "string",
            "boolean",
            "varchar(10)",
            "char(3)",
            "decimal(10,2)",
            "array<int>",
            "map<string,int>",
            "struct<a:int>",
        ],
    )
    def test_a_type_is_the_same_as_itself(self, type_text: str) -> None:
        parsed = PARSER.parse(type_text)

        assert TypeLattice().relation(parsed, parsed) is Relation.SAME


class TestChangeKindConfigNames:
    @pytest.mark.parametrize(
        ("kind", "name"),
        [
            (ChangeKind.COLUMN_ADDED, "columnAdded"),
            (ChangeKind.COLUMN_MISSING, "columnMissing"),
            (ChangeKind.FIELD_ADDED, "fieldAdded"),
            (ChangeKind.FIELD_MISSING, "fieldMissing"),
            (ChangeKind.FIELD_CASE_MISMATCH, "fieldCaseMismatch"),
            (ChangeKind.TYPE_WIDENED, "typeWidened"),
            (ChangeKind.TYPE_NARROWER_IN_FILE, "typeNarrowerInFile"),
            (ChangeKind.TYPE_CONFLICT, "typeConflict"),
            (ChangeKind.POSITION_MISMATCH, "positionMismatch"),
        ],
    )
    def test_uses_the_camel_case_names_of_the_configuration(
        self, kind: ChangeKind, name: str
    ) -> None:
        assert kind.config_name == name


class TestSchemaComparatorByPositionBoundaries:
    def setup_method(self) -> None:
        self.comparator = POSITIONAL

    @pytest.mark.parametrize("comparator", POSITIONAL_COMPARATORS)
    @pytest.mark.parametrize(
        "table",
        [
            pytest.param(schema(("a", "int")), id="single-column"),
            pytest.param(schema(("a", "int"), ("b", "string")), id="two-columns"),
        ],
    )
    def test_an_empty_header_misses_every_column(
        self, comparator: SchemaComparator, table: Schema
    ) -> None:
        diff = comparator.compare(table, Schema(()))

        assert diff.changes == tuple(
            SchemaChange(ChangeKind.COLUMN_MISSING, column.name, column.type, None)
            for column in table.columns
        )

    @pytest.mark.parametrize("comparator", POSITIONAL_COMPARATORS)
    def test_an_empty_table_adds_every_header_column(
        self, comparator: SchemaComparator
    ) -> None:
        header = schema(("a", "int"), ("b", "string"))

        diff = comparator.compare(Schema(()), header)

        assert diff.changes == (
            SchemaChange(ChangeKind.COLUMN_ADDED, "a", None, PrimitiveType("int")),
            SchemaChange(ChangeKind.COLUMN_ADDED, "b", None, PrimitiveType("string")),
        )

    @pytest.mark.parametrize("comparator", POSITIONAL_COMPARATORS)
    def test_two_empty_schemas_have_no_changes(
        self, comparator: SchemaComparator
    ) -> None:
        assert comparator.compare(Schema(()), Schema(())).changes == ()

    def test_single_column_tables_with_the_same_name_have_no_changes(self) -> None:
        diff = self.comparator.compare(schema(("a", "int")), schema(("A", "string")))

        assert diff.changes == ()

    def test_rotated_columns_are_misaligned_at_every_position(self) -> None:
        changes = self.change_kinds(table=("a", "b", "c"), header=("b", "c", "a"))

        assert changes == [
            ("position_mismatch", "a"),
            ("position_mismatch", "b"),
            ("position_mismatch", "c"),
        ]

    def test_a_swapped_pair_leaves_later_aligned_positions_alone(self) -> None:
        changes = self.change_kinds(
            table=("a", "b", "c", "d"), header=("b", "a", "c", "d")
        )

        assert changes == [("position_mismatch", "a"), ("position_mismatch", "b")]

    def test_unnamed_observation_ignores_names_even_when_they_match_other_columns(
        self,
    ) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False)

        diff = comparator.compare(
            schema(("a", "string"), ("b", "string")), schema(("b", "string"))
        )

        assert kinds(diff.changes) == [("column_missing", "b")]

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(("a", "b", "a"), id="repeated"),
            pytest.param(("a", "b", "A"), id="repeated-in-another-case"),
        ],
    )
    def test_a_header_with_duplicate_names_never_reaches_the_comparison(
        self, names: tuple[str, ...]
    ) -> None:
        with pytest.raises(SchemaError):
            string_columns(*names)

    def change_kinds(
        self, table: tuple[str, ...], header: tuple[str, ...]
    ) -> list[tuple[str, str]]:
        diff = self.comparator.compare(string_columns(*table), string_columns(*header))

        return kinds(diff.changes)

    @given(column_names, column_names)
    def test_follows_the_header_rules_for_any_table_and_header(
        self, table: list[str], header: list[str]
    ) -> None:
        shared = min(len(table), len(header))
        misaligned = [
            name
            for name, other in zip(table[:shared], header[:shared], strict=True)
            if name != other
        ]
        expected = (
            [("position_mismatch", name) for name in misaligned]
            if misaligned
            else [("column_added", name) for name in header[shared:]]
            + [("column_missing", name) for name in table[shared:]]
        )

        diff = self.comparator.compare(string_columns(*table), string_columns(*header))

        assert kinds(diff.changes) == expected

    @given(column_names, column_names)
    def test_counts_columns_only_when_the_observation_has_no_names(
        self, table: list[str], header: list[str]
    ) -> None:
        comparator = SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False)
        shared = min(len(table), len(header))
        expected = [("column_added", name) for name in header[shared:]] + [
            ("column_missing", name) for name in table[shared:]
        ]

        diff = comparator.compare(string_columns(*table), string_columns(*header))

        assert kinds(diff.changes) == expected


class TestSchemaEvolverForCsvByPosition:
    def decide(
        self,
        policy: EvolutionPolicy,
        catalog: Schema,
        header: Schema,
        comparator: SchemaComparator = POSITIONAL,
    ) -> EvolutionDecision:
        return SchemaEvolver(policy, CSV).decide(catalog, header, comparator)

    def test_auto_applies_header_columns_appended_at_the_end(self) -> None:
        catalog = schema(("a", "string"), ("b", "int"))

        decision = self.decide(
            auto_policy(ReaderSet.unknown()),
            catalog,
            schema(("a", "string"), ("b", "int"), ("c", "double")),
        )

        added = schema_change(ChangeKind.COLUMN_ADDED, "c", None, "double")
        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("a", "string"), ("b", "int"), ("c", "double"))
        assert decision.applied == (added,)
        assert decision.resolved == (
            ResolvedChange(added, EvolutionAction.APPLY, EvolutionAction.APPLY),
        )

    @pytest.mark.parametrize(
        ("preset", "expected_outcome"),
        [
            (EvolutionPreset.MANUAL, EvolutionOutcome.UNCHANGED),
            (EvolutionPreset.STRICT, EvolutionOutcome.QUARANTINE),
        ],
    )
    def test_presets_that_do_not_apply_leave_the_catalog_alone(
        self, preset: EvolutionPreset, expected_outcome: EvolutionOutcome
    ) -> None:
        catalog = schema(("a", "string"))

        decision = self.decide(
            EvolutionPolicy.from_preset(preset),
            catalog,
            schema(("a", "string"), ("b", "int")),
        )

        assert decision.outcome is expected_outcome
        assert decision.target == catalog
        assert decision.applied == ()

    def test_ignores_columns_missing_from_the_end(self) -> None:
        catalog = schema(("a", "string"), ("b", "int"))

        decision = self.decide(
            auto_policy(ReaderSet.unknown()), catalog, schema(("a", "string"))
        )

        missing = schema_change(ChangeKind.COLUMN_MISSING, "b", "int", None)
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.registers_data
        assert decision.ignored == (missing,)
        assert decision.resolved == (
            ResolvedChange(missing, EvolutionAction.IGNORE, EvolutionAction.IGNORE),
        )

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_every_preset_quarantines_a_reordered_header(
        self, preset: EvolutionPreset
    ) -> None:
        catalog = schema(("a", "string"), ("b", "int"))

        decision = self.decide(
            EvolutionPolicy.from_preset(preset),
            catalog,
            schema(("b", "int"), ("a", "string")),
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert kinds(decision.blocking) == [
            ("position_mismatch", "a"),
            ("position_mismatch", "b"),
        ]

    def test_a_misaligned_header_hides_its_extra_columns(self) -> None:
        decision = self.decide(
            auto_policy(ReaderSet.unknown()),
            schema(("a", "string"), ("b", "string")),
            schema(("a", "string"), ("x", "string"), ("y", "string")),
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert kinds(tuple(item.change for item in decision.resolved)) == [
            ("position_mismatch", "b")
        ]

    def test_never_judges_types_so_no_reader_can_object_to_them(self) -> None:
        decision = self.decide(
            auto_policy(ReaderSet.unknown()),
            schema(("a", "int"), ("b", "float")),
            schema(("a", "bigint"), ("b", "double")),
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.resolved == ()

    def test_applies_extra_columns_of_a_headerless_file(self) -> None:
        decision = self.decide(
            auto_policy(ReaderSet.unknown()),
            schema(("a", "string")),
            schema(("_col0", "string"), ("_col1", "string")),
            SchemaComparator(ResolutionMode.BY_POSITION, compare_names=False),
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert kinds(decision.applied) == [("column_added", "_col1")]


class TestEvolutionPolicyResolve:
    @pytest.mark.parametrize("storage", STORAGES)
    @pytest.mark.parametrize("readers", READERS_OF_EVERY_KIND)
    @pytest.mark.parametrize(
        ("kind", "action", "change"), OVERRIDES_THAT_SKIP_READER_SAFETY
    )
    def test_passes_other_requested_actions_through_whatever_the_readers(
        self,
        storage: FileFormat,
        readers: ReaderSet,
        kind: ChangeKind,
        action: EvolutionAction,
        change: SchemaChange,
    ) -> None:
        policy = EvolutionPolicy({kind: action}, readers=readers)

        resolved = policy.resolve(change, storage)

        assert resolved == ResolvedChange(change, action, action)
        assert resolved.reason is None

    @pytest.mark.parametrize("kind", KINDS_WITHOUT_READER_SAFETY)
    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_resolves_every_other_kind_to_its_requested_action_without_types(
        self, preset: EvolutionPreset, kind: ChangeKind
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset)
        change = schema_change(kind, "x")

        resolved = policy.resolve(change, PARQUET)

        assert resolved == ResolvedChange(
            change, policy.action(kind), policy.action(kind)
        )

    @pytest.mark.parametrize(
        "preset",
        [EvolutionPreset.ADDITIVE, EvolutionPreset.MANUAL, EvolutionPreset.STRICT],
    )
    def test_widenings_that_are_not_applied_need_no_types(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset)
        change = schema_change(ChangeKind.TYPE_WIDENED, "n")

        resolved = policy.resolve(change, PARQUET)

        requested = policy.action(ChangeKind.TYPE_WIDENED)
        assert resolved == ResolvedChange(change, requested, requested)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type"),
        [
            pytest.param(None, "bigint", id="no-catalog-type"),
            pytest.param("int", None, id="no-observed-type"),
            pytest.param(None, None, id="no-type-at-all"),
        ],
    )
    @pytest.mark.parametrize(
        "kind", [ChangeKind.TYPE_WIDENED, ChangeKind.TYPE_NARROWER_IN_FILE]
    )
    @pytest.mark.parametrize("storage", STORAGES)
    def test_refuses_a_reader_safety_check_without_both_types(
        self,
        storage: FileFormat,
        kind: ChangeKind,
        catalog_type: str | None,
        observed_type: str | None,
    ) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
        change = schema_change(kind, "n", catalog_type, observed_type)

        with pytest.raises(PolicyError, match=kind.value):
            policy.resolve(change, storage)


class TestEvolutionPolicyFromPresetReaders:
    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_trusts_no_reader_when_none_are_given(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset)

        assert policy.readers == ReaderSet.unknown()
        assert policy.readers.is_unknown

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_equals_constructing_the_policy_directly(
        self, preset: EvolutionPreset
    ) -> None:
        overrides = {ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY}
        readers = ReaderSet((Reader.ATHENA_V3, Reader.SPARK_4))

        from_preset = EvolutionPolicy.from_preset(preset, overrides, True, readers)

        direct = EvolutionPolicy(overrides, True, preset, readers)
        assert from_preset == direct
        assert hash(from_preset) == hash(direct)

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_omitting_the_readers_equals_listing_the_unknown_reader(
        self, preset: EvolutionPreset
    ) -> None:
        omitted = EvolutionPolicy.from_preset(preset)

        assert omitted == EvolutionPolicy(preset=preset, readers=ReaderSet.unknown())
        assert omitted == EvolutionPolicy.from_preset(
            preset, readers=ReaderSet.unknown()
        )

    def test_applies_only_small_integer_widenings_when_no_readers_are_given(
        self,
    ) -> None:
        policy = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)

        small = decide_one_column(policy, PARQUET, "tinyint", "int")
        large = decide_one_column(policy, PARQUET, "int", "bigint")

        assert small.outcome is EvolutionOutcome.EVOLVE
        assert large.outcome is EvolutionOutcome.UNCHANGED
        assert large.proposed == (WIDENED_COLUMN,)


class TestSchemaEvolverReaderSafetyOverrides:
    @pytest.mark.parametrize("readers", [ReaderSet.unknown(), SPARK_3_5])
    def test_an_explicit_proposal_for_narrower_files_is_quarantined_when_unsafe(
        self, readers: ReaderSet
    ) -> None:
        policy = proposing_narrower_files(readers)

        decision = decide_one_column(policy, PARQUET, "bigint", "int")

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.blocking == (NARROWER_COLUMN,)
        assert decision.proposed == ()
        assert decision.resolved == (
            ResolvedChange(
                NARROWER_COLUMN,
                EvolutionAction.PROPOSE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    @pytest.mark.parametrize("readers", [ATHENA_V3, SPARK_4])
    def test_an_explicit_proposal_for_narrower_files_stays_a_proposal_when_safe(
        self, readers: ReaderSet
    ) -> None:
        policy = proposing_narrower_files(readers)

        decision = decide_one_column(policy, PARQUET, "bigint", "int")

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.proposed == (NARROWER_COLUMN,)
        assert decision.blocking == ()
        assert decision.resolved == (
            ResolvedChange(
                NARROWER_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
            ),
        )

    def test_an_unsafe_proposal_quarantines_the_additions_beside_it(self) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("n", "bigint")),
            schema(("n", "int"), ("extra", "string")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.applied == ()
        assert decision.target == schema(("n", "bigint"))
        assert decision.blocking == (NARROWER_COLUMN,)
        assert decision.proposed == (column_added("extra", STRING_TYPE),)

    def test_an_unsafe_proposal_quarantines_a_safe_widening_beside_it(self) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("a", "tinyint"), ("b", "bigint")),
            schema(("a", "int"), ("b", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.applied == ()
        assert decision.target == schema(("a", "tinyint"), ("b", "bigint"))
        assert decision.blocking == (narrower_in_file("b", "bigint", "int"),)
        assert decision.proposed == (widening("a", "tinyint", "int"),)

    def test_an_unsafe_proposal_blocks_while_a_safe_one_stays_proposed(self) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("a", "int"), ("b", "bigint")),
            schema(("a", "tinyint"), ("b", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (narrower_in_file("b", "bigint", "int"),)
        assert decision.proposed == (narrower_in_file("a", "int", "tinyint"),)
        assert decision.resolved == (
            ResolvedChange(
                narrower_in_file("a", "int", "tinyint"),
                EvolutionAction.PROPOSE,
                EvolutionAction.PROPOSE,
            ),
            ResolvedChange(
                narrower_in_file("b", "bigint", "int"),
                EvolutionAction.PROPOSE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    def test_a_safe_proposal_stays_proposed_while_a_widening_is_applied(self) -> None:
        policy = proposing_narrower_files(SPARK_4)

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("a", "int"), ("b", "bigint")),
            schema(("a", "bigint"), ("b", "int")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (widening("a", "int", "bigint"),)
        assert decision.proposed == (narrower_in_file("b", "bigint", "int"),)
        assert decision.target == schema(("a", "bigint"), ("b", "bigint"))

    def test_a_proposal_for_a_small_integer_stays_proposed_under_unknown_readers(
        self,
    ) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        decision = decide_one_column(policy, PARQUET, "int", "tinyint")

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.proposed == (narrower_in_file("n", "int", "tinyint"),)
        assert decision.blocking == ()

    @pytest.mark.parametrize("readers", [SPARK_3_5, SPARK_4])
    def test_an_explicit_quarantine_of_narrower_files_is_a_plain_quarantine(
        self, readers: ReaderSet
    ) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.QUARANTINE},
            readers=readers,
        )

        decision = decide_one_column(policy, PARQUET, "bigint", "int")

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (NARROWER_COLUMN,)
        assert decision.resolved == (
            ResolvedChange(
                NARROWER_COLUMN, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
            ),
        )

    @pytest.mark.parametrize("readers", [SPARK_3_5, SPARK_4])
    def test_an_explicit_ignore_of_widenings_stays_ignored(
        self, readers: ReaderSet
    ) -> None:
        policy = EvolutionPolicy(
            {ChangeKind.TYPE_WIDENED: EvolutionAction.IGNORE}, readers=readers
        )

        decision = decide_one_column(policy, PARQUET, "int", "bigint")

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.ignored == (WIDENED_COLUMN,)
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN, EvolutionAction.IGNORE, EvolutionAction.IGNORE
            ),
        )


class TestSchemaEvolverReaderSafetyThroughContainers:
    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"), NESTED_WIDENINGS
    )
    def test_applies_nested_widenings_every_reader_can_read(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_4), PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("c", observed_type))
        assert decision.applied == (widening(path, "int", "bigint"),)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "file_type", "table_type"),
        NESTED_LEAF_WIDENINGS,
    )
    def test_downgrades_nested_widenings_of_other_matrix_rows(
        self,
        catalog_type: str,
        observed_type: str,
        path: str,
        file_type: str,
        table_type: str,
    ) -> None:
        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        change = widening(path, file_type, table_type)
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.proposed == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                f"readerUnsafe:parquet:{file_type}->{table_type}",
            ),
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "file_type", "table_type"),
        NESTED_VARCHAR_WIDENINGS,
    )
    def test_applies_nested_varchar_widenings_for_every_named_reader(
        self,
        catalog_type: str,
        observed_type: str,
        path: str,
        file_type: str,
        table_type: str,
    ) -> None:
        decision = SchemaEvolver(auto_policy(ALL_NAMED_READERS), PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.target == schema(("c", observed_type))
        assert decision.applied == (widening(path, file_type, table_type),)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"), NESTED_NARROWER_FILES
    )
    def test_quarantines_nested_narrower_files_some_reader_cannot_read(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        decision = SchemaEvolver(EvolutionPolicy(readers=SPARK_3_5), PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        change = narrower_in_file(path, "bigint", "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.IGNORE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"), NESTED_NARROWER_FILES
    )
    def test_ignores_nested_narrower_files_every_reader_can_read(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        catalog = schema(("c", catalog_type))

        decision = SchemaEvolver(EvolutionPolicy(readers=SPARK_4), PARQUET).decide(
            catalog, schema(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == catalog
        assert decision.ignored == (narrower_in_file(path, "bigint", "int"),)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"), NESTED_NARROWER_FILES
    )
    def test_quarantines_nested_proposed_narrower_files_some_reader_cannot_read(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        policy = proposing_narrower_files(SPARK_3_5)

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", catalog_type)), schema(("c", observed_type)), BY_NAME
        )

        change = narrower_in_file(path, "bigint", "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (change,)
        assert decision.proposed == ()
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.PROPOSE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path"), NESTED_NARROWER_FILES
    )
    def test_keeps_nested_proposed_narrower_files_every_reader_can_read(
        self, catalog_type: str, observed_type: str, path: str
    ) -> None:
        catalog = schema(("c", catalog_type))

        decision = SchemaEvolver(proposing_narrower_files(SPARK_4), PARQUET).decide(
            catalog, schema(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == catalog
        assert decision.proposed == (narrower_in_file(path, "bigint", "int"),)
        assert decision.blocking == ()


class TestSchemaEvolverReaderSafetyForTextFormats:
    @pytest.mark.parametrize(("storage", "_name"), TEXT_STORAGES)
    @pytest.mark.parametrize("readers", [SPARK_3_5, ALL_NAMED_READERS])
    def test_applies_widenings_that_parquet_would_distrust(
        self, storage: FileFormat, _name: str, readers: ReaderSet
    ) -> None:
        decision = decide_one_column(
            auto_policy(readers), storage, "decimal(10,2)", "decimal(12,2)"
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE

    @pytest.mark.parametrize(("storage", "format_name"), TEXT_STORAGES)
    def test_still_distrusts_char_widenings_for_every_named_reader(
        self, storage: FileFormat, format_name: str
    ) -> None:
        decision = decide_one_column(
            auto_policy(ALL_NAMED_READERS), storage, "char(5)", "string"
        )

        change = widening("n", "char(5)", "string")
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                f"readerUnsafe:{format_name}:char(5)->string",
            ),
        )

    @pytest.mark.parametrize(("storage", "format_name"), TEXT_STORAGES)
    def test_quarantines_narrower_files_for_unknown_readers(
        self, storage: FileFormat, format_name: str
    ) -> None:
        decision = decide_one_column(
            EvolutionPolicy(readers=ReaderSet.unknown()), storage, "bigint", "int"
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.resolved == (
            ResolvedChange(
                NARROWER_COLUMN,
                EvolutionAction.IGNORE,
                EvolutionAction.QUARANTINE,
                f"readerUnsafe:{format_name}:int->bigint",
            ),
        )

    @pytest.mark.parametrize(("storage", "_name"), TEXT_STORAGES)
    def test_ignores_narrower_files_every_named_reader_can_read(
        self, storage: FileFormat, _name: str
    ) -> None:
        decision = decide_one_column(
            EvolutionPolicy(readers=ALL_NAMED_READERS), storage, "bigint", "int"
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.ignored == (NARROWER_COLUMN,)


class TestSchemaEvolverReaderSafetyBetweenCharAndVarchar:
    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "reason"), CHAR_AND_VARCHAR_NARROWER_FILES
    )
    def test_quarantines_a_narrower_file_for_every_named_reader(
        self, catalog_type: str, observed_type: str, reason: str
    ) -> None:
        decision = decide_one_column(
            EvolutionPolicy(readers=ALL_NAMED_READERS),
            PARQUET,
            catalog_type,
            observed_type,
        )

        change = narrower_in_file("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.resolved == (
            ResolvedChange(
                change, EvolutionAction.IGNORE, EvolutionAction.QUARANTINE, reason
            ),
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "reason"), CHAR_AND_VARCHAR_WIDENINGS
    )
    def test_proposes_instead_of_applying_a_widening_for_every_named_reader(
        self, catalog_type: str, observed_type: str, reason: str
    ) -> None:
        decision = decide_one_column(
            auto_policy(ALL_NAMED_READERS), PARQUET, catalog_type, observed_type
        )

        change = widening("n", catalog_type, observed_type)
        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.resolved == (
            ResolvedChange(
                change, EvolutionAction.APPLY, EvolutionAction.PROPOSE, reason
            ),
        )


class TestSchemaEvolverMixedReaderSafetyDecisions:
    def test_a_downgraded_widening_and_a_conflict_quarantine_together(self) -> None:
        catalog = schema(("n", "int"), ("m", "string"))
        observed = schema(("n", "bigint"), ("m", "bigint"), ("extra", "int"))

        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            catalog, observed, BY_NAME
        )

        conflict = schema_change(ChangeKind.TYPE_CONFLICT, "m", "string", "bigint")
        extra = schema_change(ChangeKind.COLUMN_ADDED, "extra", None, "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target == catalog
        assert decision.blocking == (conflict,)
        assert decision.applied == ()
        assert decision.proposed == (WIDENED_COLUMN, extra)
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                UNSAFE_PARQUET_WIDENING,
            ),
            ResolvedChange(
                conflict, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
            ),
            ResolvedChange(extra, EvolutionAction.APPLY, EvolutionAction.APPLY),
        )

    def test_a_downgraded_widening_and_an_unsafe_narrower_file_in_one_decision(
        self,
    ) -> None:
        catalog = schema(("n", "int"), ("k", "bigint"))
        observed = schema(("n", "bigint"), ("k", "int"))

        decision = SchemaEvolver(auto_policy(SPARK_3_5), PARQUET).decide(
            catalog, observed, BY_NAME
        )

        narrower = narrower_in_file("k", "bigint", "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.proposed == (WIDENED_COLUMN,)
        assert decision.blocking == (narrower,)
        assert decision.ignored == ()
        assert decision.resolved == (
            ResolvedChange(
                WIDENED_COLUMN,
                EvolutionAction.APPLY,
                EvolutionAction.PROPOSE,
                UNSAFE_PARQUET_WIDENING,
            ),
            ResolvedChange(
                narrower,
                EvolutionAction.IGNORE,
                EvolutionAction.QUARANTINE,
                UNSAFE_PARQUET_WIDENING,
            ),
        )

    def test_safe_and_unsafe_widenings_split_between_applied_and_proposed(
        self,
    ) -> None:
        decision = SchemaEvolver(auto_policy(ReaderSet.unknown()), PARQUET).decide(
            schema(("x", "int"), ("y", "tinyint")),
            schema(("x", "bigint"), ("y", "smallint")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (widening("y", "tinyint", "smallint"),)
        assert decision.proposed == (widening("x", "int", "bigint"),)
        assert decision.target == schema(("x", "int"), ("y", "smallint"))

    def test_safe_and_unsafe_widenings_inside_one_struct_merge_only_the_safe_one(
        self,
    ) -> None:
        decision = SchemaEvolver(auto_policy(ReaderSet.unknown()), PARQUET).decide(
            schema(("c", "struct<a:int,b:tinyint>")),
            schema(("c", "struct<a:bigint,b:int>")),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (widening("c.b", "tinyint", "int"),)
        assert decision.proposed == (widening("c.a", "int", "bigint"),)
        assert decision.target == schema(("c", "struct<a:int,b:int>"))


INT_TYPE = PrimitiveType("int")
STRING_TYPE = PrimitiveType("string")
HIVE_3 = ReaderSet((Reader.HIVE_3,))
ADDITION_COMPARATORS = [
    pytest.param(BY_NAME, id="by-name"),
    pytest.param(POSITIONAL, id="by-position"),
]
KNOWN_READER_SETS = [
    pytest.param(ATHENA_V3, id="athena-v3"),
    pytest.param(SPARK_3_5, id="spark-3-5"),
    pytest.param(SPARK_4, id="spark-4"),
    pytest.param(HIVE_3, id="hive-3"),
    pytest.param(ALL_NAMED_READERS, id="every-named-reader"),
]


def parsed(text: str) -> HiveType:
    return PARSER.parse(text)


def struct_of(*members: tuple[str, HiveType]) -> StructType:
    return StructType(tuple(StructField(name, member) for name, member in members))


def schema_of(*columns: tuple[str, HiveType]) -> Schema:
    return Schema(tuple(Column(name, column_type) for name, column_type in columns))


def column_added(path: str, observed_type: HiveType) -> SchemaChange:
    return SchemaChange(ChangeKind.COLUMN_ADDED, path, None, observed_type)


def field_added(path: str, observed_type: HiveType) -> SchemaChange:
    return SchemaChange(ChangeKind.FIELD_ADDED, path, None, observed_type)


def null_in_file(path: str, catalog_type: str) -> SchemaChange:
    return SchemaChange(
        ChangeKind.TYPE_NARROWER_IN_FILE, path, parsed(catalog_type), NULL_TYPE
    )


def null_file_reason(format_name: str, catalog_type: str) -> str:
    return f"readerUnsafe:{format_name}:void->{catalog_type}"


def proposing_narrower_files(readers: ReaderSet) -> EvolutionPolicy:
    return EvolutionPolicy(
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.PROPOSE}, readers=readers
    )


def quarantining_narrower_files(readers: ReaderSet) -> EvolutionPolicy:
    return EvolutionPolicy(
        {ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.QUARANTINE}, readers=readers
    )


BOTTOM_ONLY_TYPES = [
    pytest.param(NULL_TYPE, id="null"),
    pytest.param(struct_of(("a", NULL_TYPE)), id="struct-of-null"),
    pytest.param(
        struct_of(("a", NULL_TYPE), ("b", struct_of(("c", NULL_TYPE)))),
        id="nested-struct-of-null",
    ),
    pytest.param(ArrayType(NULL_TYPE), id="array-of-null"),
    pytest.param(ArrayType(struct_of(("a", NULL_TYPE))), id="array-of-struct-of-null"),
    pytest.param(MapType(STRING_TYPE, NULL_TYPE), id="map-of-null-values"),
]
PARTLY_BOTTOM_COLUMN_TYPES = [
    pytest.param(
        struct_of(("id", INT_TYPE), ("gone", NULL_TYPE)),
        "struct<id:int>",
        id="struct-with-a-null-field",
    ),
    pytest.param(
        struct_of(("id", INT_TYPE), ("gone", struct_of(("a", NULL_TYPE)))),
        "struct<id:int>",
        id="struct-with-an-all-null-struct-field",
    ),
    pytest.param(
        struct_of(("items", ArrayType(NULL_TYPE)), ("id", INT_TYPE)),
        "struct<id:int>",
        id="struct-with-an-array-of-null-field",
    ),
    pytest.param(
        struct_of(
            ("outer", struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
            ("tail", STRING_TYPE),
        ),
        "struct<outer:struct<id:int>,tail:string>",
        id="nested-struct-with-a-null-field",
    ),
    pytest.param(
        struct_of(("outer", struct_of(("gone", NULL_TYPE))), ("tail", STRING_TYPE)),
        "struct<tail:string>",
        id="nested-struct-emptied",
    ),
    pytest.param(
        ArrayType(struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
        "array<struct<id:int>>",
        id="array-of-struct-with-a-null-field",
    ),
    pytest.param(
        MapType(STRING_TYPE, struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
        "map<string,struct<id:int>>",
        id="map-of-struct-with-a-null-field",
    ),
]
NEW_BOTTOM_ONLY_FIELDS = [
    pytest.param(
        "struct<id:int>",
        struct_of(("id", INT_TYPE), ("gone", NULL_TYPE)),
        id="struct-null-field",
    ),
    pytest.param(
        "struct<id:int>",
        struct_of(("id", INT_TYPE), ("gone", struct_of(("a", NULL_TYPE)))),
        id="struct-all-null-struct-field",
    ),
    pytest.param(
        "struct<id:int>",
        struct_of(("id", INT_TYPE), ("gone", ArrayType(NULL_TYPE))),
        id="struct-array-of-null-field",
    ),
    pytest.param(
        "struct<inner:struct<id:int>>",
        struct_of(("inner", struct_of(("id", INT_TYPE), ("gone", NULL_TYPE)))),
        id="nested-struct-null-field",
    ),
    pytest.param(
        "array<struct<id:int>>",
        ArrayType(struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
        id="array-element-null-field",
    ),
    pytest.param(
        "map<string,struct<id:int>>",
        MapType(STRING_TYPE, struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
        id="map-value-null-field",
    ),
    pytest.param(
        "struct<items:array<struct<id:int>>>",
        struct_of(
            (
                "items",
                ArrayType(struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
            )
        ),
        id="deeply-nested-null-field",
    ),
]
PARTLY_BOTTOM_NEW_FIELD = struct_of(("a", INT_TYPE), ("b", NULL_TYPE))
NEW_PARTLY_BOTTOM_FIELDS = [
    pytest.param(
        "struct<id:int>",
        struct_of(("id", INT_TYPE), ("extra", PARTLY_BOTTOM_NEW_FIELD)),
        "c.extra",
        "struct<a:int>",
        "struct<id:int,extra:struct<a:int>>",
        id="struct-field",
    ),
    pytest.param(
        "struct<inner:struct<id:int>>",
        struct_of(
            (
                "inner",
                struct_of(("id", INT_TYPE), ("extra", PARTLY_BOTTOM_NEW_FIELD)),
            )
        ),
        "c.inner.extra",
        "struct<a:int>",
        "struct<inner:struct<id:int,extra:struct<a:int>>>",
        id="nested-struct-field",
    ),
    pytest.param(
        "array<struct<id:int>>",
        ArrayType(
            struct_of(("id", INT_TYPE), ("extra", ArrayType(PARTLY_BOTTOM_NEW_FIELD)))
        ),
        "c.element.extra",
        "array<struct<a:int>>",
        "array<struct<id:int,extra:array<struct<a:int>>>>",
        id="array-element-field",
    ),
    pytest.param(
        "map<string,struct<id:int>>",
        MapType(
            STRING_TYPE,
            struct_of(("id", INT_TYPE), ("extra", PARTLY_BOTTOM_NEW_FIELD)),
        ),
        "c.value.extra",
        "struct<a:int>",
        "map<string,struct<id:int,extra:struct<a:int>>>",
        id="map-value-field",
    ),
]
NULL_IN_FILE_CASES = [
    pytest.param("int", NULL_TYPE, "c", "int", id="int-column"),
    pytest.param("string", NULL_TYPE, "c", "string", id="string-column"),
    pytest.param("decimal(10,2)", NULL_TYPE, "c", "decimal(10,2)", id="decimal-column"),
    pytest.param("varchar(5)", NULL_TYPE, "c", "varchar(5)", id="varchar-column"),
    pytest.param("struct<a:int>", NULL_TYPE, "c", "struct<a:int>", id="struct-column"),
    pytest.param("array<int>", NULL_TYPE, "c", "array<int>", id="array-column"),
    pytest.param("map<string,int>", NULL_TYPE, "c", "map<string,int>", id="map-column"),
    pytest.param(
        "struct<n:int>",
        struct_of(("n", NULL_TYPE)),
        "c.n",
        "int",
        id="struct-field",
    ),
    pytest.param(
        "struct<n:struct<a:int>>",
        struct_of(("n", NULL_TYPE)),
        "c.n",
        "struct<a:int>",
        id="struct-field-of-struct",
    ),
    pytest.param(
        "array<int>", ArrayType(NULL_TYPE), "c.element", "int", id="array-element"
    ),
    pytest.param(
        "array<struct<a:int>>",
        ArrayType(NULL_TYPE),
        "c.element",
        "struct<a:int>",
        id="array-element-of-struct",
    ),
    pytest.param(
        "map<string,int>",
        MapType(STRING_TYPE, NULL_TYPE),
        "c.value",
        "int",
        id="map-value",
    ),
    pytest.param(
        "map<string,array<int>>",
        MapType(STRING_TYPE, ArrayType(NULL_TYPE)),
        "c.value.element",
        "int",
        id="map-value-array-element",
    ),
    pytest.param(
        "struct<items:array<struct<n:int>>>",
        struct_of(("items", ArrayType(struct_of(("n", NULL_TYPE))))),
        "c.items.element.n",
        "int",
        id="deeply-nested-field",
    ),
]
NULL_FILE_CATALOG_TYPES = [
    "int",
    "string",
    "decimal(10,2)",
    "varchar(5)",
    "struct<a:int>",
    "array<int>",
    "map<string,int>",
]
NULL_ADDITIONS_TO_BOOTSTRAP = [
    pytest.param(
        schema_of(
            ("id", STRING_TYPE),
            ("extra", struct_of(("a", INT_TYPE), ("b", NULL_TYPE))),
        ),
        schema(("id", "string"), ("extra", "struct<a:int>")),
        id="partly-bottom-column",
    ),
    pytest.param(
        schema_of(("id", STRING_TYPE), ("gone", NULL_TYPE)),
        schema(("id", "string")),
        id="bottom-only-column",
    ),
]
NESTED_BOTTOM_BOOTSTRAPS = [
    pytest.param(
        struct_of(
            ("a", struct_of(("x", INT_TYPE), ("y", NULL_TYPE))), ("b", NULL_TYPE)
        ),
        "struct<a:struct<x:int>>",
        id="struct-in-struct",
    ),
    pytest.param(
        ArrayType(struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))),
        "array<struct<id:int>>",
        id="array-of-struct",
    ),
    pytest.param(
        MapType(
            STRING_TYPE,
            struct_of(("id", INT_TYPE), ("gone", ArrayType(NULL_TYPE))),
        ),
        "map<string,struct<id:int>>",
        id="map-of-struct",
    ),
    pytest.param(
        struct_of(
            ("items", ArrayType(struct_of(("id", INT_TYPE), ("gone", NULL_TYPE))))
        ),
        "struct<items:array<struct<id:int>>>",
        id="array-of-struct-in-struct",
    ),
]
UNRELATED_TYPE_PAIRS = [
    pytest.param("int", "string", id="primitive-to-text"),
    pytest.param("struct<a:int>", "int", id="struct-to-primitive"),
    pytest.param("int", "struct<a:int>", id="primitive-to-struct"),
    pytest.param("array<int>", "map<string,int>", id="array-to-map"),
]


class TestSchemaComparatorBottomOnlyColumns:
    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    @pytest.mark.parametrize("bottom_type", BOTTOM_ONLY_TYPES)
    def test_does_not_add_a_column_without_a_typed_part(
        self, comparator: SchemaComparator, bottom_type: HiveType
    ) -> None:
        catalog = schema(("id", "string"))
        observed = schema_of(("id", STRING_TYPE), ("extra", bottom_type))

        diff = comparator.compare(catalog, observed)

        assert diff.changes == ()

    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    def test_adds_the_typed_columns_beside_a_bottom_only_one(
        self, comparator: SchemaComparator
    ) -> None:
        catalog = schema(("id", "string"))
        observed = schema_of(
            ("id", STRING_TYPE), ("gone", NULL_TYPE), ("kept", INT_TYPE)
        )

        diff = comparator.compare(catalog, observed)

        assert diff.changes == (column_added("kept", INT_TYPE),)

    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    @pytest.mark.parametrize(
        ("observed_type", "typed_text"), PARTLY_BOTTOM_COLUMN_TYPES
    )
    def test_adds_a_partly_bottom_column_as_its_typed_form(
        self, comparator: SchemaComparator, observed_type: HiveType, typed_text: str
    ) -> None:
        catalog = schema(("id", "string"))
        observed = schema_of(("id", STRING_TYPE), ("extra", observed_type))

        diff = comparator.compare(catalog, observed)

        assert diff.changes == (column_added("extra", parsed(typed_text)),)

    def test_a_bottom_only_column_does_not_stand_in_for_a_missing_one(self) -> None:
        catalog = schema(("id", "string"), ("old", "int"))
        observed = schema_of(("id", STRING_TYPE), ("gone", NULL_TYPE))

        diff = BY_NAME.compare(catalog, observed)

        assert kinds(diff.changes) == [("column_missing", "old")]

    @pytest.mark.parametrize("comparator", POSITIONAL_COMPARATORS)
    def test_positional_comparison_ignores_a_bottom_type_inside_the_common_prefix(
        self, comparator: SchemaComparator
    ) -> None:
        catalog = schema(("a", "string"), ("b", "int"))
        observed = schema_of(("a", STRING_TYPE), ("b", NULL_TYPE))

        diff = comparator.compare(catalog, observed)

        assert diff.changes == ()


class TestSchemaComparatorBottomOnlyFields:
    @pytest.mark.parametrize(("catalog_type", "observed_type"), NEW_BOTTOM_ONLY_FIELDS)
    def test_does_not_add_a_field_without_a_typed_part(
        self, catalog_type: str, observed_type: HiveType
    ) -> None:
        diff = BY_NAME.compare(
            schema(("c", catalog_type)), schema_of(("c", observed_type))
        )

        assert diff.changes == ()

    def test_adds_the_typed_fields_beside_a_bottom_only_one(self) -> None:
        observed = struct_of(
            ("id", INT_TYPE), ("gone", NULL_TYPE), ("kept", STRING_TYPE)
        )

        diff = BY_NAME.compare(
            schema(("c", "struct<id:int>")), schema_of(("c", observed))
        )

        assert diff.changes == (field_added("c.kept", STRING_TYPE),)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "typed_text", "target_text"),
        NEW_PARTLY_BOTTOM_FIELDS,
    )
    def test_adds_a_partly_bottom_field_as_its_typed_form(
        self,
        catalog_type: str,
        observed_type: HiveType,
        path: str,
        typed_text: str,
        target_text: str,
    ) -> None:
        diff = BY_NAME.compare(
            schema(("c", catalog_type)), schema_of(("c", observed_type))
        )

        assert diff.changes == (field_added(path, parsed(typed_text)),)


class TestSchemaComparatorNullFileTypes:
    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "leaf_type"), NULL_IN_FILE_CASES
    )
    def test_a_null_file_type_is_narrower_in_file_at_its_path(
        self, catalog_type: str, observed_type: HiveType, path: str, leaf_type: str
    ) -> None:
        diff = BY_NAME.compare(
            schema(("c", catalog_type)), schema_of(("c", observed_type))
        )

        assert diff.changes == (null_in_file(path, leaf_type),)

    def test_a_null_file_type_beside_other_changes_stays_narrower_in_file(
        self,
    ) -> None:
        catalog = schema(("n", "int"), ("c", "struct<a:int,b:int>"))
        observed = schema_of(
            ("n", NULL_TYPE),
            ("c", struct_of(("a", NULL_TYPE), ("b", INT_TYPE), ("extra", STRING_TYPE))),
        )

        diff = BY_NAME.compare(catalog, observed)

        assert diff.changes == (
            null_in_file("n", "int"),
            null_in_file("c.a", "int"),
            field_added("c.extra", STRING_TYPE),
        )


class TestEvolutionPolicyResolvesNullFileTypes:
    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_quarantines_a_null_file_type_when_readers_are_unknown(
        self, storage: FileFormat, format_name: str
    ) -> None:
        change = null_in_file("n", "int")

        resolved = EvolutionPolicy(readers=ReaderSet.unknown()).resolve(change, storage)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.IGNORE,
            EvolutionAction.QUARANTINE,
            null_file_reason(format_name, "int"),
        )

    @pytest.mark.parametrize("catalog_type", NULL_FILE_CATALOG_TYPES)
    def test_quarantines_a_null_file_type_against_any_catalog_type(
        self, catalog_type: str
    ) -> None:
        change = null_in_file("n", catalog_type)

        resolved = EvolutionPolicy().resolve(change, PARQUET)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.IGNORE,
            EvolutionAction.QUARANTINE,
            null_file_reason("parquet", catalog_type),
        )

    @pytest.mark.parametrize("readers", KNOWN_READER_SETS)
    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_quarantines_a_null_file_type_even_for_known_readers(
        self, storage: FileFormat, format_name: str, readers: ReaderSet
    ) -> None:
        change = null_in_file("n", "int")

        resolved = EvolutionPolicy(readers=readers).resolve(change, storage)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.IGNORE,
            EvolutionAction.QUARANTINE,
            null_file_reason(format_name, "int"),
        )

    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_quarantines_a_requested_proposal_for_a_null_file_type(
        self, storage: FileFormat, format_name: str
    ) -> None:
        change = null_in_file("n", "int")
        policy = proposing_narrower_files(ReaderSet.unknown())

        resolved = policy.resolve(change, storage)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            null_file_reason(format_name, "int"),
        )

    @pytest.mark.parametrize("readers", KNOWN_READER_SETS)
    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_quarantines_a_requested_proposal_for_a_null_file_type_for_known_readers(
        self, storage: FileFormat, format_name: str, readers: ReaderSet
    ) -> None:
        change = null_in_file("n", "int")

        resolved = proposing_narrower_files(readers).resolve(change, storage)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            null_file_reason(format_name, "int"),
        )

    @pytest.mark.parametrize("catalog_type", NULL_FILE_CATALOG_TYPES)
    def test_quarantines_a_requested_proposal_against_any_catalog_type(
        self, catalog_type: str
    ) -> None:
        change = null_in_file("n", catalog_type)
        policy = proposing_narrower_files(ReaderSet.unknown())

        resolved = policy.resolve(change, PARQUET)

        assert resolved == ResolvedChange(
            change,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            null_file_reason("parquet", catalog_type),
        )

    @pytest.mark.parametrize("readers", KNOWN_READER_SETS)
    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_keeps_a_requested_quarantine_of_a_null_file_type_plain(
        self, storage: FileFormat, format_name: str, readers: ReaderSet
    ) -> None:
        change = null_in_file("n", "int")

        resolved = quarantining_narrower_files(readers).resolve(change, storage)

        assert resolved == ResolvedChange(
            change, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
        )
        assert resolved.reason is None


class TestEvolutionPolicyResolvesProposedNarrowerFiles:
    @pytest.mark.parametrize(("storage", "format_name"), STORAGES_BY_NAME)
    def test_quarantines_a_proposal_the_conservative_rule_cannot_read(
        self, storage: FileFormat, format_name: str
    ) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        resolved = policy.resolve(NARROWER_COLUMN, storage)

        assert resolved == ResolvedChange(
            NARROWER_COLUMN,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            f"readerUnsafe:{format_name}:int->bigint",
        )

    def test_quarantines_a_proposal_a_named_reader_cannot_read(self) -> None:
        resolved = proposing_narrower_files(SPARK_3_5).resolve(NARROWER_COLUMN, PARQUET)

        assert resolved == ResolvedChange(
            NARROWER_COLUMN,
            EvolutionAction.PROPOSE,
            EvolutionAction.QUARANTINE,
            UNSAFE_PARQUET_WIDENING,
        )

    def test_keeps_a_proposal_when_every_reader_can_read_the_file(self) -> None:
        resolved = proposing_narrower_files(SPARK_4).resolve(NARROWER_COLUMN, PARQUET)

        assert resolved == ResolvedChange(
            NARROWER_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
        )
        assert resolved.reason is None

    def test_keeps_a_proposal_for_a_small_integer_under_unknown_readers(self) -> None:
        change = narrower_in_file("n", "int", "tinyint")

        resolved = proposing_narrower_files(ReaderSet.unknown()).resolve(
            change, PARQUET
        )

        assert resolved == ResolvedChange(
            change, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
        )

    def test_keeps_a_proposal_for_text_files_read_by_a_named_reader(self) -> None:
        resolved = proposing_narrower_files(SPARK_3_5).resolve(NARROWER_COLUMN, CSV)

        assert resolved == ResolvedChange(
            NARROWER_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
        )

    @pytest.mark.parametrize("readers", [ReaderSet.unknown(), SPARK_3_5, SPARK_4])
    def test_keeps_a_requested_quarantine_plain(self, readers: ReaderSet) -> None:
        resolved = quarantining_narrower_files(readers).resolve(
            NARROWER_COLUMN, PARQUET
        )

        assert resolved == ResolvedChange(
            NARROWER_COLUMN, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
        )
        assert resolved.reason is None


class TestSchemaEvolverNullFileTypes:
    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "leaf_type"), NULL_IN_FILE_CASES
    )
    def test_quarantines_a_null_file_type_under_unknown_readers(
        self, catalog_type: str, observed_type: HiveType, path: str, leaf_type: str
    ) -> None:
        policy = EvolutionPolicy(readers=ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", catalog_type)), schema_of(("c", observed_type)), BY_NAME
        )

        change = null_in_file(path, leaf_type)
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.target == schema(("c", catalog_type))
        assert decision.blocking == (change,)
        assert decision.ignored == ()
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.IGNORE,
                EvolutionAction.QUARANTINE,
                null_file_reason("parquet", leaf_type),
            ),
        )

    @pytest.mark.parametrize("readers", KNOWN_READER_SETS)
    def test_quarantines_a_null_file_type_even_for_known_readers(
        self, readers: ReaderSet
    ) -> None:
        decision = SchemaEvolver(EvolutionPolicy(readers=readers), PARQUET).decide(
            schema(("n", "int")), schema_of(("n", NULL_TYPE)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (null_in_file("n", "int"),)

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "leaf_type"), NULL_IN_FILE_CASES
    )
    def test_quarantines_a_requested_proposal_for_a_null_file_type(
        self, catalog_type: str, observed_type: HiveType, path: str, leaf_type: str
    ) -> None:
        policy = proposing_narrower_files(ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("c", catalog_type)), schema_of(("c", observed_type)), BY_NAME
        )

        change = null_in_file(path, leaf_type)
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert not decision.registers_data
        assert decision.target == schema(("c", catalog_type))
        assert decision.blocking == (change,)
        assert decision.proposed == ()
        assert decision.resolved == (
            ResolvedChange(
                change,
                EvolutionAction.PROPOSE,
                EvolutionAction.QUARANTINE,
                null_file_reason("parquet", leaf_type),
            ),
        )

    @pytest.mark.parametrize("readers", KNOWN_READER_SETS)
    def test_quarantines_a_requested_proposal_for_a_null_file_type_for_known_readers(
        self, readers: ReaderSet
    ) -> None:
        decision = SchemaEvolver(proposing_narrower_files(readers), PARQUET).decide(
            schema(("n", "int")), schema_of(("n", NULL_TYPE)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (null_in_file("n", "int"),)
        assert decision.proposed == ()

    def test_keeps_a_requested_quarantine_of_a_null_file_type_plain(self) -> None:
        policy = quarantining_narrower_files(ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("n", "int")), schema_of(("n", NULL_TYPE)), BY_NAME
        )

        change = null_in_file("n", "int")
        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (change,)
        assert decision.resolved == (
            ResolvedChange(
                change, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
            ),
        )

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_every_preset_quarantines_a_null_file_type(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, readers=ReaderSet.unknown())

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("n", "int")), schema_of(("n", NULL_TYPE)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.blocking == (null_in_file("n", "int"),)

    def test_a_null_file_type_blocks_the_additions_beside_it(self) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("n", "int")),
            schema_of(("n", NULL_TYPE), ("extra", INT_TYPE)),
            BY_NAME,
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.applied == ()
        assert decision.blocking == (null_in_file("n", "int"),)
        assert decision.proposed == (column_added("extra", INT_TYPE),)

    def test_a_null_file_field_blocks_a_widening_in_the_same_struct(self) -> None:
        observed = struct_of(("a", parsed("bigint")), ("b", NULL_TYPE))

        decision = SchemaEvolver(EvolutionPolicy(readers=SPARK_4), PARQUET).decide(
            schema(("c", "struct<a:int,b:int>")), schema_of(("c", observed)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.applied == ()
        assert decision.blocking == (null_in_file("c.b", "int"),)
        assert decision.proposed == (widening("c.a", "int", "bigint"),)

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_bottom_only_additions_leave_the_decision_unchanged(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset)
        observed = schema_of(("id", STRING_TYPE), ("gone", struct_of(("a", NULL_TYPE))))

        decision = SchemaEvolver(policy, PARQUET).decide(
            schema(("id", "string")), observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.UNCHANGED
        assert decision.target == schema(("id", "string"))
        assert decision.resolved == ()


class TestSchemaEvolverTargetsWithoutBottomTypes:
    def test_merges_a_partly_bottom_new_column_as_its_typed_form(self) -> None:
        observed = schema_of(
            ("id", STRING_TYPE), ("extra", struct_of(("a", INT_TYPE), ("b", NULL_TYPE)))
        )

        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("id", "string")), observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (column_added("extra", parsed("struct<a:int>")),)
        assert decision.target == schema(("id", "string"), ("extra", "struct<a:int>"))

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "path", "typed_text", "target_text"),
        NEW_PARTLY_BOTTOM_FIELDS,
    )
    def test_merges_a_partly_bottom_new_field_as_its_typed_form(
        self,
        catalog_type: str,
        observed_type: HiveType,
        path: str,
        typed_text: str,
        target_text: str,
    ) -> None:
        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("c", catalog_type)), schema_of(("c", observed_type)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (field_added(path, parsed(typed_text)),)
        assert decision.target == schema(("c", target_text))

    def test_merges_only_the_typed_fields_beside_a_bottom_only_one(self) -> None:
        observed = struct_of(
            ("id", INT_TYPE), ("gone", NULL_TYPE), ("kept", STRING_TYPE)
        )

        decision = SchemaEvolver(EvolutionPolicy(), PARQUET).decide(
            schema(("c", "struct<id:int>")), schema_of(("c", observed)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (field_added("c.kept", STRING_TYPE),)
        assert decision.target == schema(("c", "struct<id:int,kept:string>"))

    def test_merges_a_widening_beside_a_bottom_only_new_field(self) -> None:
        observed = struct_of(("a", parsed("bigint")), ("gone", NULL_TYPE))

        decision = SchemaEvolver(EvolutionPolicy(readers=SPARK_4), PARQUET).decide(
            schema(("c", "struct<a:int>")), schema_of(("c", observed)), BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.EVOLVE
        assert decision.applied == (widening("c.a", "int", "bigint"),)
        assert decision.target == schema(("c", "struct<a:bigint>"))

    @pytest.mark.parametrize(("observed", "created"), NULL_ADDITIONS_TO_BOOTSTRAP)
    def test_bootstraps_only_the_typed_part_of_the_observed_schema(
        self, observed: Schema, created: Schema
    ) -> None:
        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.CREATE
        assert decision.target == created

    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    @pytest.mark.parametrize("bottom_type", BOTTOM_ONLY_TYPES)
    def test_refuses_to_bootstrap_from_only_bottom_columns(
        self, comparator: SchemaComparator, bottom_type: HiveType
    ) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        with pytest.raises(EmptyBootstrapError, match="no typed columns"):
            evolver.decide(None, schema_of(("gone", bottom_type)), comparator)

    def test_refuses_to_bootstrap_from_several_bottom_only_columns(self) -> None:
        observed = schema_of(
            ("first", NULL_TYPE),
            ("second", struct_of(("a", NULL_TYPE))),
            ("third", ArrayType(NULL_TYPE)),
        )
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        with pytest.raises(EmptyBootstrapError, match="no typed columns"):
            evolver.decide(None, observed, BY_NAME)

    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    def test_refuses_to_bootstrap_from_a_schema_without_columns(
        self, comparator: SchemaComparator
    ) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        with pytest.raises(EmptyBootstrapError, match="no typed columns"):
            evolver.decide(None, Schema(()), comparator)

    @pytest.mark.parametrize("preset", list(EvolutionPreset))
    def test_refuses_to_bootstrap_from_only_bottom_columns_under_every_preset(
        self, preset: EvolutionPreset
    ) -> None:
        policy = EvolutionPolicy.from_preset(preset, bootstrap=True)

        with pytest.raises(EmptyBootstrapError, match="no typed columns"):
            SchemaEvolver(policy, PARQUET).decide(
                None, schema_of(("gone", NULL_TYPE)), BY_NAME
            )

    def test_the_refusal_can_be_handled_as_a_value_error(self) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        with pytest.raises(ValueError, match="no typed columns") as refusal:
            evolver.decide(None, Schema(()), BY_NAME)

        assert type(refusal.value) is EmptyBootstrapError

    def test_quarantines_without_bootstrap_whatever_the_observed_columns(self) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=False), PARQUET)

        decision = evolver.decide(None, schema_of(("gone", NULL_TYPE)), BY_NAME)

        assert decision.outcome is EvolutionOutcome.QUARANTINE
        assert decision.target is None

    @pytest.mark.parametrize("bottom_type", BOTTOM_ONLY_TYPES)
    def test_quarantines_without_bootstrap_from_every_kind_of_bottom_column(
        self, bottom_type: HiveType
    ) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=False), PARQUET)

        decision = evolver.decide(None, schema_of(("gone", bottom_type)), BY_NAME)

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)

    def test_quarantines_without_bootstrap_from_a_schema_without_columns(self) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=False), PARQUET)

        decision = evolver.decide(None, Schema(()), BY_NAME)

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)

    @pytest.mark.parametrize(("observed_type", "typed_text"), NESTED_BOTTOM_BOOTSTRAPS)
    def test_bootstraps_without_the_bottom_parts_at_any_depth(
        self, observed_type: HiveType, typed_text: str
    ) -> None:
        observed = schema_of(("id", STRING_TYPE), ("c", observed_type))

        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.CREATE
        assert decision.target == schema(("id", "string"), ("c", typed_text))

    def test_bootstraps_typed_columns_in_their_observed_order(self) -> None:
        observed = schema_of(
            ("first", INT_TYPE),
            ("gone", NULL_TYPE),
            ("second", STRING_TYPE),
            ("also_gone", struct_of(("a", NULL_TYPE))),
            ("third", INT_TYPE),
        )

        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, observed, BY_NAME
        )

        assert decision.target == schema(
            ("first", "int"), ("second", "string"), ("third", "int")
        )

    def test_bootstraps_a_typed_column_beside_nested_all_bottom_columns(self) -> None:
        observed = schema_of(
            ("gone", struct_of(("a", struct_of(("b", NULL_TYPE))))),
            ("id", INT_TYPE),
            ("also_gone", ArrayType(struct_of(("a", NULL_TYPE)))),
        )

        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, observed, BY_NAME
        )

        assert decision.outcome is EvolutionOutcome.CREATE
        assert decision.target == schema(("id", "int"))

    def test_keeps_the_comment_of_a_partly_typed_bootstrap_column(self) -> None:
        observed = Schema(
            (
                Column(
                    "note",
                    struct_of(("a", INT_TYPE), ("b", NULL_TYPE)),
                    "free text",
                ),
            )
        )

        decision = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET).decide(
            None, observed, BY_NAME
        )

        assert decision.target == Schema(
            (Column("note", struct_of(("a", INT_TYPE)), "free text"),)
        )

    @pytest.mark.parametrize(("observed", "created"), NULL_ADDITIONS_TO_BOOTSTRAP)
    def test_bootstrap_matches_deciding_without_a_catalog(
        self, observed: Schema, created: Schema
    ) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        decision = evolver.bootstrap(observed)

        assert decision == evolver.decide(None, observed, BY_NAME)
        assert decision == EvolutionDecision(EvolutionOutcome.CREATE, created)

    def test_bootstrap_quarantines_when_it_is_disabled(self) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=False), PARQUET)

        decision = evolver.bootstrap(schema(("id", "string")))

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)

    def test_bootstrap_refuses_an_observed_schema_without_typed_columns(self) -> None:
        evolver = SchemaEvolver(EvolutionPolicy(bootstrap=True), PARQUET)

        with pytest.raises(EmptyBootstrapError, match="no typed columns"):
            evolver.bootstrap(schema_of(("gone", NULL_TYPE)))


class TestSchemaMergerWithBottomTypes:
    def test_never_writes_a_bottom_type_even_when_every_change_is_applied(
        self,
    ) -> None:
        catalog = schema(("n", "int"), ("c", "struct<a:int>"))
        observed = schema_of(
            ("n", NULL_TYPE),
            ("c", struct_of(("a", NULL_TYPE), ("extra", STRING_TYPE))),
        )
        applied = (
            null_in_file("n", "int"),
            null_in_file("c.a", "int"),
            field_added("c.extra", STRING_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(("n", "int"), ("c", "struct<a:int,extra:string>"))

    def test_keeps_the_catalog_type_where_the_file_is_null(self) -> None:
        catalog = schema(("n", "int"), ("c", "struct<a:int>"))
        observed = schema_of(
            ("n", NULL_TYPE),
            ("c", struct_of(("a", NULL_TYPE), ("extra", STRING_TYPE))),
            ("tail", STRING_TYPE),
        )
        applied = (
            field_added("c.extra", STRING_TYPE),
            column_added("tail", STRING_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(
            ("n", "int"), ("c", "struct<a:int,extra:string>"), ("tail", "string")
        )

    def test_merges_a_widening_beside_a_null_sibling_field(self) -> None:
        catalog = schema(("c", "struct<a:int,b:int>"))
        observed = schema_of(
            ("c", struct_of(("a", parsed("bigint")), ("b", NULL_TYPE)))
        )

        merged = SchemaMerger().merge(
            catalog, observed, (widening("c.a", "int", "bigint"),)
        )

        assert merged == schema(("c", "struct<a:bigint,b:int>"))

    @pytest.mark.parametrize("bottom_type", BOTTOM_ONLY_TYPES)
    def test_skips_an_applied_column_that_is_bottom_only(
        self, bottom_type: HiveType
    ) -> None:
        catalog = schema(("id", "string"))
        observed = schema_of(("id", STRING_TYPE), ("gone", bottom_type))

        merged = SchemaMerger().merge(
            catalog, observed, (column_added("gone", bottom_type),)
        )

        assert merged == catalog

    @pytest.mark.parametrize("bottom_type", BOTTOM_ONLY_TYPES)
    def test_skips_an_applied_field_that_is_bottom_only(
        self, bottom_type: HiveType
    ) -> None:
        catalog = schema(("c", "struct<inner:struct<id:int>>"))
        inner = struct_of(("id", INT_TYPE), ("gone", bottom_type))
        observed = schema_of(("c", struct_of(("inner", inner))))

        merged = SchemaMerger().merge(
            catalog, observed, (field_added("c.inner.gone", bottom_type),)
        )

        assert merged == catalog

    def test_appends_several_added_fields_of_one_struct_in_observed_order(self) -> None:
        catalog = schema(("c", "struct<id:int>"))
        observed = schema_of(
            (
                "c",
                struct_of(
                    ("id", INT_TYPE), ("second", STRING_TYPE), ("first", INT_TYPE)
                ),
            )
        )
        applied = (
            field_added("c.first", INT_TYPE),
            field_added("c.second", STRING_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(("c", "struct<id:int,second:string,first:int>"))

    def test_drops_only_the_bottom_only_fields_among_several_added_to_one_struct(
        self,
    ) -> None:
        catalog = schema(("c", "struct<id:int>"))
        partly = struct_of(("a", INT_TYPE), ("b", NULL_TYPE))
        observed_struct = struct_of(
            ("id", INT_TYPE),
            ("kept_first", STRING_TYPE),
            ("gone", NULL_TYPE),
            ("partly", partly),
            ("kept_last", INT_TYPE),
        )
        applied = (
            field_added("c.kept_first", STRING_TYPE),
            field_added("c.gone", NULL_TYPE),
            field_added("c.partly", partly),
            field_added("c.kept_last", INT_TYPE),
        )

        merged = SchemaMerger().merge(
            catalog, schema_of(("c", observed_struct)), applied
        )

        assert merged == schema(
            (
                "c",
                "struct<id:int,kept_first:string,partly:struct<a:int>,kept_last:int>",
            )
        )

    def test_merges_additions_under_different_parents_independently(self) -> None:
        catalog = schema(("c", "struct<id:int>"), ("d", "struct<id:int>"))
        observed = schema_of(
            ("c", struct_of(("id", INT_TYPE), ("x", STRING_TYPE), ("y", INT_TYPE))),
            ("d", struct_of(("id", INT_TYPE), ("z", STRING_TYPE))),
            ("e", INT_TYPE),
            ("f", NULL_TYPE),
        )
        applied = (
            field_added("c.x", STRING_TYPE),
            field_added("c.y", INT_TYPE),
            field_added("d.z", STRING_TYPE),
            column_added("e", INT_TYPE),
            column_added("f", NULL_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(
            ("c", "struct<id:int,x:string,y:int>"),
            ("d", "struct<id:int,z:string>"),
            ("e", "int"),
        )

    def test_merges_additions_at_several_depths_of_one_column(self) -> None:
        catalog = schema(("c", "struct<inner:struct<id:int>>"))
        inner = struct_of(("id", INT_TYPE), ("x", STRING_TYPE), ("y", INT_TYPE))
        observed = schema_of(("c", struct_of(("inner", inner), ("z", STRING_TYPE))))
        applied = (
            field_added("c.inner.x", STRING_TYPE),
            field_added("c.inner.y", INT_TYPE),
            field_added("c.z", STRING_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(
            ("c", "struct<inner:struct<id:int,x:string,y:int>,z:string>")
        )

    @pytest.mark.parametrize(
        ("catalog_type", "observed_type", "parent", "merged_type"),
        [
            pytest.param(
                "array<struct<id:int>>",
                ArrayType(
                    struct_of(("id", INT_TYPE), ("x", STRING_TYPE), ("gone", NULL_TYPE))
                ),
                "c.element",
                "array<struct<id:int,x:string>>",
                id="array-element",
            ),
            pytest.param(
                "map<string,struct<id:int>>",
                MapType(
                    STRING_TYPE,
                    struct_of(
                        ("id", INT_TYPE), ("x", STRING_TYPE), ("gone", NULL_TYPE)
                    ),
                ),
                "c.value",
                "map<string,struct<id:int,x:string>>",
                id="map-value",
            ),
        ],
    )
    def test_merges_additions_inside_containers_without_the_bottom_ones(
        self,
        catalog_type: str,
        observed_type: HiveType,
        parent: str,
        merged_type: str,
    ) -> None:
        applied = (
            field_added(f"{parent}.x", STRING_TYPE),
            field_added(f"{parent}.gone", NULL_TYPE),
        )

        merged = SchemaMerger().merge(
            schema(("c", catalog_type)), schema_of(("c", observed_type)), applied
        )

        assert merged == schema(("c", merged_type))

    def test_merges_a_widening_beside_added_fields_of_the_same_struct(self) -> None:
        catalog = schema(("c", "struct<a:int>"))
        observed = schema_of(
            (
                "c",
                struct_of(
                    ("a", parsed("bigint")), ("x", STRING_TYPE), ("gone", NULL_TYPE)
                ),
            )
        )
        applied = (
            widening("c.a", "int", "bigint"),
            field_added("c.x", STRING_TYPE),
            field_added("c.gone", NULL_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(("c", "struct<a:bigint,x:string>"))

    def test_skips_bottom_only_columns_among_several_added_ones(self) -> None:
        catalog = schema(("id", "string"))
        partly = struct_of(("a", INT_TYPE), ("b", NULL_TYPE))
        observed = schema_of(
            ("id", STRING_TYPE),
            ("first", INT_TYPE),
            ("gone", NULL_TYPE),
            ("second", STRING_TYPE),
            ("partly", partly),
        )
        applied = (
            column_added("first", INT_TYPE),
            column_added("gone", NULL_TYPE),
            column_added("second", STRING_TYPE),
            column_added("partly", partly),
        )

        merged = SchemaMerger().merge(catalog, observed, applied)

        assert merged == schema(
            ("id", "string"),
            ("first", "int"),
            ("second", "string"),
            ("partly", "struct<a:int>"),
        )

    def test_keeps_the_comment_of_an_added_column(self) -> None:
        catalog = schema(("id", "string"))
        partly = struct_of(("a", INT_TYPE), ("b", NULL_TYPE))
        observed = Schema(
            (Column("id", STRING_TYPE), Column("note", partly, "free text"))
        )

        merged = SchemaMerger().merge(
            catalog, observed, (column_added("note", partly),)
        )

        assert merged == Schema(
            (
                Column("id", STRING_TYPE),
                Column("note", struct_of(("a", INT_TYPE)), "free text"),
            )
        )

    def test_leaves_the_catalog_untouched_when_nothing_is_applied(self) -> None:
        catalog = schema(("n", "int"), ("c", "struct<a:int>"))
        observed = schema_of(
            ("n", NULL_TYPE),
            ("c", struct_of(("a", NULL_TYPE), ("x", STRING_TYPE))),
            ("tail", STRING_TYPE),
        )

        merged = SchemaMerger().merge(catalog, observed, ())

        assert merged == catalog


class TestSchemaEvolutionWithoutBottomTypes:
    @pytest.mark.parametrize("comparator", ADDITION_COMPARATORS)
    def test_a_new_column_keeps_its_complete_type(
        self, comparator: SchemaComparator
    ) -> None:
        extra_type = "struct<id:int,tags:array<string>,attrs:map<string,string>>"

        diff = comparator.compare(
            schema(("id", "string")), schema(("id", "string"), ("extra", extra_type))
        )

        assert diff.changes == (column_added("extra", parsed(extra_type)),)

    def test_a_new_nested_field_keeps_its_complete_type(self) -> None:
        diff = BY_NAME.compare(
            schema(("c", "struct<inner:struct<id:int>>")),
            schema(("c", "struct<inner:struct<id:int,extra:struct<a:int,b:string>>>")),
        )

        assert diff.changes == (
            field_added("c.inner.extra", parsed("struct<a:int,b:string>")),
        )

    @pytest.mark.parametrize(("catalog_type", "observed_type"), UNRELATED_TYPE_PAIRS)
    def test_unrelated_types_stay_conflicts(
        self, catalog_type: str, observed_type: str
    ) -> None:
        diff = BY_NAME.compare(
            schema(("n", catalog_type)), schema(("n", observed_type))
        )

        assert diff.changes == (
            schema_change(ChangeKind.TYPE_CONFLICT, "n", catalog_type, observed_type),
        )
