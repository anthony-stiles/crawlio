from collections.abc import Callable
from dataclasses import dataclass

import pyarrow as pa
import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import RefreshError, RefreshFileOutcome
from crawlio.domain.events import EventType
from crawlio.domain.evolution import EvolutionPolicy, EvolutionPreset
from crawlio.domain.hive_types import ArrayType, HiveType, MapType
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column, Schema

from .application_fixtures import parquet_bytes, table_contract
from .refresh_fixtures import RefreshScene, outcomes_of
from .typed_evidence_fixtures import BIGINT, INT, STRING, struct_of

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED

ATHENA_READERS = ReaderSet((Reader.ATHENA_V3,))
ADDITIVE_FOR_ATHENA = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ATHENA_READERS
)
ATTRS_TABLE_TYPE = MapType(INT, struct_of(x=INT))
WIDENED_ATTRS_TABLE_TYPE = MapType(BIGINT, struct_of(x=INT))


def attrs_arrow(
    key: pa.DataType, value_field: str, value_type: pa.DataType
) -> pa.DataType:
    return pa.map_(key, pa.struct([(value_field, value_type)]))


def as_it_is(hive_type: HiveType) -> HiveType:
    return hive_type


def in_a_struct(hive_type: HiveType) -> HiveType:
    return struct_of(attrs=hive_type)


def in_an_array(hive_type: HiveType) -> HiveType:
    return ArrayType(hive_type)


def arrow_as_it_is(arrow_type: pa.DataType) -> pa.DataType:
    return arrow_type


def arrow_in_a_struct(arrow_type: pa.DataType) -> pa.DataType:
    return pa.struct([("attrs", arrow_type)])


def arrow_in_an_array(arrow_type: pa.DataType) -> pa.DataType:
    return pa.list_(arrow_type)


def parquet_without_rows(arrow_schema: pa.Schema) -> bytes:
    return parquet_bytes({field.name: [] for field in arrow_schema}, arrow_schema)


@dataclass(frozen=True)
class Shape:
    wrap_hive: Callable[[HiveType], HiveType]
    wrap_arrow: Callable[[pa.DataType], pa.DataType]

    @property
    def table(self) -> Schema:
        return Schema(
            (
                Column("anchor", STRING),
                Column("attrs", self.wrap_hive(ATTRS_TABLE_TYPE)),
            )
        )

    @property
    def widened_table(self) -> Schema:
        return Schema(
            (
                Column("anchor", STRING),
                Column("attrs", self.wrap_hive(WIDENED_ATTRS_TABLE_TYPE)),
            )
        )

    def matching_file(self) -> bytes:
        return self.file_with(pa.int32(), "x", pa.int32(), with_anchor=True)

    def widened_file(self) -> bytes:
        return self.file_with(pa.int64(), "x", pa.int32(), with_anchor=True)

    def typed_empty_file(self) -> bytes:
        return self.file_with(pa.int64(), "extra", pa.null())

    def bottoms_matching_file(self) -> bytes:
        return self.file_with(pa.int32(), "x", pa.null())

    def bottoms_matching_wider_key_file(self) -> bytes:
        return self.file_with(pa.int64(), "x", pa.null())

    def file_with(
        self,
        key: pa.DataType,
        value_field: str,
        value_type: pa.DataType,
        *,
        with_anchor: bool = False,
    ) -> bytes:
        attrs = pa.field(
            "attrs", self.wrap_arrow(attrs_arrow(key, value_field, value_type))
        )
        anchor = [pa.field("anchor", pa.string())] if with_anchor else []

        return parquet_without_rows(pa.schema([*anchor, attrs]))


MAP_SHAPE = Shape(as_it_is, arrow_as_it_is)
STRUCT_SHAPE = Shape(in_a_struct, arrow_in_a_struct)
ARRAY_SHAPE = Shape(in_an_array, arrow_in_an_array)
EVERY_SHAPE = pytest.mark.parametrize(
    "shape", [MAP_SHAPE, STRUCT_SHAPE, ARRAY_SHAPE], ids=["map", "struct", "array"]
)
EITHER_ORDER = pytest.mark.parametrize(
    "typed_empty_first", [False, True], ids=["after", "before"]
)

EXTRA_ONLY_FILE = parquet_without_rows(pa.schema([("extra", pa.null())]))
ANCHOR_WITH_EXTRA_FILE = parquet_without_rows(
    pa.schema([("anchor", pa.string()), ("extra", pa.null())])
)
QUANTITY_WITH_ATTRS_FILE = parquet_without_rows(
    pa.schema(
        [
            ("anchor", pa.string()),
            ("attrs", attrs_arrow(pa.int32(), "x", pa.int32())),
            ("quantity", pa.int32()),
        ]
    )
)
TABLE_WITH_QUANTITY = MAP_SHAPE.table.with_columns((Column.of("quantity", "int"),))


def scene_of(shape: Shape) -> RefreshScene:
    return RefreshScene(
        table_contract(evolution=ADDITIVE_FOR_ATHENA), schema=shape.table
    )


