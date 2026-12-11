import pyarrow as pa
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import RefreshFileOutcome, RefreshPlan
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    parquet_bytes,
    table_contract,
)
from .ingest_fixtures import INVENTORY_ARROW, QUANTITY_FILE
from .refresh_fixtures import (
    ATHENA_ONLY,
    INVENTORY_WITH_WEIGHT,
    WEIGHT_ARROW,
    WEIGHT_FILE,
    RefreshScene,
    outcomes_of,
)

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED
UNCHANGED = RefreshFileOutcome.UNCHANGED

ADDITIVE_FOR_ATHENA = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ATHENA_ONLY
)
ADDITIVE_FOR_SPARK = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ReaderSet((Reader.SPARK_3_5,))
)
ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
NULL_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [None, None]},
    INVENTORY_ARROW.append(pa.field("quantity", pa.null())),
)
WEIGHT_AND_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": [1.5, 2.5], "quantity": [5, 6]},
    WEIGHT_ARROW.append(pa.field("quantity", pa.int32())),
)
BIGINT_QUANTITY_AND_PRICE_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6], "price": [1.5, 2.5]},
    INVENTORY_ARROW.append(pa.field("quantity", pa.int64())).append(
        pa.field("price", pa.float64())
    ),
)
INVENTORY_WITH_WEIGHT_AND_QUANTITY = INVENTORY_WITH_WEIGHT.with_columns(
    (Column.of("quantity", "int"),)
)
INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE = INVENTORY_SCHEMA.with_columns(
    (Column.of("quantity", "bigint"), Column.of("price", "double"))
)
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)


def blocked_versions_of(plan: RefreshPlan) -> list[ObjectVersion]:
    return [file.version for file in plan.files if file.outcome is BLOCKED]


def reasons_of(plan: RefreshPlan) -> list[str | None]:
    return [file.reason for file in plan.files]


class TestAnEarlierFileMadeUnreadableByALaterFile:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE))
        self.void_quantity = self.scene.put("void-quantity.parquet", NULL_QUANTITY_FILE)
        self.int_quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.void_quantity, self.int_quantity)

    def test_plans_the_file_with_the_void_column_as_blocked(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [BLOCKED, MERGED]
        assert plan.target == INVENTORY_WITH_QUANTITY

    def test_names_the_column_the_void_file_cannot_be_read_under(self) -> None:
        plan = self.scene.plan(self.source)

        [reason, no_reason] = reasons_of(plan)
        assert reason is not None
        assert "quantity" in reason
        assert no_reason is None

    def test_reports_the_same_outcomes_when_it_applies(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_plans_what_an_immediate_replan_blocks_after_it_applied(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(planned) == blocked_versions_of(replanned)
        assert blocked_versions_of(replanned) == [self.void_quantity]
        assert outcomes_of(replanned) == [BLOCKED, UNCHANGED]

    def test_reports_what_an_immediate_replan_blocks_from_a_later_invocation(
        self,
    ) -> None:
        self.scene.start_new_invocation()
        result = self.scene.apply(self.source)
        self.scene.start_new_invocation()

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(result.plan) == blocked_versions_of(replanned)

    def test_reports_the_block_when_the_table_moved_before_the_commit(self) -> None:
        weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.scene.committer.before_refresh = lambda: self.scene.ingest(weight)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert blocked_versions_of(result.plan) == [self.void_quantity]

    def test_uses_the_file_that_merges_as_the_sample_of_the_change(self) -> None:
        self.scene.apply(self.source)

        [change] = self.scene.changes()
        assert change.sample_object == self.int_quantity

    def test_applies_the_file_that_carries_the_column_when_it_comes_first(self) -> None:
        source = self.scene.from_files(self.int_quantity, self.void_quantity)

        plan = self.scene.plan(source)
        result = self.scene.apply(source)

        assert outcomes_of(plan) == [MERGED, BLOCKED]
        assert outcomes_of(result.plan) == [MERGED, BLOCKED]
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY


class TestAContributingFileMadeUnreadableByALaterContribution:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        self.lacking_quantity = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.having_quantity = self.scene.put(
            "weight-and-quantity.parquet", WEIGHT_AND_QUANTITY_FILE
        )
        self.source = self.scene.from_files(self.lacking_quantity, self.having_quantity)

    def test_plans_the_file_that_lacks_the_later_column_as_blocked(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [BLOCKED, MERGED]

    def test_names_the_missing_column_as_the_reason(self) -> None:
        plan = self.scene.plan(self.source)

        [blocked, _merged] = plan.files
        assert blocked.reason is not None
        assert "quantity" in blocked.reason

    def test_keeps_the_columns_of_the_file_that_merges_in_the_target(self) -> None:
        plan = self.scene.plan(self.source)

        assert plan.target == INVENTORY_WITH_WEIGHT_AND_QUANTITY

    def test_reports_the_same_outcomes_when_it_applies(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [BLOCKED, MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT_AND_QUANTITY

    def test_plans_what_an_immediate_replan_blocks_after_it_applied(self) -> None:
        planned = self.scene.plan(self.source)
        self.scene.apply(self.source)

        replanned = self.scene.plan(self.source)

        assert blocked_versions_of(planned) == blocked_versions_of(replanned)
        assert outcomes_of(replanned) == [BLOCKED, UNCHANGED]

    def test_uses_the_file_that_merges_as_the_sample_of_the_change(self) -> None:
        self.scene.apply(self.source)

        [change] = self.scene.changes()
        assert change.sample_object == self.having_quantity


class TestReaderSafeWideningsAcrossFilesStillMergeEveryFile:
    def test_merges_both_files_for_readers_that_allow_the_widening(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_ATHENA))
        narrow = scene.put("quantity.parquet", QUANTITY_FILE)
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        source = scene.from_files(narrow, wide)

        plan = scene.plan(source)
        result = scene.apply(source)

        assert outcomes_of(plan) == [MERGED, MERGED]
        assert outcomes_of(result.plan) == [MERGED, MERGED]
        assert scene.table().schema == INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE

    def test_blocks_neither_file_on_an_immediate_replan(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_ATHENA))
        narrow = scene.put("quantity.parquet", QUANTITY_FILE)
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        source = scene.from_files(narrow, wide)
        scene.apply(source)

        replanned = scene.plan(source)

        assert outcomes_of(replanned) == [UNCHANGED, UNCHANGED]

    def test_blocks_neither_file_when_the_widening_stays_proposed(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        narrow = scene.put("quantity.parquet", QUANTITY_FILE)
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        source = scene.from_files(narrow, wide)

        plan = scene.plan(source)
        result = scene.apply(source)
        replanned = scene.plan(source)

        assert outcomes_of(plan) == [MERGED, MERGED]
        assert outcomes_of(result.plan) == [MERGED, MERGED]
        assert BLOCKED not in outcomes_of(replanned)
        assert scene.table().schema == INVENTORY_WITH_QUANTITY_AND_PRICE
