import re

import pyarrow as pa
import pytest
from crawlio.application.rollback import rollback_change_id
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshError,
    RefreshFileOutcome,
    RefreshLatest,
)
from crawlio.domain.events import EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.schema import Column
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    parquet_bytes,
    table_contract,
)
from .ingest_fixtures import QUANTITY_FILE
from .refresh_fixtures import (
    INVENTORY_WITH_WEIGHT,
    WEIGHT_ARROW,
    WEIGHT_FILE,
    CountingCatalog,
    OwnershipTakenCatalog,
    RefreshScene,
    VanishingCatalog,
    outcomes_of,
)
from .rollback_fixtures import build_service

BLOCKED = RefreshFileOutcome.BLOCKED
MERGED = RefreshFileOutcome.MERGED

ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
WEIGHT_AND_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": [1.5, 2.5], "quantity": [5, 6]},
    WEIGHT_ARROW.append(pa.field("quantity", pa.int32())),
)
INVENTORY_WITH_QUANTITY_AND_WEIGHT = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("weight", "double"),)
)


def new_scene(*, quantity_in_table: bool) -> RefreshScene:
    return RefreshScene(
        table_contract(evolution=ADDITIVE_STRICT_ON_MISSING),
        schema=INVENTORY_WITH_QUANTITY if quantity_in_table else INVENTORY_SCHEMA,
    )


class TestARollbackRemovesTheBlockingColumnWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=False)
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.scene.ingest(self.quantity)
        [self.added] = self.scene.changes()
        self.source = self.scene.from_files(self.weight)
        self.scene.during_selection(self.roll_back_the_quantity_column)

    def roll_back_the_quantity_column(self) -> None:
        service = build_service(self.scene.lake, [self.scene.contract])
        service.apply(self.scene.ref, self.added.id, "operator-session-7")

    def changes_made_by_the_refresh(self) -> list[str]:
        known = {self.added.id, rollback_change_id(self.added)}

        return [change.id for change in self.scene.changes() if change.id not in known]

    def test_removes_the_column_while_the_files_are_read(self) -> None:
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

        self.scene.plan(self.source)

        assert self.scene.table().schema == INVENTORY_SCHEMA

    def test_adds_the_column_on_the_table_the_rollback_left(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT

    def test_records_the_selected_file_as_the_sample_of_the_change(self) -> None:
        self.scene.apply(self.source)

        [change_id] = self.changes_made_by_the_refresh()
        [change] = [change for change in self.scene.changes() if change.id == change_id]
        assert change.sample_object == self.weight

    def test_delivers_the_schema_change_of_the_added_column(self) -> None:
        self.scene.apply(self.source)

        assert len(self.scene.delivered(EventType.SCHEMA_CHANGED)) == 1

    def test_adds_the_column_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        result = self.scene.apply(RefreshLatest(1))

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT


class TestARivalWriteRemovesTheBlockingColumnWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=True)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.weight)
        self.scene.during_selection(self.drop_the_quantity_column)

    def drop_the_quantity_column(self) -> None:
        self.scene.lake.catalog.update_schema(self.scene.table(), INVENTORY_SCHEMA)

    def test_adds_the_column_on_the_table_the_rival_left(self) -> None:
        result = self.scene.apply(self.source)

        assert result.decision is CommitDecision.EVOLVED
        assert outcomes_of(result.plan) == [MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT

    def test_commits_the_change_once(self) -> None:
        self.scene.apply(self.source)

        assert len(self.scene.committer.refresh_calls) == 1

    def test_adds_the_column_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        result = self.scene.apply(RefreshLatest(1))

        assert outcomes_of(result.plan) == [MERGED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT

    def test_still_blocks_the_file_when_no_rival_removed_the_column(self) -> None:
        self.scene.during_selection(lambda: None)

        with pytest.raises(RefreshError, match="no file can be merged"):
            self.scene.apply(self.source)

        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY


class TestARivalWriteMakesTheFileBlockedWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=False)
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.weight)
        self.scene.during_selection(lambda: self.scene.ingest(self.quantity))

    def test_refuses_because_no_file_can_be_merged_on_the_fresh_table(self) -> None:
        with pytest.raises(RefreshError, match="no file can be merged"):
            self.scene.apply(self.source)

    def test_leaves_the_table_as_the_rival_wrote_it(self) -> None:
        with pytest.raises(RefreshError):
            self.scene.apply(self.source)

        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_attempts_no_commit_and_delivers_nothing(self) -> None:
        with pytest.raises(RefreshError):
            self.scene.apply(self.source)

        assert self.scene.committer.refresh_calls == []
        assert self.scene.sink.attempts == []

    def test_refuses_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        with pytest.raises(RefreshError, match="no file can be merged"):
            self.scene.apply(RefreshLatest(1))

        assert self.scene.committer.refresh_calls == []


