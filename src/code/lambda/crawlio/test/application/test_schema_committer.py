from datetime import timedelta

import pytest
from crawlio.adapters.memory.state_store import RememberedSchema
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.catalog import PartitionIndex
from crawlio.domain.contract import TableMode
from crawlio.domain.events import SchemaQuarantined
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionPolicy,
    SchemaChange,
)
from crawlio.domain.file_format import JsonFormat
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DATABASE,
    DEPLOYMENT,
    HOURLY_LAYOUT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    PARTITION_INDEX_NAME,
    SHADOW_DATABASE,
    STRICT,
    table_contract,
)
from .landing_fixtures import parameters_without_stamp
from .schema_committer_fixtures import (
    FOREIGN_DEPLOYMENT,
    ID_AS_TEXT,
    POLICIES,
    QUANTITY_ADDED,
    Scene,
)

ID_CONFLICT = SchemaChange(
    ChangeKind.TYPE_CONFLICT, "id", PrimitiveType("bigint"), PrimitiveType("string")
)
INT_ID_SCHEMA = Schema((Column.of("id", "int"), Column.of("name", "string")))
SMALLINT_ID_SCHEMA = Schema((Column.of("id", "smallint"), Column.of("name", "string")))
ID_ONLY_SCHEMA = Schema((Column.of("id", "bigint"),))
ID_AS_TEXT_WITH_QUANTITY = ID_AS_TEXT.with_columns((Column.of("quantity", "int"),))
NAME_AS_NUMBER = Schema((Column.of("id", "bigint"), Column.of("name", "bigint")))

REGISTERING_DECISIONS = (
    CommitDecision.UNCHANGED,
    CommitDecision.CREATED,
    CommitDecision.EVOLVED,
    CommitDecision.PROPOSED,
)
HELD_BACK_DECISIONS = (
    CommitDecision.QUARANTINED,
    CommitDecision.TABLE_MISSING,
    CommitDecision.NOT_OWNED,
    CommitDecision.CONFLICTED,
)
OPERATOR_STATUSES = [ChangeStatus.APPROVED, ChangeStatus.REJECTED]
NOT_OWNED_OWNERS = [
    pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
    pytest.param(None, id="missing-owner"),
    pytest.param(f"{DEPLOYMENT}-eu", id="owner-extending-the-deployment-name"),
]
QUARANTINE_CASES = [
    pytest.param(STRICT, INVENTORY_WITH_QUANTITY, (QUANTITY_ADDED,), id="strict"),
    pytest.param(MANUAL, ID_AS_TEXT, (ID_CONFLICT,), id="type-conflict"),
    pytest.param(
        MANUAL,
        ID_AS_TEXT_WITH_QUANTITY,
        (ID_CONFLICT, QUANTITY_ADDED),
        id="conflict-with-a-proposal",
    ),
    pytest.param(
        ADDITIVE,
        ID_AS_TEXT_WITH_QUANTITY,
        (ID_CONFLICT, QUANTITY_ADDED),
        id="conflict-holds-back-an-additive-change",
    ),
]


class TestCommitDecisionRegistration:
    @pytest.mark.parametrize("decision", REGISTERING_DECISIONS)
    def test_registers_data_when_the_table_stays_usable(
        self, decision: CommitDecision
    ) -> None:
        assert decision.registers_data is True

    @pytest.mark.parametrize("decision", HELD_BACK_DECISIONS)
    def test_holds_data_back_when_the_table_is_not_usable(
        self, decision: CommitDecision
    ) -> None:
        assert decision.registers_data is False

    def test_classifies_every_decision(self) -> None:
        assert set(CommitDecision) == {*REGISTERING_DECISIONS, *HELD_BACK_DECISIONS}


