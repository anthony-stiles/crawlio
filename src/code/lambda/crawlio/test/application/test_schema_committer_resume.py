import pytest
from crawlio.application.schema_committer import CommitDecision, SchemaCommit
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .schema_committer_fixtures import (
    POLICIES,
    PRICE_SCHEMA,
    QUANTITY_ADDED,
    Scene,
)

DETAILS_SIZE_ADDED = SchemaChange(
    ChangeKind.FIELD_ADDED, "details.size", None, PrimitiveType("int")
)
DETAILS_SCHEMA = Schema(
    (Column.of("id", "bigint"), Column.of("details", "struct<color:string>"))
)
DETAILS_WITH_QUANTITY = DETAILS_SCHEMA.with_columns((Column.of("quantity", "int"),))
DETAILS_WITH_SIZE_AND_QUANTITY = Schema(
    (
        Column.of("id", "bigint"),
        Column.of("details", "struct<color:string,size:int>"),
        Column.of("quantity", "int"),
    )
)
PROPOSE_ADDED_FIELDS = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE,
    overrides={ChangeKind.FIELD_ADDED: EvolutionAction.PROPOSE},
)


class TestCrashRecovery:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        self.applying = self.scene.record(
            self.change_id,
            ChangeStatus.APPLYING,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
            InlineSnapshot.of(self.before.snapshot),
            base_version_id=self.before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        self.applied = self.applying.with_status(ChangeStatus.APPLIED)

    def crash(self, writes_before_crashing: bool) -> None:
        self.scene.crash_during_update(
            INVENTORY_WITH_QUANTITY, writes_before_crashing=writes_before_crashing
        )

    def test_leaves_the_applying_record_behind_when_it_crashes_before_the_update(
        self,
    ) -> None:
        self.crash(writes_before_crashing=False)

        assert self.scene.changes() == [self.applying]
        assert self.scene.table() == self.before

    def test_completes_the_same_change_after_a_crash_before_the_update(self) -> None:
        self.crash(writes_before_crashing=False)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.events == (
            self.scene.schema_changed(
                self.change_id,
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA,
                INVENTORY_WITH_QUANTITY,
            ),
        )
        assert self.scene.changes() == [self.applying]

    def test_leaves_the_applying_record_behind_when_it_crashes_after_the_update(
        self,
    ) -> None:
        self.crash(writes_before_crashing=True)

        table = self.scene.table()
        assert self.scene.changes() == [self.applying]
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY

    def test_resumes_the_same_change_after_a_crash_after_the_update(self) -> None:
        self.crash(writes_before_crashing=True)

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    self.change_id,
                    (QUANTITY_ADDED,),
                    INVENTORY_SCHEMA,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert self.scene.changes() == [self.applying]

    def test_resumes_the_crashed_change_in_every_invocation_until_it_is_confirmed(
        self,
    ) -> None:
        self.crash(writes_before_crashing=True)
        first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == first
        assert self.scene.changes() == [self.applying]

    def test_reports_nothing_further_once_the_crashed_change_was_confirmed(
        self,
    ) -> None:
        self.crash(writes_before_crashing=True)
        resumed = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(resumed)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())
        assert self.scene.changes() == [self.applied]


class TestResumeOfAnInterruptedChange:
    @staticmethod
    def seeded_scene(
        policy: EvolutionPolicy, status: ChangeStatus, observed: Schema
    ) -> tuple[Scene, ChangeRecord]:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table()
        scene.lake.catalog.update_schema(before, INVENTORY_WITH_QUANTITY)
        seeded = scene.record(
            "interrupted-change",
            status,
            (QUANTITY_ADDED,),
            observed,
            InlineSnapshot.of(before.snapshot),
        )
        scene.lake.state.record_change(seeded)

        return scene, seeded

    @pytest.mark.parametrize("policy", POLICIES)
    def test_publishes_the_change_with_the_same_id_and_leaves_it_applying(
        self, policy: EvolutionPolicy
    ) -> None:
        scene, seeded = self.seeded_scene(
            policy, ChangeStatus.APPLYING, INVENTORY_WITH_QUANTITY
        )

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            scene.table(),
            (
                scene.schema_changed(
                    seeded.id,
                    tuple(resolved.change for resolved in seeded.changes),
                    INVENTORY_SCHEMA,
                    INVENTORY_WITH_QUANTITY,
                ),
            ),
        )
        assert scene.changes() == [seeded]
        assert scene.state.writes == ["remember_schema"]

    def test_publishes_the_resumed_change_in_every_invocation_until_it_is_confirmed(
        self,
    ) -> None:
        scene, seeded = self.seeded_scene(
            ADDITIVE, ChangeStatus.APPLYING, INVENTORY_WITH_QUANTITY
        )
        first = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.start_new_invocation()
        second = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.start_new_invocation()

        third = scene.commit(INVENTORY_WITH_QUANTITY)

        assert second == first
        assert third == first
        assert scene.changes() == [seeded]

    def test_publishes_the_resumed_change_only_once_after_it_was_confirmed(
        self,
    ) -> None:
        scene, seeded = self.seeded_scene(
            ADDITIVE, ChangeStatus.APPLYING, INVENTORY_WITH_QUANTITY
        )
        resumed = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(resumed)
        scene.start_new_invocation()

        again = scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.changes() == [seeded.with_status(ChangeStatus.APPLIED)]

    def test_ignores_an_applying_change_observed_with_another_schema(self) -> None:
        scene, seeded = self.seeded_scene(ADDITIVE, ChangeStatus.APPLYING, PRICE_SCHEMA)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.changes() == [seeded]

    @pytest.mark.parametrize(
        "status",
        [ChangeStatus.APPLIED, ChangeStatus.PROPOSED, ChangeStatus.QUARANTINED],
    )
    def test_ignores_a_change_that_is_not_applying(self, status: ChangeStatus) -> None:
        scene, seeded = self.seeded_scene(ADDITIVE, status, INVENTORY_WITH_QUANTITY)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, scene.table())
        assert scene.changes() == [seeded]


