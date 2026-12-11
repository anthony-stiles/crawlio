from datetime import timedelta

from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.state import ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
)
from .stale_applying_fixtures import IGNORING_COLUMN_DIFFERENCES, Scene

BEFORE_REMEMBERING = CrashPoint(PortCall.STATE_REMEMBER_SCHEMA, CrashTiming.BEFORE)
BEFORE_UPDATE = CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE)
EARLIER = timedelta(hours=2)
IGNORED = IGNORING_COLUMN_DIFFERENCES


class TestResumedCreationRemembersTheSchema:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE_BOOTSTRAP)
        self.scene.crash_at(BEFORE_REMEMBERING, INVENTORY_SCHEMA)

    def test_starts_from_a_crash_that_left_the_catalog_schema_unremembered(
        self,
    ) -> None:
        assert self.scene.table() is not None
        assert self.scene.remembered(INVENTORY_SCHEMA) is None

    def test_remembers_the_catalog_schema_when_the_creation_is_replayed(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        table = self.scene.table()
        assert result.decision is CommitDecision.CREATED
        assert table is not None
        assert self.scene.remembered(table.schema) == table.schema

    def test_remembers_it_with_the_sample_of_the_replaying_commit(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)

        remembered = self.scene.state.remembered_schema_record(
            self.scene.ref, INVENTORY_SCHEMA.fingerprint()
        )
        assert remembered is not None
        assert remembered.first_seen == self.scene.sample

    def test_does_not_remember_it_again_when_the_replay_repeats(self) -> None:
        self.scene.commit(INVENTORY_SCHEMA)
        self.scene.start_new_invocation()

        self.scene.commit(INVENTORY_SCHEMA)

        assert self.scene.state.remembered == [INVENTORY_SCHEMA.fingerprint()]
        assert self.scene.remembered(INVENTORY_SCHEMA) == INVENTORY_SCHEMA


class TestResumedEvolutionRemembersTheSchema:
    def setup_method(self) -> None:
        self.scene = Scene(ADDITIVE)
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.crash_at(BEFORE_REMEMBERING, INVENTORY_WITH_QUANTITY)

    def test_starts_from_a_crash_that_left_the_catalog_schema_unremembered(
        self,
    ) -> None:
        table = self.scene.table()

        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert self.scene.remembered(INVENTORY_WITH_QUANTITY) is None

    def test_remembers_the_catalog_schema_when_the_evolution_is_replayed(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        table = self.scene.table()
        assert result.decision is CommitDecision.EVOLVED
        assert table is not None
        assert self.scene.remembered(table.schema) == table.schema

    def test_does_not_remember_it_again_when_the_replay_repeats(self) -> None:
        self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.start_new_invocation()

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.scene.state.remembered == [INVENTORY_WITH_QUANTITY.fingerprint()]
        assert self.scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY


class TestReplayRemembersTheCatalogSchemaNotTheObservation:
    def test_remembers_the_schema_the_table_holds_when_a_creation_is_replayed(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_WITH_QUANTITY)
        scene.state.seed(
            scene.bootstrap_record(INVENTORY_SCHEMA, target=INVENTORY_SCHEMA)
        )

        result = scene.commit(INVENTORY_SCHEMA, IGNORED)

        assert result.decision is CommitDecision.CREATED
        assert scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY


class TestNothingToReplayRemembersNothing:
    def test_remembers_nothing_when_no_change_is_interrupted(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_SCHEMA)

        result = scene.commit(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED
        assert scene.state.remembered == []

    def test_remembers_nothing_for_a_superseded_record(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)

        scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert [change.status for change in scene.changes()] == [
            ChangeStatus.SUPERSEDED
        ]
        assert scene.state.remembered == []

    def test_remembers_the_catalog_schema_when_an_older_record_resumes_behind_a_superseded_one(
        self,
    ) -> None:
        scene = Scene(ADDITIVE)
        before = scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_UPDATE, INVENTORY_WITH_QUANTITY)
        older = scene.record(
            "older-change",
            INVENTORY_WITH_QUANTITY,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=NOW - EARLIER,
        )
        scene.state.seed(older)

        result = scene.commit(INVENTORY_WITH_QUANTITY, IGNORED)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.changes(ChangeStatus.APPLYING) == [older]
        assert scene.remembered(INVENTORY_SCHEMA) == INVENTORY_SCHEMA


class TestReplayThatCrashedBeforeRemembering:
    def test_remembers_the_catalog_schema_in_the_next_invocation(self) -> None:
        scene = Scene(ADDITIVE)
        scene.create_table(INVENTORY_SCHEMA)
        scene.crash_at(BEFORE_REMEMBERING, INVENTORY_WITH_QUANTITY)
        scene.crash_at(BEFORE_REMEMBERING, INVENTORY_WITH_QUANTITY)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert scene.state.remembered == [INVENTORY_WITH_QUANTITY.fingerprint()]
        assert result.decision is CommitDecision.EVOLVED
        assert scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY
        assert [change.status for change in scene.changes()] == [ChangeStatus.APPLYING]
