import pyarrow as pa
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshFileOutcome,
    RefreshLatest,
    RefreshPlan,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import ADDITIVE, parquet_bytes, table_contract
from .refresh_fixtures import RefreshScene, outcomes_of
from .schema_committer_fixtures import RivalWinsCatalog

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED

INT = pa.int32()
VOID = pa.null()

ID_ONLY = Schema((Column.of("id", "bigint"),))
ID_WITH_WEIGHT = ID_ONLY.with_columns((Column.of("weight", "int"),))
ID_WITH_QUANTITY = ID_ONLY.with_columns((Column.of("quantity", "int"),))
ID_WITH_WEIGHT_AND_PRICE = ID_WITH_WEIGHT.with_columns((Column.of("price", "int"),))
ID_WITH_PRICE = ID_ONLY.with_columns((Column.of("price", "int"),))
ID_WITH_PRICE_AND_WEIGHT = ID_WITH_PRICE.with_columns((Column.of("weight", "int"),))
ID_WITH_NOTES = ID_ONLY.with_columns((Column.of("notes", "string"),))
ID_WITH_NOTES_WEIGHT_AND_PRICE = ID_WITH_NOTES.with_columns(
    (Column.of("weight", "int"), Column.of("price", "int"))
)


def file_with(**kinds: pa.DataType) -> bytes:
    fields = [pa.field("id", pa.int64())]
    columns: dict[str, list[int | None]] = {"id": [1, 2]}
    for name, kind in kinds.items():
        fields.append(pa.field(name, kind))
        columns[name] = [None, None] if pa.types.is_null(kind) else [1, 2]

    return parquet_bytes(columns, pa.schema(fields))


def blocked_versions_of(plan: RefreshPlan) -> list[ObjectVersion]:
    return [file.version for file in plan.files if file.outcome is BLOCKED]


def reasons_of(plan: RefreshPlan) -> list[str | None]:
    return [file.reason for file in plan.files]


def new_scene() -> RefreshScene:
    return RefreshScene(table_contract(evolution=ADDITIVE), schema=ID_ONLY)


class TestAPlanKeepsTheGreedyMaximalCompatibleSet:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.source = self.scene.from_files(self.first, self.second, self.third)

    def test_merges_the_first_and_third_files_and_blocks_the_second(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED, MERGED]
        assert blocked_versions_of(plan) == [self.second]

    def test_targets_only_the_columns_of_the_merged_files(self) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == ID_WITH_WEIGHT_AND_PRICE

    def test_names_the_column_of_the_final_target_that_blocks_the_second_file(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        [first, second, third] = reasons_of(plan)
        assert first is None
        assert second is not None
        assert "price" in second
        assert "quantity" not in second
        assert third is None


class TestAnApplyCommitsTheGreedyMaximalCompatibleSet:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.source = self.scene.from_files(self.first, self.second, self.third)

    def test_adds_the_columns_of_the_merged_files_and_reports_the_same_outcomes(
        self,
    ) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED, BLOCKED, MERGED]
        assert result.plan.target == ID_WITH_WEIGHT_AND_PRICE
        assert self.scene.table().schema == ID_WITH_WEIGHT_AND_PRICE

    def test_uses_the_first_merged_file_as_the_sample_of_the_change(self) -> None:
        self.scene.apply(self.source)

        [change] = self.scene.changes()
        assert change.sample_object == self.first

    def test_reports_the_same_outcomes_as_a_plan_made_beforehand(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert result.plan.target == planned.target


class TestAnImmediateReplanReportsTheSameOutcomes:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.source = self.scene.from_files(self.first, self.second, self.third)

    def test_blocks_the_same_file_for_the_same_reason(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(replanned) == blocked_versions_of(planned)
        assert blocked_versions_of(replanned) == [self.second]
        assert reasons_of(replanned)[1] == reasons_of(planned)[1]

    def test_merges_nothing_further_after_the_apply(self) -> None:
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert outcomes_of(replanned) == [UNCHANGED, BLOCKED, UNCHANGED]
        assert not replanned.changes_schema

    def test_reports_the_same_blocked_file_from_a_later_invocation(self) -> None:
        self.scene.start_new_invocation()
        result = self.scene.apply(self.source)
        self.scene.start_new_invocation()

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(replanned) == blocked_versions_of(result.plan)
        assert not replanned.changes_schema

    def test_changes_nothing_when_the_apply_is_repeated(self) -> None:
        first_run = self.scene.apply(self.source)

        repeated = self.scene.apply(self.source)

        assert repeated.decision is CommitDecision.UNCHANGED
        assert outcomes_of(repeated.plan) == [UNCHANGED, BLOCKED, UNCHANGED]
        assert self.scene.table().schema == first_run.plan.target


class TestTheCompareAndSwapRefoldKeepsTheGreedySelection:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT))
        self.source = self.scene.from_files(self.first, self.second, self.third)

    def add_the_notes_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), ID_WITH_NOTES)

    def test_keeps_the_selection_when_a_rival_wrote_an_unrelated_column_before_the_commit(
        self,
    ) -> None:
        self.scene.committer.before_refresh = self.add_the_notes_column

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED, BLOCKED, MERGED]
        assert self.scene.table().schema == ID_WITH_NOTES_WEIGHT_AND_PRICE

    def test_keeps_the_selection_when_a_rival_wins_the_first_compare_and_swap(
        self,
    ) -> None:
        self.scene.use_catalog(RivalWinsCatalog(self.scene.lake.catalog, ID_WITH_NOTES))

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED, BLOCKED, MERGED]
        assert self.scene.table().schema == ID_WITH_NOTES_WEIGHT_AND_PRICE

    def test_reports_an_immediate_replan_as_unchanged_after_a_rival_won(self) -> None:
        self.scene.committer.before_refresh = self.add_the_notes_column
        result = self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(replanned) == blocked_versions_of(result.plan)
        assert not replanned.changes_schema

    def test_folds_against_a_column_a_rival_ingested_from_the_third_file(self) -> None:
        self.scene.committer.before_refresh = lambda: self.scene.ingest(self.third)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [MERGED, BLOCKED, UNCHANGED]
        assert self.scene.table().schema == ID_WITH_PRICE_AND_WEIGHT


