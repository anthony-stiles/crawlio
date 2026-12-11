from dataclasses import replace

import pytest
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.events import (
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    resolved_changes,
)
from .typed_evidence_fixtures import (
    ALL_VOID,
    AUTO,
    BOOTSTRAP_CASES,
    BOOTSTRAP_POLICIES,
    DETAIL_CHANGES_APPLIED,
    DETAIL_ONLY_SCHEMA,
    DETAIL_TYPED,
    DETAIL_WITH_VOID,
    INVENTORY_WITH_QUANTITY_AND_VOID,
    MIXED_OBSERVATION,
    MIXED_TYPED,
    PARTITION_COLUMN_NEXT_TO_VOID,
    POLICIES,
    POLICIES_WITHOUT_BOOTSTRAP,
    PROJECTED_TYPED_EMPTY_EVIDENCE,
    QUANTITY_ADDED,
    VOID_AGAINST_A_MISSING_TABLE,
    VOID_MATCHING_THE_TABLE,
    VOID_MATCHING_THE_TABLE_CHANGES,
    Scene,
    has_bottom,
)

EVOLVING_POLICIES = [
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(AUTO, id="auto"),
]


class TestTypedEmptyEvidenceOnAnExistingTable:
    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", PROJECTED_TYPED_EMPTY_EVIDENCE)
    def test_leaves_the_table_unchanged_under_every_preset(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        before = scene.create_table()

        result = scene.commit(observed)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert result.decision.registers_data
        assert scene.table() == before
        assert scene.changes() == []
        assert scene.remembered(observed) is None

    @pytest.mark.parametrize("policy", POLICIES)
    @pytest.mark.parametrize("observed", VOID_MATCHING_THE_TABLE)
    def test_quarantines_void_columns_that_match_the_table_and_leaves_it_untouched(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)
        before = scene.create_table()

        result = scene.commit(observed)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (
                SchemaQuarantined(
                    scene.ref,
                    scene.evolution_id(observed, before),
                    resolved_changes(scene.contract, VOID_MATCHING_THE_TABLE_CHANGES),
                    scene.sample,
                    NOW,
                ),
            ),
        )
        assert not result.decision.registers_data
        assert scene.table() == before

    @pytest.mark.parametrize("observed", VOID_MATCHING_THE_TABLE)
    def test_records_one_quarantined_change_for_void_columns_that_match_the_table(
        self, observed: Schema
    ) -> None:
        scene = Scene(MANUAL)
        scene.create_table()

        scene.commit(observed)

        [record] = scene.changes()
        assert record.status is ChangeStatus.QUARANTINED
        assert record.changes == resolved_changes(
            scene.contract, VOID_MATCHING_THE_TABLE_CHANGES
        )


class TestTypedEmptyEvidenceOnAMissingTable:
    @pytest.mark.parametrize("policy", POLICIES_WITHOUT_BOOTSTRAP)
    @pytest.mark.parametrize("observed", VOID_AGAINST_A_MISSING_TABLE)
    def test_announces_the_missing_table_and_creates_nothing(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)

        result = scene.commit(observed)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(scene.sample),)
        )
        assert not result.decision.registers_data
        assert scene.table() is None
        assert scene.changes() == []
        assert scene.remembered(observed) is None


class TestBootstrapNeverTripsOnEvidenceWithoutTypedColumns:
    @pytest.mark.parametrize("policy", BOOTSTRAP_POLICIES)
    @pytest.mark.parametrize("observed", VOID_AGAINST_A_MISSING_TABLE)
    def test_reports_the_missing_table_instead_of_raising(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(policy)

        result = scene.commit(observed)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(scene.sample),)
        )
        assert scene.table() is None
        assert scene.changes() == []
        assert scene.remembered(observed) is None

    def test_bootstraps_from_typed_evidence_once_void_only_evidence_was_refused(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_BOOTSTRAP)
        scene.commit(ALL_VOID)

        result = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert result.decision is CommitDecision.CREATED
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY


