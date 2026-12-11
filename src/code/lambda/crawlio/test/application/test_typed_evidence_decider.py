import pytest
from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.domain.evolution import (
    EvolutionDecision,
    EvolutionOutcome,
    EvolutionPolicy,
    SchemaEvolver,
)
from crawlio.domain.schema import Column, Schema

from .application_fixtures import INVENTORY_SCHEMA, Lake, resolved_changes
from .typed_evidence_fixtures import (
    INVENTORY_WITH_QUANTITY_AND_VOID,
    POLICIES,
    TYPED_EMPTY_EVIDENCE,
    VOID_MATCHING_THE_TABLE,
    VOID_MATCHING_THE_TABLE_CHANGES,
    region_contract,
    void_column,
)

TABLE_PRESENCE = [
    pytest.param(True, id="table-exists"),
    pytest.param(False, id="table-missing"),
]
EVIDENCE_OF_A_MISSING_TABLE = [*TYPED_EMPTY_EVIDENCE, *VOID_MATCHING_THE_TABLE]
NOTE_AS_TEXT = INVENTORY_SCHEMA.with_columns((Column.of("note", "string"),))
NOTE_AS_VOID = Schema(
    (Column.of("id", "bigint"), Column.of("name", "string"), void_column("note"))
)


class TestEvidenceWithoutTypedColumns:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("evidence", TYPED_EMPTY_EVIDENCE)
    def test_leaves_an_existing_table_unchanged_without_any_change(
        self, policy: EvolutionPolicy, evidence: Schema
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract)

        decision = EvolutionDecider().decide(contract, table, evidence)

        assert decision == EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("evidence", VOID_MATCHING_THE_TABLE)
    def test_quarantines_void_columns_that_match_the_table_for_unknown_readers(
        self, policy: EvolutionPolicy, evidence: Schema
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract)

        decision = EvolutionDecider().decide(contract, table, evidence)

        assert decision == EvolutionDecision(
            EvolutionOutcome.QUARANTINE,
            table.schema,
            blocking=VOID_MATCHING_THE_TABLE_CHANGES,
            resolved=resolved_changes(contract, VOID_MATCHING_THE_TABLE_CHANGES),
        )

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("evidence", EVIDENCE_OF_A_MISSING_TABLE)
    def test_quarantines_a_missing_table_without_a_target(
        self, policy: EvolutionPolicy, evidence: Schema
    ) -> None:
        contract = region_contract(policy)

        decision = EvolutionDecider().decide(contract, None, evidence)

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)


class TestEvidenceWithTypedColumns:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("has_table", TABLE_PRESENCE)
    def test_decides_like_the_schema_evolver_on_the_raw_evidence(
        self, policy: EvolutionPolicy, has_table: bool
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract) if has_table else None
        evolver = SchemaEvolver(contract.evolution, contract.file_format)
        expected = evolver.decide(
            None if table is None else table.schema,
            INVENTORY_WITH_QUANTITY_AND_VOID,
            contract.comparator(),
        )

        decision = EvolutionDecider().decide(
            contract, table, INVENTORY_WITH_QUANTITY_AND_VOID
        )

        assert decision == expected

    @pytest.mark.parametrize("policy", POLICIES)
    def test_hands_a_void_column_of_a_typed_catalog_column_to_the_evolver(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        table = Lake.create().create_table(contract, NOTE_AS_TEXT)
        evolver = SchemaEvolver(contract.evolution, contract.file_format)
        comparator = contract.comparator()

        decision = EvolutionDecider().decide(contract, table, NOTE_AS_VOID)

        assert decision == evolver.decide(table.schema, NOTE_AS_VOID, comparator)
        assert decision != evolver.decide(
            table.schema, NOTE_AS_VOID.typed(), comparator
        )