def evidence_beyond(scene: RefreshScene, table: Schema) -> list[Column]:
    return [
        column
        for call in scene.committer.refresh_calls
        for column in call.merged.columns
        if column not in table.columns
    ]


class TestRefreshIgnoresATypedEmptyFileThatWouldWidenTheKey:
    def start(self, shape: Shape, typed_empty_first: bool) -> None:
        self.scene = scene_of(shape)
        self.shape = shape
        self.before = self.scene.table()
        matching = self.scene.put("matching.parquet", shape.matching_file())
        typed_empty = self.scene.put("typed-empty.parquet", shape.typed_empty_file())
        files = (
            (typed_empty, matching) if typed_empty_first else (matching, typed_empty)
        )
        self.source = self.scene.from_files(*files)

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_plans_both_files_as_unchanged(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [UNCHANGED, UNCHANGED]

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_plans_a_target_that_keeps_the_catalog_schema(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        plan = self.scene.plan(self.source)

        assert plan.target == shape.table
        assert not plan.changes_schema

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_applies_nothing_and_reports_the_table_unchanged(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.UNCHANGED

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_keeps_the_key_type_in_the_catalog(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        self.scene.apply(self.source)

        assert self.scene.table().schema == shape.table

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_creates_no_table_version(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        self.scene.apply(self.source)

        assert self.scene.catalog.update_attempts == 0
        assert self.scene.table().version_id == self.before.version_id

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_agrees_with_the_plan(self, shape: Shape, typed_empty_first: bool) -> None:
        self.start(shape, typed_empty_first)
        plan = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == outcomes_of(plan)
        assert result.plan.target == plan.target
        assert self.scene.table().schema == plan.target

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_writes_no_change_record_and_delivers_no_schema_event(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        self.scene.apply(self.source)

        assert self.scene.changes() == []
        assert self.scene.delivered(EventType.SCHEMA_CHANGED) == []

    @EVERY_SHAPE
    @EITHER_ORDER
    def test_hands_the_committer_evidence_equal_to_the_table(
        self, shape: Shape, typed_empty_first: bool
    ) -> None:
        self.start(shape, typed_empty_first)

        self.scene.apply(self.source)

        merged = [call.merged for call in self.scene.committer.refresh_calls]
        assert merged == [shape.table]


class TestRefreshIgnoresATypedEmptyFileAlone:
    def setup_method(self) -> None:
        self.scene = scene_of(MAP_SHAPE)
        self.before = self.scene.table()
        self.typed_empty = self.scene.put(
            "typed-empty.parquet", MAP_SHAPE.typed_empty_file()
        )
        self.source = self.scene.from_files(self.typed_empty)

    def test_plans_the_file_as_unchanged_with_the_catalog_schema_as_target(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [UNCHANGED]
        assert plan.target == MAP_SHAPE.table

    def test_applies_nothing(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.UNCHANGED
        assert self.scene.table() == self.before
        assert self.scene.catalog.update_attempts == 0

    def test_hands_the_committer_no_column_the_table_lacks(self) -> None:
        self.scene.apply(self.source)

        assert evidence_beyond(self.scene, MAP_SHAPE.table) == []


class TestRefreshStillBlocksATypedEmptyFileWhoseBottomsMatchTheTable:
    def start(self, shape: Shape) -> None:
        self.scene = scene_of(shape)
        self.before = self.scene.table()
        self.matching = self.scene.put("matching.parquet", shape.matching_file())
        self.bottoms = self.scene.put("bottoms.parquet", shape.bottoms_matching_file())
        self.wider_bottoms = self.scene.put(
            "wider-bottoms.parquet", shape.bottoms_matching_wider_key_file()
        )

    @EVERY_SHAPE
    def test_plans_the_file_as_blocked_and_unmerged(self, shape: Shape) -> None:
        self.start(shape)

        plan = self.scene.plan(self.scene.from_files(self.matching, self.bottoms))

        assert outcomes_of(plan) == [UNCHANGED, BLOCKED]
        assert not plan.files[1].approves
        assert not plan.files[1].merges

    @EVERY_SHAPE
    def test_blocks_the_file_even_when_its_key_is_wider(self, shape: Shape) -> None:
        self.start(shape)

        plan = self.scene.plan(self.scene.from_files(self.matching, self.wider_bottoms))

        assert outcomes_of(plan) == [UNCHANGED, BLOCKED]
        assert plan.target == shape.table

    @EVERY_SHAPE
    def test_applies_nothing_from_a_blocked_file_with_a_wider_key(
        self, shape: Shape
    ) -> None:
        self.start(shape)

        result = self.scene.apply(
            self.scene.from_files(self.matching, self.wider_bottoms)
        )

        assert result.decision is CommitDecision.UNCHANGED
        assert self.scene.table().schema == shape.table
        assert self.scene.catalog.update_attempts == 0

    @EVERY_SHAPE
    def test_hands_the_committer_evidence_without_the_blocked_file(
        self, shape: Shape
    ) -> None:
        self.start(shape)

        self.scene.apply(self.scene.from_files(self.wider_bottoms, self.matching))

        merged = [call.merged for call in self.scene.committer.refresh_calls]
        assert merged == [shape.table]

    def test_refuses_without_touching_anything_when_it_is_the_only_file(self) -> None:
        self.start(MAP_SHAPE)

        with pytest.raises(RefreshError):
            self.scene.apply(self.scene.from_files(self.bottoms))

        assert self.scene.table() == self.before
        assert self.scene.committer.refresh_calls == []
        assert self.scene.changes() == []


class TestRefreshNeverAddsAColumnFromAVoidOnlyFile:
    def setup_method(self) -> None:
        self.scene = scene_of(MAP_SHAPE)
        self.before = self.scene.table()
        self.matching = self.scene.put("matching.parquet", MAP_SHAPE.matching_file())
        self.extra_only = self.scene.put("extra-only.parquet", EXTRA_ONLY_FILE)
        self.anchor_with_extra = self.scene.put(
            "anchor-with-extra.parquet", ANCHOR_WITH_EXTRA_FILE
        )

    @EITHER_ORDER
    def test_plans_a_void_only_file_next_to_a_typed_file_as_unchanged(
        self, typed_empty_first: bool
    ) -> None:
        files = (
            (self.extra_only, self.matching)
            if typed_empty_first
            else (self.matching, self.extra_only)
        )

        plan = self.scene.plan(self.scene.from_files(*files))

        assert outcomes_of(plan) == [UNCHANGED, UNCHANGED]
        assert plan.target == MAP_SHAPE.table

    @EITHER_ORDER
    def test_applies_nothing_for_a_void_only_file_next_to_a_typed_file(
        self, typed_empty_first: bool
    ) -> None:
        files = (
            (self.extra_only, self.matching)
            if typed_empty_first
            else (self.matching, self.extra_only)
        )

        result = self.scene.apply(self.scene.from_files(*files))

        assert result.decision is CommitDecision.UNCHANGED
        assert self.scene.table() == self.before
        assert self.scene.catalog.update_attempts == 0

    def test_hands_the_committer_no_void_column(self) -> None:
        self.scene.apply(self.scene.from_files(self.matching, self.extra_only))

        assert evidence_beyond(self.scene, MAP_SHAPE.table) == []

    def test_applies_nothing_for_a_void_only_file_alone(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.extra_only))

        assert result.decision is CommitDecision.UNCHANGED
        assert self.scene.table() == self.before
        assert evidence_beyond(self.scene, MAP_SHAPE.table) == []

    def test_adds_only_the_typed_column_when_a_typed_file_brings_one(self) -> None:
        quantity = self.scene.put("quantity.parquet", QUANTITY_WITH_ATTRS_FILE)

        result = self.scene.apply(self.scene.from_files(self.extra_only, quantity))

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == TABLE_WITH_QUANTITY
        assert [call.merged for call in self.scene.committer.refresh_calls] == [
            TABLE_WITH_QUANTITY
        ]

    def test_leaves_the_table_alone_for_a_file_mixing_a_known_column_with_a_void_one(
        self,
    ) -> None:
        result = self.scene.apply(self.scene.from_files(self.anchor_with_extra))

        assert result.decision is CommitDecision.UNCHANGED
        assert self.scene.table() == self.before
        assert evidence_beyond(self.scene, MAP_SHAPE.table) == []


class TestRefreshStillWidensFromTypedEvidenceAroundTypedEmptyFiles:
    def setup_method(self) -> None:
        self.scene = scene_of(MAP_SHAPE)
        self.matching = self.scene.put("matching.parquet", MAP_SHAPE.matching_file())
        self.widened = self.scene.put("widened.parquet", MAP_SHAPE.widened_file())
        self.typed_empty = self.scene.put(
            "typed-empty.parquet", MAP_SHAPE.typed_empty_file()
        )
        self.extra_only = self.scene.put("extra-only.parquet", EXTRA_ONLY_FILE)

    def test_plans_the_typed_widening_as_merged(self) -> None:
        plan = self.scene.plan(self.scene.from_files(self.matching, self.widened))

        assert outcomes_of(plan) == [UNCHANGED, MERGED]
        assert plan.target == MAP_SHAPE.widened_table

    @pytest.mark.parametrize(
        "typed_empty_first", [False, True], ids=["after", "before"]
    )
    def test_evolves_to_the_wider_key_without_any_void_field(
        self, typed_empty_first: bool
    ) -> None:
        files = (
            (self.typed_empty, self.widened)
            if typed_empty_first
            else (self.widened, self.typed_empty)
        )

        result = self.scene.apply(self.scene.from_files(*files))

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == MAP_SHAPE.widened_table

    def test_evolves_to_the_wider_key_next_to_a_void_only_file(self) -> None:
        result = self.scene.apply(
            self.scene.from_files(self.extra_only, self.widened, self.typed_empty)
        )

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == MAP_SHAPE.widened_table
