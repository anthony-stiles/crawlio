import pyarrow as pa
import pytest
from crawlio.application.schema_refresh import RefreshFileOutcome
from crawlio.domain.events import EventType
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.schema import Column

from .application_fixtures import parquet_bytes, table_contract
from .refresh_fixtures import (
    INVENTORY_WITH_WEIGHT,
    WEIGHT_ARROW,
    WEIGHT_FILE,
    RefreshScene,
    outcomes_of,
)
from .schema_committer_fixtures import CrashingCatalog, SimulatedCrash

BLOCKED = RefreshFileOutcome.BLOCKED
UNCHANGED = RefreshFileOutcome.UNCHANGED

ADDITIVE_STRICT_ON_MISSING = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
WEIGHT_AND_QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "weight": [1.5, 2.5], "quantity": [5, 6]},
    WEIGHT_ARROW.append(pa.field("quantity", pa.int32())),
)
INVENTORY_WITH_WEIGHT_AND_QUANTITY = INVENTORY_WITH_WEIGHT.with_columns(
    (Column.of("quantity", "int"),)
)


class TestARefreshWhoseCommitReadsTheTableAfterAnotherWriterMovedIt:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=ADDITIVE_STRICT_ON_MISSING))
        self.weight = self.scene.put("weight.parquet", WEIGHT_FILE)
        self.weight_and_quantity = self.scene.put(
            "weight-and-quantity.parquet", WEIGHT_AND_QUANTITY_FILE
        )
        self.source = self.scene.from_files(self.weight)

    def strand_a_refresh_that_wrote_the_weight_column(self) -> None:
        self.scene.use_catalog(
            CrashingCatalog(self.scene.lake.catalog, writes_before_crashing=True)
        )
        with pytest.raises(SimulatedCrash):
            self.scene.apply(self.source)
        self.scene.use_catalog(self.scene.catalog)

    def let_ingest_add_quantity_before_the_commit(self) -> None:
        self.scene.committer.before_refresh = lambda: self.scene.ingest(
            self.weight_and_quantity
        )

    def test_blocks_the_file_that_lacks_the_new_column_after_a_replay_cached_the_table(
        self,
    ) -> None:
        self.strand_a_refresh_that_wrote_the_weight_column()
        self.let_ingest_add_quantity_before_the_commit()

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [BLOCKED]
        assert self.scene.table().schema == INVENTORY_WITH_WEIGHT_AND_QUANTITY

    def test_replays_the_stranded_refresh_once_before_it_judges_the_file(self) -> None:
        self.strand_a_refresh_that_wrote_the_weight_column()
        self.let_ingest_add_quantity_before_the_commit()

        self.scene.apply(self.source)

        assert len(self.scene.attempted_ids(EventType.SCHEMA_CHANGED)) == 1

    def test_blocks_the_file_that_lacks_the_new_column_when_nothing_was_replayed(
        self,
    ) -> None:
        self.scene.ingest(self.weight)
        self.let_ingest_add_quantity_before_the_commit()

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [BLOCKED]

    def test_reports_the_file_unchanged_when_the_table_did_not_move(self) -> None:
        self.strand_a_refresh_that_wrote_the_weight_column()

        result = self.scene.apply(self.source)

        assert outcomes_of(result.plan) == [UNCHANGED]
