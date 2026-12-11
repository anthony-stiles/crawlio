import pyarrow as pa
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import RefreshFileOutcome
from crawlio.domain.events import EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.reader_compatibility import Reader, ReaderSet
from crawlio.domain.schema import Column
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    parquet_bytes,
    table_contract,
)
from .ingest_fixtures import INVENTORY_ARROW, QUANTITY_FILE
from .refresh_fixtures import (
    ATHENA_ONLY,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    INVENTORY_WITH_WEIGHT,
    WEIGHT_ARROW,
    WEIGHT_FILE,
    RefreshScene,
    outcomes_of,
)

ADDITIVE_FOR_SPARK = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ReaderSet((Reader.SPARK_3_5,))
)
ADDITIVE_FOR_ATHENA = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, readers=ATHENA_ONLY
)
ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
BIGINT_QUANTITY_ARROW = INVENTORY_ARROW.append(pa.field("quantity", pa.int64()))
BIGINT_QUANTITY_AND_PRICE_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6], "price": [1.5, 2.5]},
    BIGINT_QUANTITY_ARROW.append(pa.field("price", pa.float64())),
)
WEIGHT_AND_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": [1.5, 2.5], "quantity": [5, 6]},
    WEIGHT_ARROW.append(pa.field("quantity", pa.int32())),
)
INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE = INVENTORY_SCHEMA.with_columns(
    (Column.of("quantity", "bigint"), Column.of("price", "double"))
)
INVENTORY_WITH_WEIGHT_QUANTITY_AND_PRICE = INVENTORY_WITH_WEIGHT.with_columns(
    (Column.of("quantity", "int"), Column.of("price", "double"))
)
INVENTORY_WITH_QUANTITY_AND_WEIGHT = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("weight", "double"),)
)