class TestARivalWriteMakesOneOfTwoFilesBlockedWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=False)
        self.quantity = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.carrying = self.scene.put(
            "weight-and-quantity.parquet", WEIGHT_AND_QUANTITY_FILE
        )
        self.lacking = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.scene.during_selection(lambda: self.scene.ingest(self.quantity))

    def test_merges_the_file_that_has_the_new_column_and_blocks_the_other(self) -> None:
        result = self.scene.apply(self.scene.from_files(self.carrying, self.lacking))

        assert outcomes_of(result.plan) == [MERGED, BLOCKED]
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY_AND_WEIGHT


class TestAPlanReadsTheTableOnce:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=True)
        self.counting = CountingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.counting)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.weight)

    def test_reads_the_catalog_once(self) -> None:
        self.scene.plan(self.source)

        assert self.counting.reads == 1

    def test_reads_the_catalog_once_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        self.scene.plan(RefreshLatest(1))

        assert self.counting.reads == 1

    def test_judges_the_files_against_the_table_it_read_before_selection(
        self,
    ) -> None:
        self.scene.during_selection(
            lambda: self.scene.lake.catalog.update_schema(
                self.scene.table(), INVENTORY_SCHEMA
            )
        )

        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [BLOCKED]
        assert self.scene.table().schema == INVENTORY_SCHEMA


class TestATableVanishesWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=False)
        self.vanishing = VanishingCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.vanishing)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.weight)
        self.refusal = (
            f"{re.escape(self.scene.ref.qualified_name)} does not exist in the catalog"
        )
        self.scene.during_selection(self.vanishing.vanish)

    def test_refuses_with_the_message_for_a_missing_table(self) -> None:
        with pytest.raises(RefreshError, match=self.refusal):
            self.scene.apply(self.source)

    def test_attempts_no_commit_and_delivers_nothing(self) -> None:
        with pytest.raises(RefreshError):
            self.scene.apply(self.source)

        assert self.scene.committer.refresh_calls == []
        assert self.scene.sink.attempts == []

    def test_refuses_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        with pytest.raises(RefreshError, match=self.refusal):
            self.scene.apply(RefreshLatest(1))

    def test_plans_against_the_table_it_read_before_selection(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED]
        assert plan.target == INVENTORY_WITH_WEIGHT


class TestOwnershipIsTakenWhileTheFilesAreRead:
    def setup_method(self) -> None:
        self.scene = new_scene(quantity_in_table=False)
        self.taken = OwnershipTakenCatalog(self.scene.lake.catalog)
        self.scene.use_catalog(self.taken)
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.source = self.scene.from_files(self.weight)
        self.refusal = (
            f"{re.escape(self.scene.ref.qualified_name)} is not owned by "
            f"{re.escape(self.scene.contract.deployment)}"
        )
        self.scene.during_selection(self.taken.take_over)

    def test_refuses_with_the_message_for_a_table_the_deployment_does_not_own(
        self,
    ) -> None:
        with pytest.raises(RefreshError, match=self.refusal):
            self.scene.apply(self.source)

    def test_leaves_the_table_unchanged_and_attempts_no_commit(self) -> None:
        before = self.scene.table()

        with pytest.raises(RefreshError):
            self.scene.apply(self.source)

        assert self.scene.table() == before
        assert self.scene.committer.refresh_calls == []
        assert self.scene.sink.attempts == []

    def test_refuses_for_the_latest_selection(self) -> None:
        self.scene.seed_receipt(self.weight, ReceiptStatus.COMMITTED)

        with pytest.raises(RefreshError, match=self.refusal):
            self.scene.apply(RefreshLatest(1))

    def test_plans_against_the_table_it_read_before_selection(self) -> None:
        plan = self.scene.plan(self.source)

        assert outcomes_of(plan) == [MERGED]
        assert plan.target == INVENTORY_WITH_WEIGHT
