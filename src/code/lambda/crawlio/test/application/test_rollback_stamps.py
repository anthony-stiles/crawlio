import pytest
from crawlio.application.rollback import RollbackError
from crawlio.domain.catalog import CHANGE_ID_PARAMETER
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    ADDITIVE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from .landing_fixtures import EARLIER_STAMP, OPERATOR_SESSION, landed_table
from .rollback_fixtures import RollbackScene, build_service, rollback_id_of
from .schema_committer_fixtures import Scene


class TestRollbackStampsTheRestoredTable:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table(parameters={CHANGE_ID_PARAMETER: EARLIER_STAMP})
        self.scene.confirm(self.scene.commit(INVENTORY_WITH_QUANTITY))
        [self.change] = self.scene.changes()
        self.service = build_service(self.scene.lake, [self.scene.contract])

    def test_stamps_the_restored_table_with_the_staged_rollback_change_id(
        self,
    ) -> None:
        self.service.apply(self.scene.ref, self.change.id, OPERATOR_SESSION)

        rollback = self.scene.lake.state.find_change(
            self.scene.ref, rollback_id_of(self.change)
        )
        table = landed_table(self.scene)
        assert rollback is not None
        assert rollback.status is ChangeStatus.APPLIED
        assert table.schema == INVENTORY_SCHEMA
        assert table.change_id == rollback.id
        assert table.version_id == "3"

    def test_does_not_keep_the_stamp_the_snapshot_was_taken_under(self) -> None:
        self.service.apply(self.scene.ref, self.change.id, OPERATOR_SESSION)

        stamp = landed_table(self.scene).change_id
        assert stamp != EARLIER_STAMP
        assert stamp != self.change.id

    def test_planning_a_rollback_keeps_the_stamp_of_the_last_write(self) -> None:
        before = landed_table(self.scene)

        self.service.plan(self.scene.ref, self.change.id)

        assert landed_table(self.scene) == before
        assert landed_table(self.scene).change_id == self.change.id


class TestInterruptedRollbacksStampTheStagedId:
    def test_a_rollback_resumed_after_a_crash_stamps_the_staged_id(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.crash_before_restore = True
        scene.interrupted_apply(change.id)

        scene.apply(change.id)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLIED
        assert scene.current().change_id == rollback_id_of(change)

    def test_a_rollback_applied_again_after_a_conflict_stamps_the_staged_id(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.fail_next_update_with_conflict()
        with pytest.raises(RollbackError):
            scene.apply(change.id)
        stamp_after_conflict = scene.current().change_id

        scene.apply(change.id)

        assert stamp_after_conflict is None
        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLIED
        assert scene.current().change_id == rollback_id_of(change)

    def test_a_rollback_that_conflicted_leaves_the_stamp_of_the_last_write(
        self,
    ) -> None:
        scene = RollbackScene(parameters={CHANGE_ID_PARAMETER: EARLIER_STAMP})
        change = scene.evolve()
        before = scene.current()
        scene.catalog.fail_next_update_with_conflict()

        with pytest.raises(RollbackError):
            scene.apply(change.id)

        assert scene.current() == before
        assert scene.current().change_id == EARLIER_STAMP
