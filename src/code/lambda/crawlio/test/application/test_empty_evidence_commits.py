from datetime import timedelta

import pytest
from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.application.explain import Explainer
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import SchemaQuarantined
from crawlio.domain.evolution import (
    EvolutionDecision,
    EvolutionOutcome,
    EvolutionPolicy,
    SchemaEvolver,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.storage_formats import StorageFormats
from crawlio.ports.catalog import Catalog, CatalogConflict

from .application_fixtures import (
    ADDITIVE,
    DEPLOYMENT,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    Lake,
)
from .empty_evidence_fixtures import (
    EMPTY_EVIDENCE,
    INSPECTORS,
    NO_COLUMNS,
    OTHER_REGION_VALUES,
    POLICIES,
    QUANTITY_FILE,
    QUANTITY_WITH_REGION,
    REGION_COLUMN_ONLY,
    Scene,
    region_contract,
)
from .schema_committer_fixtures import DelegatingCatalog

LATER = timedelta(minutes=5)
ORDERED_EVIDENCE = [
    pytest.param(
        (REGION_COLUMN_ONLY, NO_COLUMNS), id="partition-column-then-no-columns"
    ),
    pytest.param(
        (NO_COLUMNS, REGION_COLUMN_ONLY), id="no-columns-then-partition-column"
    ),
]
TABLE_PRESENCE = [
    pytest.param(True, id="table-exists"),
    pytest.param(False, id="table-missing"),
]


class NothingProjected(StorageFormats):
    def table_schema(self, contract: TableContract, observed: Schema) -> Schema:
        return Schema(())


class VanishingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.is_hidden = False
        self.vanishes_on_update = False

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if self.is_hidden:
            return None

        return super().get_table(ref)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if not self.vanishes_on_update:
            super().update_schema(table, schema, change_id=change_id)
            return
        self.vanishes_on_update = False
        self.is_hidden = True
        raise CatalogConflict(table.ref)


def scene_over_vanishing_catalog(
    policy: EvolutionPolicy,
) -> tuple[Scene, VanishingCatalog]:
    scene = Scene(policy)
    catalog = VanishingCatalog(scene.lake.catalog)
    owned = OwnedCatalog(catalog, DEPLOYMENT)
    scene.tables = TableCache(owned)
    scene.committer = SchemaCommitter(
        owned, scene.tables, scene.lake.state, scene.lake.archive, scene.lake.clock
    )

    return scene, catalog


class TestEvolutionDeciderProjection:
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_projects_empty_evidence_to_no_columns(self, observed: Schema) -> None:
        contract = region_contract(MANUAL)

        assert EvolutionDecider().project(contract, observed) == NO_COLUMNS

    def test_drops_only_the_partition_columns(self) -> None:
        contract = region_contract(MANUAL)

        projected = EvolutionDecider().project(contract, QUANTITY_WITH_REGION)

        assert projected == INVENTORY_WITH_QUANTITY

    def test_projects_with_the_injected_storage_formats(self) -> None:
        contract = region_contract(MANUAL)

        projected = EvolutionDecider(NothingProjected()).project(
            contract, INVENTORY_WITH_QUANTITY
        )

        assert projected == NO_COLUMNS


class TestEvolutionDeciderOfEmptyEvidence:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_leaves_an_existing_table_unchanged_without_any_change(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract)
        decider = EvolutionDecider()

        decision = decider.decide(contract, table, decider.project(contract, observed))

        assert decision == EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_quarantines_a_missing_table_without_a_target(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        contract = region_contract(policy)
        decider = EvolutionDecider()

        decision = decider.decide(contract, None, decider.project(contract, observed))

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)


class TestEvolutionDeciderOfProjectedEvidence:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("has_table", TABLE_PRESENCE)
    def test_decides_like_the_schema_evolver_on_the_projected_evidence(
        self, policy: EvolutionPolicy, has_table: bool
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract) if has_table else None
        evolver = SchemaEvolver(contract.evolution, contract.file_format)
        expected = evolver.decide(
            None if table is None else table.schema,
            INVENTORY_WITH_QUANTITY,
            contract.comparator(),
        )
        decider = EvolutionDecider()

        decision = decider.decide(
            contract, table, decider.project(contract, QUANTITY_WITH_REGION)
        )

        assert decision == expected

    @pytest.mark.parametrize("policy", POLICIES)
    def test_does_not_project_the_evidence_it_is_given(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract)
        evolver = SchemaEvolver(contract.evolution, contract.file_format)
        expected = evolver.decide(
            table.schema, QUANTITY_WITH_REGION, contract.comparator()
        )

        decision = EvolutionDecider().decide(contract, table, QUANTITY_WITH_REGION)

        assert decision == expected


class TestInjectedProjection:
    def test_commits_on_the_projection_of_the_injected_storage_formats(self) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table()
        sample = scene.put("part-0.parquet", QUANTITY_FILE)
        committer = SchemaCommitter(
            scene.lake.owned,
            scene.tables,
            scene.lake.state,
            scene.lake.archive,
            scene.lake.clock,
            storage_formats=NothingProjected(),
        )

        result = committer.commit(scene.contract, INVENTORY_WITH_QUANTITY, sample)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.changes() == []

    def test_explains_on_the_projection_of_the_injected_storage_formats(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()
        sample = scene.put("part-0.parquet", QUANTITY_FILE)
        explainer = Explainer(
            scene.lake.registry(scene.contract),
            scene.lake.objects,
            INSPECTORS,
            scene.lake.owned,
            NothingProjected(),
        )

        explanation = explainer.explain(sample.key)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.observed == INVENTORY_WITH_QUANTITY
        assert explanation.applied == ()


class TestEmptyEvidenceAcrossCommits:
    def test_reports_the_evolved_table_when_empty_evidence_follows_an_evolution(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table()
        sample = scene.put("part-0.parquet")
        scene.commit(NO_COLUMNS, sample)
        scene.commit(INVENTORY_WITH_QUANTITY, sample)
        evolved = scene.table()

        result = scene.commit(NO_COLUMNS, sample)

        assert evolved is not None
        assert evolved.schema == INVENTORY_WITH_QUANTITY
        assert evolved != before
        assert result == SchemaCommit(CommitDecision.UNCHANGED, evolved)

    @pytest.mark.parametrize("evidence", ORDERED_EVIDENCE)
    def test_leaves_the_table_unchanged_for_each_kind_of_empty_evidence_in_turn(
        self, evidence: tuple[Schema, Schema]
    ) -> None:
        scene = Scene(MANUAL)
        before = scene.create_table()
        sample = scene.put("part-0.parquet")

        results = [scene.commit(observed, sample) for observed in evidence]

        assert results == [SchemaCommit(CommitDecision.UNCHANGED, before)] * 2
        assert scene.changes() == []

    @pytest.mark.parametrize("evidence", ORDERED_EVIDENCE)
    def test_announces_each_sample_when_the_empty_evidence_differs_in_kind(
        self, evidence: tuple[Schema, Schema]
    ) -> None:
        scene = Scene(MANUAL)
        first_sample = scene.put("part-0.parquet")
        second_sample = scene.put("part-1.parquet", values=OTHER_REGION_VALUES)
        first_observed, second_observed = evidence

        first = scene.commit(first_observed, first_sample)
        second = scene.commit(second_observed, second_sample)

        assert first.events == (scene.announcement_for(first_sample),)
        assert second.events == (scene.announcement_for(second_sample),)
        assert first.events[0].event_id != second.events[0].event_id


class TestAnnouncementIdentityOverTime:
    @pytest.mark.parametrize("observed", EMPTY_EVIDENCE)
    def test_repeats_the_event_id_when_a_sample_is_announced_again_later(
        self, observed: Schema
    ) -> None:
        scene = Scene(MANUAL)
        sample = scene.put("part-0.parquet")
        first = scene.commit(observed, sample)
        scene.lake.clock.advance(LATER)

        second = scene.commit(observed, sample)

        repeated = SchemaQuarantined.table_missing(scene.ref, sample, NOW + LATER)
        assert second == SchemaCommit(CommitDecision.TABLE_MISSING, None, (repeated,))
        assert second.events[0].event_id == first.events[0].event_id


class TestVanishingTable:
    def test_announces_a_table_that_vanished_after_empty_evidence_found_it_unchanged(
        self,
    ) -> None:
        scene, catalog = scene_over_vanishing_catalog(MANUAL)
        before = scene.create_table()
        scene.commit(NO_COLUMNS, scene.put("part-0.parquet"))
        catalog.is_hidden = True
        scene.tables.clear()
        later_sample = scene.put("part-1.parquet", values=OTHER_REGION_VALUES)

        result = scene.commit(NO_COLUMNS, later_sample)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(later_sample),)
        )
        assert scene.table() == before
        assert scene.changes() == []

    def test_decides_afresh_when_a_table_that_vanished_during_a_retry_reappears(
        self,
    ) -> None:
        scene, catalog = scene_over_vanishing_catalog(ADDITIVE)
        scene.create_table()
        first_sample = scene.put("part-0.parquet")
        catalog.vanishes_on_update = True
        vanished = scene.commit(INVENTORY_WITH_QUANTITY, first_sample)
        catalog.is_hidden = False
        scene.tables.clear()
        second_sample = scene.put("part-1.parquet", values=OTHER_REGION_VALUES)

        reappeared = scene.commit(INVENTORY_WITH_QUANTITY, second_sample)

        assert vanished == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(first_sample),)
        )
        assert reappeared.decision is CommitDecision.EVOLVED
        assert scene.announcement_for(first_sample) not in reappeared.events
        assert scene.announcement_for(second_sample) not in reappeared.events
        table = scene.table()
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