class TestRefreshCommitsExactlyWhatItsPlanShowsForAReaderUnsafeWidening:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        self.narrow = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.wide = self.scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        self.source = self.scene.from_files(self.narrow, self.wide)

    def test_plans_the_narrow_type_beside_the_price_with_the_widening_unapproved(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [
            RefreshFileOutcome.MERGED,
            RefreshFileOutcome.MERGED,
        ]
        assert [file.approves for file in plan.files] == [True, False]
        assert plan.target == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_commits_the_planned_schema_and_keeps_the_narrow_type(self) -> None:
        planned = self.scene.plan(self.source).target

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == planned
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_reports_the_schema_it_committed_as_the_plan_target(self) -> None:
        result = self.scene.apply(self.source)

        assert result.plan.target == self.scene.table().schema

    def test_approves_nothing_and_leaves_no_change_approved(self) -> None:
        result = self.scene.apply(self.source)

        assert result.approved == ()
        assert ChangeStatus.APPROVED not in self.scene.change_statuses().values()

    def test_commits_the_same_schema_on_a_rerun(self) -> None:
        self.scene.apply(self.source)

        rerun = self.scene.apply(self.source)

        assert rerun.decision is CommitDecision.UNCHANGED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_commits_the_planned_schema_in_a_later_invocation(self) -> None:
        planned = self.scene.plan(self.source).target
        self.scene.start_new_invocation()

        self.scene.apply(self.source)

        assert self.scene.table().schema == planned


class TestRefreshFoldsAgainstATableThatMovedBeforeItCommitted:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        self.narrow = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.wide = self.scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.narrow, self.wide)
        self.scene.committer.before_refresh = self.ingest_the_weight

    def ingest_the_weight(self) -> None:
        self.scene.ingest(self.weight)

    def test_keeps_the_narrow_type_beside_the_column_ingest_added_first(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT_QUANTITY_AND_PRICE

    def test_reports_the_committed_schema_as_the_plan_target(self) -> None:
        result = self.scene.apply(self.source)

        assert result.plan.target == self.scene.table().schema

    def test_leaves_the_widening_unapproved(self) -> None:
        result = self.scene.apply(self.source)

        assert result.approved == ()
        assert ChangeStatus.APPROVED not in self.scene.change_statuses().values()

    def test_commits_the_same_schema_from_a_later_invocation(self) -> None:
        self.scene.start_new_invocation()
        self.scene.ingest(self.weight)

        self.scene.apply(self.source)

        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT_QUANTITY_AND_PRICE


class TestRefreshStillLandsAReaderSafeWidening:
    def test_widens_the_column_the_earlier_file_added_for_readers_that_allow_it(
        self,
    ) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_ATHENA))
        narrow = scene.put("quantity.parquet", QUANTITY_FILE)
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        source = scene.from_files(narrow, wide)

        plan = scene.plan(source)
        result = scene.apply(source)

        assert [file.approves for file in plan.files] == [True, True]
        assert plan.target == INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE
        assert result.decision is CommitDecision.EVOLVED
        assert scene.table().schema == INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE

    def test_adds_the_wide_column_when_it_is_the_first_file_that_has_it(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        source = scene.from_files(wide)

        plan = scene.plan(source)
        result = scene.apply(source)

        assert plan.target == INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE
        assert result.decision is CommitDecision.EVOLVED
        assert scene.table().schema == plan.target

    def test_commits_the_planned_schema_when_the_wide_file_comes_first(self) -> None:
        scene = RefreshScene(table_contract(evolution=ADDITIVE_FOR_SPARK))
        wide = scene.put(
            "bigint-quantity-and-price.parquet", BIGINT_QUANTITY_AND_PRICE_FILE
        )
        narrow = scene.put("quantity.parquet", QUANTITY_FILE)
        source = scene.from_files(wide, narrow)

        plan = scene.plan(source)
        scene.apply(source)

        assert scene.table().schema == plan.target
        assert scene.table().schema == INVENTORY_WITH_BIGINT_QUANTITY_AND_PRICE


class TestApplyReportsTheOutcomesOfTheAttemptThatLanded:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        self.lacking_quantity = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.having_quantity = self.scene.put(
            "weight-and-quantity.parquet", WEIGHT_AND_QUANTITY_FILE
        )
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.lacking_quantity, self.having_quantity)

    def ingest_the_quantity(self) -> None:
        self.scene.ingest(self.quantity)

    def test_plans_the_file_lacking_the_folded_column_as_blocked(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [
            RefreshFileOutcome.BLOCKED,
            RefreshFileOutcome.MERGED,
        ]

    def test_reports_the_same_outcomes_when_nothing_moved(self) -> None:
        planned = self.scene.plan(self.source)

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == outcomes_of(planned)
        assert result.plan.target == planned.target

    def test_reports_the_file_that_lacks_the_new_column_as_blocked(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [
            RefreshFileOutcome.BLOCKED,
            RefreshFileOutcome.MERGED,
        ]

    def test_names_the_missing_column_as_the_reason_for_blocking(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        [blocked, _merged] = result.plan.files
        assert blocked.version == self.lacking_quantity
        assert blocked.reason is not None
        assert "quantity" in blocked.reason

    def test_reports_the_committed_schema_as_the_plan_target(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_WEIGHT
        assert result.plan.target == self.scene.table().schema


class TestApplyExcludesTheOnlyContributorThatTheMovedTableBlocks:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.source = self.scene.from_files(self.weight)

    def ingest_the_quantity(self) -> None:
        self.scene.ingest(self.quantity)

    def test_plans_the_weight_file_as_merged_before_ingest_adds_the_column(
        self,
    ) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [RefreshFileOutcome.MERGED]
        assert plan.target == INVENTORY_WITH_WEIGHT

    def test_reports_the_weight_file_as_blocked_once_ingest_added_the_column(
        self,
    ) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [RefreshFileOutcome.BLOCKED]

    def test_names_the_missing_column_as_the_reason_for_blocking(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        [blocked] = result.plan.files
        assert blocked.version == self.weight
        assert blocked.reason is not None
        assert "quantity" in blocked.reason

    def test_reports_the_refresh_as_quarantined_and_keeps_the_column_ingest_added(
        self,
    ) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.QUARANTINED
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY
        assert self.scene.table().version_id == "2"
        assert result.plan.target == INVENTORY_WITH_QUANTITY

    def test_delivers_the_quarantine_but_no_schema_change(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        self.scene.apply(self.source)

        assert len(self.scene.delivered(EventType.SCHEMA_QUARANTINED)) == 1
        assert self.scene.delivered(EventType.SCHEMA_CHANGED) == []

    def test_approves_and_readmits_nothing(self) -> None:
        self.scene.committer.before_refresh = self.ingest_the_quantity

        result = self.scene.apply(self.source)

        assert result.approved == ()
        assert result.readmits is False
