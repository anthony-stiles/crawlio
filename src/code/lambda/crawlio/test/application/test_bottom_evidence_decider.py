from time import perf_counter

import pytest
from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionDecision,
    EvolutionOutcome,
    EvolutionPolicy,
    SchemaChange,
)
from crawlio.domain.hive_types import NULL_TYPE
from crawlio.domain.schema import Schema
from crawlio.formats.arrow_footer import ArrowTypeMapper

from .application_fixtures import MANUAL, Lake, resolved_changes
from .bottom_evidence_fixtures import (
    ARRAY_ELEMENT,
    BOTTOM_CASES,
    DEEP_CHAIN,
    MAP_VALUE,
    MISSING_QUARANTINED,
    NO_MATCH_CASES,
    NULL_BACKED_EXTENSION,
    PARTIAL_CASES,
    POLICIES,
    SCALAR,
    STRUCT_FIELDS,
    UNKNOWN_READER_POLICIES,
    BottomCase,
    NoMatchCase,
    PartialCase,
    arrow_schema_of,
    narrower,
)
from .typed_evidence_fixtures import (
    BIGINT,
    STRING,
    region_contract,
    schema_of,
    struct_of,
)

QUARANTINING_POLICIES = [
    *UNKNOWN_READER_POLICIES,
    pytest.param(MISSING_QUARANTINED, id="missing-quarantined"),
]
EXTENSION_CASES = [
    pytest.param(SCALAR, id="scalar"),
    pytest.param(ARRAY_ELEMENT, id="array-element"),
    pytest.param(STRUCT_FIELDS, id="struct-fields"),
    pytest.param(MAP_VALUE, id="map-value"),
    pytest.param(DEEP_CHAIN, id="deep-chain"),
]
SHAPE_MISMATCH_TABLE = schema_of(anchor=STRING, id=BIGINT, detail=STRING)
SHAPE_MISMATCH_BOTTOMS = schema_of(id=NULL_TYPE, detail=struct_of(a=NULL_TYPE))
CASE_MISMATCH_TABLE = schema_of(anchor=STRING, detail=struct_of(a=STRING))
CASE_MISMATCH_BOTTOMS = schema_of(detail=struct_of(A=NULL_TYPE))
ID_NARROWER = narrower("id", BIGINT)
FIELD_NARROWER = narrower("detail.a", STRING)
WIDE_CATALOG_COLUMNS = 10_000
DECISION_TIME_BUDGET_SECONDS = 0.5
WIDE_CATALOG = schema_of(
    **{f"column_{index}": STRING for index in range(WIDE_CATALOG_COLUMNS)}
)
EVIDENCE_MATCHING_NO_COLUMN = [
    pytest.param(schema_of(), id="zero-columns"),
    pytest.param(schema_of(absent=NULL_TYPE), id="one-bottom-matching-no-column"),
]


def decide(
    contract: TableContract, table: CatalogTable | None, evidence: Schema
) -> EvolutionDecision:
    return EvolutionDecider().decide(contract, table, evidence)


def table_of(contract: TableContract, schema: Schema) -> CatalogTable:
    return Lake.create().create_table(contract, schema)


def extension_evidence_of(case: BottomCase) -> Schema:
    return ArrowTypeMapper().schema_of(
        arrow_schema_of(case.bottoms, NULL_BACKED_EXTENSION)
    )


def quarantine_of(
    contract: TableContract, table: CatalogTable, changes: tuple[SchemaChange, ...]
) -> EvolutionDecision:
    return EvolutionDecision(
        EvolutionOutcome.QUARANTINE,
        table.schema,
        blocking=changes,
        resolved=resolved_changes(contract, changes),
    )


class TestTheNonEmptyTwinOfBottomEvidence:
    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_quarantines_the_bottoms_beside_an_unchanged_typed_column(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms_with_anchor)

        assert decision == quarantine_of(contract, table, case.narrower)


class TestBottomsMatchingTheTable:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_decides_like_the_same_bottoms_beside_an_unchanged_typed_column(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms)

        assert decision == decide(contract, table, case.bottoms_with_anchor)

    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_quarantines_with_exactly_the_narrower_changes_and_keeps_the_table_schema(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms)

        assert decision == quarantine_of(contract, table, case.narrower)


