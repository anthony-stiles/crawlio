import pytest
from crawlio.application.explain import Explanation
from crawlio.application.schema_committer import CommitDecision
from crawlio.config.registry import ResolutionKind
from crawlio.domain.counts import RecordCount
from crawlio.domain.evolution import EvolutionOutcome, EvolutionPolicy

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    parquet_bytes,
)
from .empty_evidence_fixtures import (
    ID_ONLY_FILE,
    INVENTORY_FILE,
    INVENTORY_WITH_REGION,
    INVENTORY_WITH_REGION_FILE,
    NO_COLUMNS,
    POLICIES,
    QUANTITY_ADDED,
    QUANTITY_FILE,
    QUANTITY_WITH_REGION_FILE,
    REGION_COLUMN_ONLY,
    REGION_ONLY_FILE,
    REGION_ONLY_ROWS,
    REGION_VALUES,
    Scene,
)

OUTCOME_ACTED_ON = {
    CommitDecision.CREATED: EvolutionOutcome.CREATE,
    CommitDecision.EVOLVED: EvolutionOutcome.EVOLVE,
    CommitDecision.QUARANTINED: EvolutionOutcome.QUARANTINE,
    CommitDecision.TABLE_MISSING: EvolutionOutcome.QUARANTINE,
    CommitDecision.PROPOSED: EvolutionOutcome.UNCHANGED,
    CommitDecision.UNCHANGED: EvolutionOutcome.UNCHANGED,
}
FILES = [
    pytest.param(REGION_ONLY_FILE, id="partition-column-only"),
    pytest.param(ID_ONLY_FILE, id="data-column-subset"),
    pytest.param(INVENTORY_FILE, id="matching-columns"),
    pytest.param(INVENTORY_WITH_REGION_FILE, id="matching-columns-and-partition"),
    pytest.param(QUANTITY_FILE, id="added-column"),
    pytest.param(QUANTITY_WITH_REGION_FILE, id="added-column-and-partition"),
]
TABLE_STATES = [
    pytest.param(True, id="table-exists"),
    pytest.param(False, id="table-missing"),
]
OUTCOME_BY_TABLE_STATE = [
    pytest.param(True, EvolutionOutcome.UNCHANGED, id="table-exists"),
    pytest.param(False, EvolutionOutcome.QUARANTINE, id="table-missing"),
]
ZERO_COLUMN_FILE = parquet_bytes({})
FOREIGN_DEPLOYMENT = "other-prod"


def change_lines_of(explanation: Explanation) -> list[str]:
    return [
        line for line in explanation.lines() if line.startswith(("+", "~", "!", "-"))
    ]


class TestExplainOfEmptyEvidence:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_explains_an_unchanged_table_without_any_change_lines(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)
        scene.create_table()
        sample = scene.put("part-0.parquet", REGION_ONLY_FILE)

        explanation = scene.explain(sample)

        assert explanation == Explanation(
            key=sample.key,
            resolution=ResolutionKind.LOCATED,
            table=scene.ref,
            partition=REGION_VALUES,
            observed=REGION_COLUMN_ONLY,
            record_count=RecordCount.exact(REGION_ONLY_ROWS),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=REGION_COLUMN_ONLY.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )
        assert change_lines_of(explanation) == []

    @pytest.mark.parametrize("policy", POLICIES)
    def test_explains_a_quarantine_for_a_missing_table_even_when_bootstrapping(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)
        sample = scene.put("part-0.parquet", REGION_ONLY_FILE)

        explanation = scene.explain(sample)

        assert explanation == Explanation(
            key=sample.key,
            resolution=ResolutionKind.LOCATED,
            table=scene.ref,
            partition=REGION_VALUES,
            observed=REGION_COLUMN_ONLY,
            record_count=RecordCount.exact(REGION_ONLY_ROWS),
            observed_fingerprint=REGION_COLUMN_ONLY.fingerprint(),
            decision=EvolutionOutcome.QUARANTINE,
        )
        assert change_lines_of(explanation) == []


class TestExplainOfAFileWithoutColumns:
    @pytest.mark.parametrize(("table_exists", "outcome"), OUTCOME_BY_TABLE_STATE)
    def test_explains_the_empty_observation_without_rendering_an_empty_struct(
        self, table_exists: bool, outcome: EvolutionOutcome
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        if table_exists:
            scene.create_table()
        sample = scene.put("part-0.parquet", ZERO_COLUMN_FILE)

        explanation = scene.explain(sample)

        assert explanation.observed == NO_COLUMNS
        assert explanation.observed_fingerprint == NO_COLUMNS.fingerprint()
        assert explanation.record_count == RecordCount.exact(0)
        assert explanation.decision is outcome
        assert change_lines_of(explanation) == []
        assert not any("struct<>" in line for line in explanation.lines())

    def test_explains_an_unchanged_decision_for_a_table_of_another_deployment(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        scene.create_table(owner=FOREIGN_DEPLOYMENT)
        sample = scene.put("part-0.parquet", REGION_ONLY_FILE)

        explanation = scene.explain(sample)
        commit = scene.commit(scene.inspect(sample), sample)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.owned is False
        assert "owned: no" in explanation.lines()
        assert commit.decision is CommitDecision.NOT_OWNED


class TestExplainOfProjectedEvidence:
    def test_explains_no_change_when_the_only_extra_column_is_a_partition_column(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()
        sample = scene.put("part-0.parquet", INVENTORY_WITH_REGION_FILE)

        explanation = scene.explain(sample)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.applied == ()
        assert explanation.observed == INVENTORY_WITH_REGION
        assert explanation.observed_fingerprint == INVENTORY_WITH_REGION.fingerprint()
        assert change_lines_of(explanation) == []

    def test_explains_only_the_data_column_changes_next_to_a_partition_column(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()
        sample = scene.put("part-0.parquet", QUANTITY_WITH_REGION_FILE)

        explanation = scene.explain(sample)

        assert explanation.decision is EvolutionOutcome.EVOLVE
        assert explanation.applied == (QUANTITY_ADDED,)
        assert explanation.proposed == ()
        assert explanation.blocking == ()
        assert explanation.ignored == ()


class TestExplainAgreesWithTheCommitter:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("data", FILES)
    @pytest.mark.parametrize("table_exists", TABLE_STATES)
    def test_explains_the_outcome_the_committer_acts_on(
        self, policy: EvolutionPolicy, data: bytes, table_exists: bool
    ) -> None:
        scene = Scene(policy)
        if table_exists:
            scene.create_table()
        sample = scene.put("part-0.parquet", data)

        explanation = scene.explain(sample)
        commit = scene.commit(scene.inspect(sample), sample)

        assert explanation.decision is OUTCOME_ACTED_ON[commit.decision]