class TestCyclicallyBlockingFilesTerminateWithAStableSelection:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.first = self.scene.put(
            "first.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.second = self.scene.put(
            "second.parquet", file_with(quantity=INT, price=VOID)
        )
        self.third = self.scene.put("third.parquet", file_with(price=INT, weight=VOID))
        self.source = self.scene.from_files(self.first, self.second, self.third)

    def seed_receipts_in_plan_order(self) -> None:
        for version in (self.first, self.second, self.third):
            self.scene.seed_receipt(version, ReceiptStatus.COMMITTED)

    def test_keeps_the_first_file_and_blocks_the_files_that_cannot_join_it(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED, BLOCKED]
        assert plan.target == ID_WITH_WEIGHT

    def test_names_the_final_target_column_that_blocks_the_third_file(self) -> None:
        plan = self.scene.plan(self.source)

        [first, _second, third] = reasons_of(plan)
        assert first is None
        assert third is not None
        assert "weight" in third

    def test_names_the_column_and_the_file_the_second_file_would_break(self) -> None:
        plan = self.scene.plan(self.source)

        [_first, second, _third] = reasons_of(plan)
        assert second is not None
        assert "quantity" in second
        assert self.first.key.uri in second

    def test_reports_the_same_reasons_when_it_applies(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert reasons_of(result.plan) == reasons_of(planned)
        [_first, second, _third] = reasons_of(result.plan)
        assert second is not None
        assert self.first.key.uri in second

    def test_reports_the_same_reasons_when_it_replans_after_the_apply(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert reasons_of(replanned)[1:] == reasons_of(planned)[1:]

    def test_reports_the_same_reasons_for_a_latest_selection(self) -> None:
        self.seed_receipts_in_plan_order()

        planned = self.scene.plan(self.source)
        latest = self.scene.plan(RefreshLatest(3))

        assert reasons_of(latest) == reasons_of(planned)
        [_first, second, _third] = reasons_of(latest)
        assert second is not None
        assert self.first.key.uri in second

    def test_applies_the_same_selection(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED, BLOCKED, BLOCKED]
        assert self.scene.table().schema == ID_WITH_WEIGHT

    def test_replans_the_same_selection_after_the_apply(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert outcomes_of(replanned) == [UNCHANGED, BLOCKED, BLOCKED]
        assert blocked_versions_of(replanned) == blocked_versions_of(planned)
        assert not replanned.changes_schema

    def test_plans_the_same_result_on_every_run(self) -> None:
        first_run = self.scene.plan(self.source)

        second_run = self.scene.plan(self.source)

        assert second_run == first_run

    def test_plans_the_same_result_for_the_same_files_in_another_scene(self) -> None:
        other = new_scene()
        files = [
            other.put("first.parquet", file_with(weight=INT, quantity=VOID)),
            other.put("second.parquet", file_with(quantity=INT, price=VOID)),
            other.put("third.parquet", file_with(price=INT, weight=VOID)),
        ]

        planned = self.scene.plan(self.source)
        replicated = other.plan(other.from_files(*files))

        assert outcomes_of(replicated) == outcomes_of(planned)
        assert replicated.target == planned.target

    def test_plans_the_same_result_for_a_latest_selection_in_the_same_order(
        self,
    ) -> None:
        self.seed_receipts_in_plan_order()

        planned = self.scene.plan(self.source)
        latest = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(latest) == outcomes_of(planned)
        assert latest.target == planned.target

    def test_selects_the_first_file_for_a_latest_selection(self) -> None:
        self.seed_receipts_in_plan_order()

        latest = self.scene.plan(RefreshLatest(3))

        assert outcomes_of(latest) == [MERGED, BLOCKED, BLOCKED]
        assert latest.target == ID_WITH_WEIGHT


class TestAMutuallyBlockingPairIsDecidedByPlanOrder:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.weighing = self.scene.put(
            "weighing.parquet", file_with(weight=INT, quantity=VOID)
        )
        self.counting = self.scene.put(
            "counting.parquet", file_with(quantity=INT, weight=VOID)
        )

    def test_keeps_the_first_file_and_names_the_column_that_blocks_the_second(
        self,
    ) -> None:
        plan = self.scene.plan(self.scene.from_files(self.weighing, self.counting))

        assert outcomes_of(plan) == [MERGED, BLOCKED]
        assert plan.target == ID_WITH_WEIGHT
        [_first, second] = reasons_of(plan)
        assert second is not None
        assert "weight" in second

    def test_keeps_the_other_file_when_the_order_is_reversed(self) -> None:
        plan = self.scene.plan(self.scene.from_files(self.counting, self.weighing))

        assert outcomes_of(plan) == [MERGED, BLOCKED]
        assert plan.target == ID_WITH_QUANTITY

    def test_replans_the_same_blocked_file_after_the_apply(self) -> None:
        source = self.scene.from_files(self.weighing, self.counting)
        self.scene.apply(source)

        replanned = self.scene.plan(source)

        assert outcomes_of(replanned) == [UNCHANGED, BLOCKED]
        assert not replanned.changes_schema


class TestAVoidFileAfterATypedFileStillBlocksAgainstTheFinalTarget:
    def setup_method(self) -> None:
        self.scene = new_scene()
        self.typed = self.scene.put("typed.parquet", file_with(quantity=INT))
        self.void = self.scene.put("void.parquet", file_with(quantity=VOID))
        self.plain = self.scene.put("plain.parquet", file_with())
        self.source = self.scene.from_files(self.typed, self.void, self.plain)

    def test_blocks_the_void_file_and_leaves_the_plain_file_unchanged(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED, BLOCKED, UNCHANGED]
        assert plan.target == ID_WITH_QUANTITY

    def test_names_the_typed_column_as_the_reason_of_the_void_file(self) -> None:
        plan = self.scene.plan(self.source)

        [typed, void, plain] = reasons_of(plan)
        assert typed is None
        assert void is not None
        assert "quantity" in void
        assert plain is None

    def test_reports_the_same_outcomes_when_it_applies_and_replans(self) -> None:
        result = self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert outcomes_of(result.plan) == [MERGED, BLOCKED, UNCHANGED]
        assert self.scene.table().schema == ID_WITH_QUANTITY
        assert outcomes_of(replanned) == [UNCHANGED, BLOCKED, UNCHANGED]