class TestBottomsBesideTableColumnsTheFileLeavesOut:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", PARTIAL_CASES)
    def test_decides_like_the_file_that_repeats_what_it_leaves_out(
        self, policy: EvolutionPolicy, case: PartialCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms)

        assert decision == decide(contract, table, case.completed)

    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    @pytest.mark.parametrize("case", PARTIAL_CASES)
    def test_reports_only_the_changes_of_the_matching_bottoms(
        self, policy: EvolutionPolicy, case: PartialCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms)

        assert decision == quarantine_of(contract, table, case.narrower)

    def test_reports_no_missing_column_even_when_the_policy_blocks_them(self) -> None:
        contract = region_contract(MISSING_QUARANTINED)
        table = table_of(contract, schema_of(anchor=STRING, id=BIGINT, name=STRING))

        decision = decide(contract, table, schema_of(id=NULL_TYPE))

        assert decision.blocking == (ID_NARROWER,)
        assert ChangeKind.COLUMN_MISSING not in {
            resolved.change.kind for resolved in decision.resolved
        }

    def test_reports_no_missing_field_even_when_the_policy_blocks_them(self) -> None:
        contract = region_contract(MISSING_QUARANTINED)
        table = table_of(
            contract, schema_of(anchor=STRING, detail=struct_of(a=STRING, b=STRING))
        )

        decision = decide(contract, table, schema_of(detail=struct_of(a=NULL_TYPE)))

        assert decision.blocking == (FIELD_NARROWER,)
        assert ChangeKind.FIELD_MISSING not in {
            resolved.change.kind for resolved in decision.resolved
        }


class TestBottomsNextToAShapeOrCaseDifference:
    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    def test_reports_only_the_narrower_change_beside_a_shape_mismatch(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, SHAPE_MISMATCH_TABLE)

        decision = decide(contract, table, SHAPE_MISMATCH_BOTTOMS)

        assert decision == quarantine_of(contract, table, (ID_NARROWER,))

    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    def test_matches_a_struct_field_regardless_of_its_case(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, CASE_MISMATCH_TABLE)

        decision = decide(contract, table, CASE_MISMATCH_BOTTOMS)

        assert decision == quarantine_of(contract, table, (FIELD_NARROWER,))


class TestBottomsThatMatchNothing:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", NO_MATCH_CASES)
    def test_leaves_the_table_unchanged_under_every_policy(
        self, policy: EvolutionPolicy, case: NoMatchCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, case.bottoms)

        assert decision == EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)

    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    def test_leaves_the_table_unchanged_beside_a_shape_mismatch_without_a_match(
        self, policy: EvolutionPolicy
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, SHAPE_MISMATCH_TABLE)

        decision = decide(contract, table, schema_of(detail=struct_of(a=NULL_TYPE)))

        assert decision == EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)


class TestBottomsOnAMissingTable:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", BOTTOM_CASES)
    def test_quarantines_without_a_target_and_never_bootstraps(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)

        decision = decide(contract, None, case.bottoms)

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", PARTIAL_CASES)
    def test_quarantines_partial_bottoms_without_a_target(
        self, policy: EvolutionPolicy, case: PartialCase
    ) -> None:
        contract = region_contract(policy)

        decision = decide(contract, None, case.bottoms)

        assert decision == EvolutionDecision(EvolutionOutcome.QUARANTINE, None)


class TestBottomsOfAnExtensionOverTheNullType:
    @pytest.mark.parametrize("case", EXTENSION_CASES)
    def test_maps_to_the_same_evidence_as_plain_null_bottoms(
        self, case: BottomCase
    ) -> None:
        assert extension_evidence_of(case) == case.bottoms

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("case", EXTENSION_CASES)
    def test_decides_like_the_plain_null_bottoms_beside_an_unchanged_typed_column(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, extension_evidence_of(case))

        assert decision == decide(contract, table, case.bottoms_with_anchor)

    @pytest.mark.parametrize("policy", QUARANTINING_POLICIES)
    @pytest.mark.parametrize("case", EXTENSION_CASES)
    def test_quarantines_with_the_narrower_changes(
        self, policy: EvolutionPolicy, case: BottomCase
    ) -> None:
        contract = region_contract(policy)
        table = table_of(contract, case.table)

        decision = decide(contract, table, extension_evidence_of(case))

        assert decision == quarantine_of(contract, table, case.narrower)


class TestDecisionOnAWideCatalog:
    @pytest.mark.parametrize("evidence", EVIDENCE_MATCHING_NO_COLUMN)
    def test_leaves_the_table_unchanged_within_the_time_budget(
        self, evidence: Schema
    ) -> None:
        contract = region_contract(MANUAL)
        table = table_of(contract, WIDE_CATALOG)

        started = perf_counter()
        decision = decide(contract, table, evidence)
        elapsed = perf_counter() - started

        assert decision == EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)
        assert elapsed < DECISION_TIME_BUDGET_SECONDS