class TestResumeWithRemainingProposals:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=PROPOSE_ADDED_FIELDS))
        self.before = self.scene.create_table(DETAILS_SCHEMA)
        self.applied_id = self.scene.change_id(
            DETAILS_WITH_SIZE_AND_QUANTITY, self.before
        )
        self.scene.crash_during_update(
            DETAILS_WITH_SIZE_AND_QUANTITY, writes_before_crashing=True
        )

    def proposed_id(self) -> str:
        return self.scene.change_id(DETAILS_WITH_SIZE_AND_QUANTITY, self.scene.table())

    def test_publishes_the_resumed_change_and_then_the_remaining_proposal(self) -> None:
        result = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert result == SchemaCommit(
            CommitDecision.EVOLVED,
            self.scene.table(),
            (
                self.scene.schema_changed(
                    self.applied_id,
                    (QUANTITY_ADDED,),
                    DETAILS_SCHEMA,
                    DETAILS_WITH_QUANTITY,
                ),
                self.scene.proposal(self.proposed_id(), (DETAILS_SIZE_ADDED,)),
            ),
        )

    def test_keeps_the_resumed_change_applying_and_records_the_proposal(self) -> None:
        self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        records = {record.id: record for record in self.scene.changes()}
        assert records == {
            self.applied_id: self.scene.record(
                self.applied_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                DETAILS_WITH_SIZE_AND_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=DETAILS_WITH_QUANTITY,
            ),
            self.proposed_id(): self.scene.record(
                self.proposed_id(),
                ChangeStatus.PROPOSED,
                (DETAILS_SIZE_ADDED,),
                DETAILS_WITH_SIZE_AND_QUANTITY,
            ),
        }

    def test_the_next_invocation_repeats_both_events_until_the_change_is_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)
        self.scene.start_new_invocation()

        second = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert second == first
        assert len(self.scene.changes()) == 2

    def test_the_next_invocation_only_repeats_the_proposal_once_the_change_is_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)
        self.scene.confirm(first)
        self.scene.start_new_invocation()

        second = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert second == SchemaCommit(
            CommitDecision.PROPOSED, self.scene.table(), (first.events[1],)
        )
        assert len(self.scene.changes()) == 2


class TestEvolutionWithLeftoverProposal:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=PROPOSE_ADDED_FIELDS))
        self.before = self.scene.create_table(DETAILS_SCHEMA)
        self.applied_id = self.scene.change_id(
            DETAILS_WITH_SIZE_AND_QUANTITY, self.before
        )

    def proposed_id_after(self, result: SchemaCommit) -> str:
        return self.scene.change_id(DETAILS_WITH_SIZE_AND_QUANTITY, result.table)

    def test_applies_the_change_and_proposes_the_rest_in_that_order(self) -> None:
        result = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table is not None
        assert result.table.schema == DETAILS_WITH_QUANTITY
        assert result.events == (
            self.scene.schema_changed(
                self.applied_id,
                (QUANTITY_ADDED,),
                DETAILS_SCHEMA,
                DETAILS_WITH_QUANTITY,
            ),
            self.scene.proposal(self.proposed_id_after(result), (DETAILS_SIZE_ADDED,)),
        )

    def test_records_the_applying_change_and_a_proposal_for_the_new_version(
        self,
    ) -> None:
        result = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        proposed_id = self.proposed_id_after(result)
        records = {record.id: record for record in self.scene.changes()}
        assert records == {
            self.applied_id: self.scene.record(
                self.applied_id,
                ChangeStatus.APPLYING,
                (QUANTITY_ADDED,),
                DETAILS_WITH_SIZE_AND_QUANTITY,
                InlineSnapshot.of(self.before.snapshot),
                base_version_id=self.before.version_id,
                target=DETAILS_WITH_QUANTITY,
            ),
            proposed_id: self.scene.record(
                proposed_id,
                ChangeStatus.PROPOSED,
                (DETAILS_SIZE_ADDED,),
                DETAILS_WITH_SIZE_AND_QUANTITY,
            ),
        }

    def test_the_next_invocation_repeats_the_change_and_the_proposal_until_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)
        self.scene.start_new_invocation()

        second = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert second.decision is CommitDecision.EVOLVED
        assert [event.event_id for event in second.events] == [
            event.event_id for event in first.events
        ]
        assert len(self.scene.changes()) == 2

    def test_the_next_invocation_repeats_only_the_proposal_once_confirmed(
        self,
    ) -> None:
        first = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)
        self.scene.confirm(first)
        self.scene.start_new_invocation()

        second = self.scene.commit(DETAILS_WITH_SIZE_AND_QUANTITY)

        assert second.decision is CommitDecision.PROPOSED
        assert second.events == (first.events[1],)
        assert len(self.scene.changes()) == 2