class TestBootstrapWritesOnlyTypedColumns:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)

    @pytest.mark.parametrize(("observed", "written"), BOOTSTRAP_CASES)
    def test_creates_the_table_with_the_typed_columns_only(
        self, observed: Schema, written: Schema
    ) -> None:
        result = self.scene.commit(observed)

        table = self.scene.table()
        assert result.decision is CommitDecision.CREATED
        assert table is not None
        assert result.table == table
        assert table.schema == written
        assert not has_bottom(table.schema)

    @pytest.mark.parametrize(("observed", "written"), BOOTSTRAP_CASES)
    def test_announces_a_bootstrap_describing_exactly_what_was_written(
        self, observed: Schema, written: Schema
    ) -> None:
        result = self.scene.commit(observed)

        assert result.events == (self.scene.bootstrap_event(observed, written),)

    @pytest.mark.parametrize(("observed", "written"), BOOTSTRAP_CASES)
    def test_records_the_applying_change_targeting_the_typed_schema(
        self, observed: Schema, written: Schema
    ) -> None:
        self.scene.commit(observed)

        assert self.scene.changes() == [
            self.scene.applying_bootstrap(observed, written)
        ]

    @pytest.mark.parametrize(("observed", "written"), BOOTSTRAP_CASES)
    def test_remembers_the_typed_schema_that_was_written(
        self, observed: Schema, written: Schema
    ) -> None:
        self.scene.commit(observed)

        assert self.scene.remembered(written) == written

    def test_remembers_nothing_under_the_fingerprint_of_the_raw_observation(
        self,
    ) -> None:
        self.scene.commit(MIXED_OBSERVATION)

        assert self.scene.remembered(MIXED_OBSERVATION) is None

    @pytest.mark.parametrize("policy", BOOTSTRAP_POLICIES)
    def test_writes_the_typed_columns_under_every_bootstrapping_preset(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)

        result = scene.commit(MIXED_OBSERVATION)

        assert result.decision is CommitDecision.CREATED
        assert result.events == (scene.bootstrap_event(MIXED_OBSERVATION, MIXED_TYPED),)
        assert scene.remembered(MIXED_TYPED) == MIXED_TYPED

    def test_creates_evidence_without_void_exactly_as_observed(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        table = self.scene.table()
        assert result.decision is CommitDecision.CREATED
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert result.events == (
            self.scene.bootstrap_event(
                INVENTORY_WITH_QUANTITY, INVENTORY_WITH_QUANTITY
            ),
        )
        assert self.scene.changes() == [
            self.scene.applying_bootstrap(
                INVENTORY_WITH_QUANTITY, INVENTORY_WITH_QUANTITY
            )
        ]
        assert self.scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY

    def test_drops_the_partition_column_and_the_void_column_together(self) -> None:
        result = self.scene.commit(PARTITION_COLUMN_NEXT_TO_VOID)

        table = self.scene.table()
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert result.events == (
            self.scene.bootstrap_event(PARTITION_COLUMN_NEXT_TO_VOID, INVENTORY_SCHEMA),
        )
        assert self.scene.changes() == [
            self.scene.applying_bootstrap(
                PARTITION_COLUMN_NEXT_TO_VOID, INVENTORY_SCHEMA
            )
        ]


class TestBootstrapOfTypedColumnsIsReplayedAndConfirmed:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)

    def test_replays_the_typed_bootstrap_when_the_same_evidence_returns_before_delivery(
        self,
    ) -> None:
        first = self.scene.commit(MIXED_OBSERVATION)

        second = self.scene.commit(MIXED_OBSERVATION)

        assert second == SchemaCommit(
            CommitDecision.CREATED,
            first.table,
            (self.scene.bootstrap_event(MIXED_OBSERVATION, MIXED_TYPED),),
        )

    def test_leaves_the_table_unchanged_when_the_same_evidence_returns_after_delivery(
        self,
    ) -> None:
        first = self.scene.commit(MIXED_OBSERVATION)
        self.scene.confirm(first)

        second = self.scene.commit(MIXED_OBSERVATION)

        assert second == SchemaCommit(CommitDecision.UNCHANGED, first.table)
        assert self.scene.changes() == [
            self.scene.applying_bootstrap(MIXED_OBSERVATION, MIXED_TYPED).with_status(
                ChangeStatus.APPLIED
            )
        ]


class TestEvolveNeverWritesVoid:
    @pytest.mark.parametrize("policy", EVOLVING_POLICIES)
    def test_writes_the_typed_column_and_not_the_void_columns(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(policy)
        scene.create_table()

        result = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        table = scene.table()
        assert result.decision is CommitDecision.EVOLVED
        assert table is not None
        assert result.table == table
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert not has_bottom(table.schema)

    @pytest.mark.parametrize("policy", EVOLVING_POLICIES)
    def test_announces_the_typed_change_only(self, policy: EvolutionPolicy) -> None:
        scene = Scene(policy)
        before = scene.create_table()

        result = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert result.events == (
            scene.ingest_event(
                INVENTORY_WITH_QUANTITY_AND_VOID,
                before,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
            ),
        )

    def test_records_the_applying_change_targeting_the_typed_schema(self) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table()

        scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        [record] = scene.changes()
        assert replace(record, previous_snapshot=None) == scene.applying_evolution(
            INVENTORY_WITH_QUANTITY_AND_VOID,
            before,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
        )
        assert record.previous_snapshot is not None

    def test_remembers_the_typed_schema_that_was_written(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()

        scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY
        assert scene.remembered(INVENTORY_WITH_QUANTITY_AND_VOID) is None

    def test_writes_only_the_typed_parts_of_nested_columns(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(DETAIL_ONLY_SCHEMA)

        result = scene.commit(DETAIL_WITH_VOID)

        table = scene.table()
        assert result.decision is CommitDecision.EVOLVED
        assert table is not None
        assert table.schema == DETAIL_TYPED
        assert not has_bottom(table.schema)
        [event] = result.events
        assert isinstance(event, SchemaChanged)
        assert event.changes == DETAIL_CHANGES_APPLIED
        assert event.fingerprint == DETAIL_TYPED.fingerprint()

    def test_leaves_the_table_unchanged_when_the_same_evidence_returns_after_delivery(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)
        scene.confirm(first)

        second = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert second == SchemaCommit(CommitDecision.UNCHANGED, first.table)

    def test_proposes_only_the_typed_column_without_writing_the_table(self) -> None:
        scene = Scene(MANUAL)
        before = scene.create_table()
        proposal_id = scene.evolution_id(INVENTORY_WITH_QUANTITY_AND_VOID, before)

        result = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert result == SchemaCommit(
            CommitDecision.PROPOSED,
            before,
            (
                SchemaChangeProposed(
                    scene.ref,
                    proposal_id,
                    resolved_changes(scene.contract, (QUANTITY_ADDED,)),
                    scene.sample,
                    NOW,
                ),
            ),
        )
        assert scene.table() == before