class TestUnchangedSchema:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_an_identical_schema_changes_nothing(self, policy: EvolutionPolicy) -> None:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table()

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.table() == before
        assert scene.changes() == []
        assert scene.state.writes == []

    @pytest.mark.parametrize(
        ("table_schema", "observed"),
        [
            pytest.param(
                INVENTORY_SCHEMA, ID_ONLY_SCHEMA, id="column-missing-from-the-file"
            ),
            pytest.param(
                INT_ID_SCHEMA,
                SMALLINT_ID_SCHEMA,
                id="reader-safe-narrower-type-in-the-file",
            ),
        ],
    )
    def test_differences_the_policy_ignores_change_nothing(
        self, table_schema: Schema, observed: Schema
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        before = scene.create_table(table_schema)

        result = scene.commit(observed)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.state.writes == []

    def test_compares_with_the_rules_of_the_contract_file_format(self) -> None:
        parquet = Scene(table_contract(evolution=MANUAL))
        json_lines = Scene(table_contract(evolution=MANUAL, file_format=JsonFormat()))
        parquet.create_table()
        json_lines.create_table()

        parquet_result = parquet.commit(NAME_AS_NUMBER)
        json_result = json_lines.commit(NAME_AS_NUMBER)

        assert parquet_result.decision is CommitDecision.QUARANTINED
        assert json_result.decision is CommitDecision.UNCHANGED


class TestAdditiveEvolution:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)

    def test_adds_the_observed_column_to_the_catalog_table(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == self.scene.table()
        assert result.table == self.scene.tables.get(self.scene.ref)
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY
        assert result.table.version_id != self.before.version_id
        assert parameters_without_stamp(result.table.parameters) == (
            parameters_without_stamp(self.before.parameters)
        )
        assert result.table.change_id == self.change_id
        assert result.table.partition_keys == self.before.partition_keys

    def test_publishes_schema_changed_with_the_applied_changes_and_both_fingerprints(
        self,
    ) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.events == (
            self.scene.schema_changed(
                self.change_id,
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA,
                INVENTORY_WITH_QUANTITY,
            ),
        )

    def test_records_the_change_as_applying_with_the_sample_and_previous_snapshot(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [
            self.scene.record(
                self.change_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_writes_the_change_record_once_and_never_marks_it_applied(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.state.writes == ["add_change", "remember_schema"]

    def test_remembers_the_new_schema_with_the_sample_that_revealed_it(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        remembered = self.scene.lake.state.remembered_schema_record(
            self.scene.ref, INVENTORY_WITH_QUANTITY.fingerprint()
        )

        assert remembered == RememberedSchema(
            INVENTORY_WITH_QUANTITY, self.scene.sample, NOW
        )

    def test_reports_nothing_further_for_the_same_schema_once_delivered(
        self,
    ) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(result)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())
        assert len(self.scene.changes()) == 1

    def test_stamps_everything_with_the_injected_clock(self) -> None:
        self.scene.lake.clock.advance(timedelta(minutes=10))
        later = NOW + timedelta(minutes=10)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        remembered = self.scene.lake.state.remembered_schema_record(
            self.scene.ref, INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert [event.occurred_at for event in result.events] == [later]
        assert [change.created_at for change in self.scene.changes()] == [later]
        assert remembered is not None
        assert remembered.at == later

    def test_updates_the_table_to_the_merged_target_not_the_observed_schema(
        self,
    ) -> None:
        observed = Schema((Column.of("id", "bigint"), Column.of("quantity", "int")))

        result = self.scene.commit(observed)

        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY
        assert result.events == (
            self.scene.schema_changed(
                self.scene.change_id(observed, self.before),
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA,
                INVENTORY_WITH_QUANTITY,
            ),
        )

    def test_remembers_the_merged_target_for_a_partially_observed_schema(self) -> None:
        observed = Schema((Column.of("id", "bigint"), Column.of("quantity", "int")))

        self.scene.commit(observed)

        remembered = self.scene.lake.state.remembered_schema_record(
            self.scene.ref, INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert remembered == RememberedSchema(
            INVENTORY_WITH_QUANTITY, self.scene.sample, NOW
        )


class TestSchemaProposals:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=MANUAL))
        self.before = self.scene.create_table()
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        self.proposal = self.scene.proposal(self.change_id, (QUANTITY_ADDED,))

    def test_proposes_the_change_and_leaves_the_catalog_alone(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.PROPOSED, self.before, (self.proposal,)
        )
        assert self.scene.table() == self.before

    def test_records_the_proposed_change_without_a_snapshot(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.changes() == [
            self.scene.record(
                self.change_id,
                ChangeStatus.PROPOSED,
                (QUANTITY_ADDED,),
                INVENTORY_WITH_QUANTITY,
            )
        ]

    def test_repeats_the_same_proposal_when_a_new_invocation_sees_it_again(
        self,
    ) -> None:
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        second = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert second.events == first.events == (self.proposal,)
        assert len(self.scene.changes()) == 1

    @pytest.mark.parametrize("status", OPERATOR_STATUSES)
    def test_keeps_the_operator_decision_and_still_emits_the_event(
        self, status: ChangeStatus
    ) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)
        decided = self.scene.changes()[0].with_status(status)
        self.scene.lake.state.record_change(decided)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.PROPOSED
        assert again.events == (self.proposal,)
        assert self.scene.changes() == [decided]


class TestQuarantine:
    @pytest.mark.parametrize(("policy", "observed", "changes"), QUARANTINE_CASES)
    def test_quarantines_blocking_and_proposed_changes_without_touching_the_catalog(
        self,
        policy: EvolutionPolicy,
        observed: Schema,
        changes: tuple[SchemaChange, ...],
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table()
        change_id = scene.change_id(observed, before)

        result = scene.commit(observed)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (scene.quarantine(change_id, changes),),
        )
        assert scene.table() == before

    @pytest.mark.parametrize(("policy", "observed", "changes"), QUARANTINE_CASES)
    def test_records_the_quarantined_change_without_a_snapshot(
        self,
        policy: EvolutionPolicy,
        observed: Schema,
        changes: tuple[SchemaChange, ...],
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table()

        scene.commit(observed)

        assert scene.changes() == [
            scene.record(
                scene.change_id(observed, before),
                ChangeStatus.QUARANTINED,
                changes,
                observed,
            )
        ]

    @pytest.mark.parametrize("status", OPERATOR_STATUSES)
    def test_keeps_the_operator_decision_and_still_emits_the_event(
        self, status: ChangeStatus
    ) -> None:
        scene = Scene(table_contract(evolution=STRICT))
        scene.create_table()
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        decided = scene.changes()[0].with_status(status)
        scene.lake.state.record_change(decided)
        scene.start_new_invocation()

        again = scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.QUARANTINED
        assert again.events == first.events
        assert scene.changes() == [decided]


class TestBootstrap:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        self.index = PartitionIndex(PARTITION_INDEX_NAME, HOURLY_LAYOUT.names)

    def test_creates_the_table_for_the_contract_and_announces_it(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert result.events == (self.scene.bootstrap_event(INVENTORY_SCHEMA),)
        assert result.table == self.scene.table()
        assert result.table == self.scene.tables.get(self.scene.ref)
        assert result.table is not None
        assert result.table.schema == INVENTORY_SCHEMA
        assert result.table.partition_keys == HOURLY_LAYOUT.names
        assert result.table.location == self.scene.contract.location
        assert result.table.owner == DEPLOYMENT

    def test_creates_the_partition_index_over_the_partition_keys(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        indexes = self.scene.lake.catalog.partition_indexes(self.scene.ref)

        assert indexes == (self.index,)

    def test_remembers_the_first_schema_and_keeps_the_creation_applying(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        remembered = self.scene.lake.state.remembered_schema_record(
            self.scene.ref, INVENTORY_SCHEMA.fingerprint()
        )

        assert remembered == RememberedSchema(INVENTORY_SCHEMA, self.scene.sample, NOW)
        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_finds_the_table_unchanged_when_the_next_invocation_sees_a_confirmed_schema(
        self,
    ) -> None:
        created = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.confirm(created)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_SCHEMA)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())

    def test_evolves_an_existing_table_instead_of_creating_it_again(self) -> None:
        self.scene.create_table()

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.lake.catalog.partition_indexes(self.scene.ref) == ()

    def test_creates_the_table_and_index_in_the_shadow_database(self) -> None:
        shadow = table_contract(
            evolution=ADDITIVE_BOOTSTRAP,
            database=SHADOW_DATABASE,
            mode=TableMode.SHADOW,
        )
        scene = Scene(shadow)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.CREATED
        assert scene.table() is not None
        assert scene.lake.table(table_contract()) is None
        assert scene.lake.catalog.partition_indexes(scene.ref) == (self.index,)


class TestMissingTable:
    @pytest.mark.parametrize("policy", POLICIES)
    def test_announces_a_missing_table_without_creating_it(
        self, policy: EvolutionPolicy
    ) -> None:
        scene = Scene(table_contract(evolution=policy))

        result = scene.commit(INVENTORY_SCHEMA)

        announcement = SchemaQuarantined.table_missing(scene.ref, scene.sample, NOW)
        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (announcement,)
        )
        assert scene.table() is None
        assert scene.changes() == []
        assert scene.state.writes == []


class TestOwnership:
    @pytest.mark.parametrize("owner", NOT_OWNED_OWNERS)
    @pytest.mark.parametrize("policy", POLICIES)
    def test_leaves_a_table_it_does_not_own_alone_even_when_changes_would_apply(
        self, policy: EvolutionPolicy, owner: str | None
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table(owner=owner)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.NOT_OWNED, before)
        assert scene.table() == before
        assert scene.changes() == []
        assert scene.state.writes == []

    def test_does_not_bootstrap_over_a_table_owned_by_another_deployment(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        before = scene.create_table(owner=FOREIGN_DEPLOYMENT)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result == SchemaCommit(CommitDecision.NOT_OWNED, before)
        assert scene.state.writes == []


class TestShadowDatabase:
    def test_evolves_the_shadow_table_and_leaves_the_active_table_alone(self) -> None:
        active = table_contract(evolution=ADDITIVE)
        shadow = table_contract(
            evolution=ADDITIVE, database=SHADOW_DATABASE, mode=TableMode.SHADOW
        )
        scene = Scene(shadow)
        active_table = scene.lake.create_table(active)
        shadow_table = scene.create_table()

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == scene.table()
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY
        assert scene.lake.table(active) == active_table
        assert result.events == (
            scene.schema_changed(
                scene.change_id(INVENTORY_WITH_QUANTITY, shadow_table),
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA,
                INVENTORY_WITH_QUANTITY,
            ),
        )
        assert result.events[0].table == TableRef(SHADOW_DATABASE, "inventory")
        assert list(scene.lake.state.changes(TableRef(DATABASE, "inventory"))) == []
