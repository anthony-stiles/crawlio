import pytest
from crawlio.application.explain import Explanation
from crawlio.application.schema_committer import CommitDecision
from crawlio.config.registry import ResolutionKind
from crawlio.domain.counts import RecordCount
from crawlio.domain.evolution import EvolutionOutcome, EvolutionPolicy
from crawlio.domain.schema import Schema

from .application_fixtures import ADDITIVE, INVENTORY_SCHEMA, MANUAL
from .typed_evidence_fixtures import (
    ALL_VOID,
    DETAIL_CHANGES_APPLIED,
    DETAIL_ONLY_SCHEMA,
    DETAIL_WITH_VOID,
    INVENTORY_WITH_QUANTITY_AND_VOID,
    POLICIES,
    PROJECTED_TYPED_EMPTY_EVIDENCE,
    QUANTITY_ADDED,
    REGION_VALUES,
    SAMPLE_ROWS,
    VOID_AGAINST_A_MISSING_TABLE,
    VOID_MATCHING_THE_TABLE,
    VOID_MATCHING_THE_TABLE_CHANGES,
    VOID_NAMED_LIKE_CATALOG_COLUMNS,
    VOID_NEXT_TO_A_PARTITION_COLUMN,
    VOID_OF_EVERY_KIND,
    Scene,
    change_lines_of,
)

OUTCOME_ACTED_ON = {
    CommitDecision.CREATED: EvolutionOutcome.CREATE,
    CommitDecision.EVOLVED: EvolutionOutcome.EVOLVE,
    CommitDecision.QUARANTINED: EvolutionOutcome.QUARANTINE,
    CommitDecision.TABLE_MISSING: EvolutionOutcome.QUARANTINE,
    CommitDecision.PROPOSED: EvolutionOutcome.UNCHANGED,
    CommitDecision.UNCHANGED: EvolutionOutcome.UNCHANGED,
}
AGREEMENT_OBSERVATIONS = [
    pytest.param(ALL_VOID, id="void-columns"),
    pytest.param(VOID_NAMED_LIKE_CATALOG_COLUMNS, id="void-named-like-catalog-columns"),
    pytest.param(VOID_OF_EVERY_KIND, id="void-of-every-kind"),
    pytest.param(VOID_NEXT_TO_A_PARTITION_COLUMN, id="void-next-to-partition-column"),
    pytest.param(INVENTORY_WITH_QUANTITY_AND_VOID, id="typed-columns-next-to-void"),
]
TABLE_STATES = [
    pytest.param(True, id="table-exists"),
    pytest.param(False, id="table-missing"),
]


class TestExplainOfEvidenceWithoutTypedColumns:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", PROJECTED_TYPED_EMPTY_EVIDENCE)
    def test_explains_an_unchanged_table_without_any_change_lines(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        scene.create_table()

        explanation = scene.explain(observed)

        assert explanation == Explanation(
            key=scene.sample.key,
            resolution=ResolutionKind.LOCATED,
            table=scene.ref,
            partition=REGION_VALUES,
            observed=observed,
            record_count=RecordCount.exact(SAMPLE_ROWS),
            catalog_fingerprint=INVENTORY_SCHEMA.fingerprint(),
            observed_fingerprint=observed.fingerprint(),
            decision=EvolutionOutcome.UNCHANGED,
            owned=True,
        )
        assert change_lines_of(explanation) == []

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", VOID_MATCHING_THE_TABLE)
    def test_explains_a_quarantine_naming_the_void_columns_that_match_the_table(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        scene.create_table()

        explanation = scene.explain(observed)

        assert explanation.decision is EvolutionOutcome.QUARANTINE
        assert explanation.blocking == VOID_MATCHING_THE_TABLE_CHANGES
        assert explanation.applied == ()
        assert explanation.proposed == ()
        assert explanation.ignored == ()
        assert change_lines_of(explanation) == [
            f"! blocking: {change.describe()}"
            for change in VOID_MATCHING_THE_TABLE_CHANGES
        ]

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", VOID_AGAINST_A_MISSING_TABLE)
    def test_explains_a_quarantine_for_a_missing_table_even_when_bootstrapping(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)

        explanation = scene.explain(observed)

        assert explanation == Explanation(
            key=scene.sample.key,
            resolution=ResolutionKind.LOCATED,
            table=scene.ref,
            partition=REGION_VALUES,
            observed=observed,
            record_count=RecordCount.exact(SAMPLE_ROWS),
            observed_fingerprint=observed.fingerprint(),
            decision=EvolutionOutcome.QUARANTINE,
        )
        assert change_lines_of(explanation) == []


class TestExplainOfEvidenceWithTypedColumns:
    def test_renders_the_void_columns_it_observed_and_applies_only_the_typed_one(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()

        explanation = scene.explain(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert explanation.decision is EvolutionOutcome.EVOLVE
        assert explanation.observed == INVENTORY_WITH_QUANTITY_AND_VOID
        assert (
            explanation.observed_fingerprint
            == INVENTORY_WITH_QUANTITY_AND_VOID.fingerprint()
        )
        assert explanation.applied == (QUANTITY_ADDED,)
        assert explanation.proposed == ()
        assert explanation.blocking == ()
        assert explanation.ignored == ()
        assert (
            "observed: id bigint, note void, name string, quantity int, memo void"
            in explanation.lines()
        )
        assert change_lines_of(explanation) == [
            "+ applied: column_added quantity (- -> int)"
        ]

    def test_proposes_only_the_typed_column_when_the_preset_asks_for_proposals(
        self,
    ) -> None:
        scene = Scene(MANUAL)
        scene.create_table()

        explanation = scene.explain(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.applied == ()
        assert explanation.proposed == (QUANTITY_ADDED,)
        assert change_lines_of(explanation) == [
            "~ proposed: column_added quantity (- -> int)"
        ]

    def test_applies_only_the_typed_parts_of_nested_columns(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(DETAIL_ONLY_SCHEMA)

        explanation = scene.explain(DETAIL_WITH_VOID)

        assert explanation.decision is EvolutionOutcome.EVOLVE
        assert explanation.observed == DETAIL_WITH_VOID
        assert explanation.applied == DETAIL_CHANGES_APPLIED
        assert not any("void" in line for line in change_lines_of(explanation))
        assert any("void" in line for line in explanation.lines())


class TestExplainAgreesWithTheCommitter:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", AGREEMENT_OBSERVATIONS)
    @pytest.mark.parametrize("table_exists", TABLE_STATES)
    def test_explains_the_outcome_the_committer_acts_on(
        self, policy: EvolutionPolicy, observed: Schema, table_exists: bool
    ) -> None:
        scene = Scene(policy)
        if table_exists:
            scene.create_table()

        explanation = scene.explain(observed)
        commit = scene.commit(observed)

        assert explanation.decision is OUTCOME_ACTED_ON[commit.decision]
