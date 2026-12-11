from collections.abc import Callable

import pytest
from crawlio.application.rollback import RollbackError
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import INVENTORY_SCHEMA
from .rollback_fixtures import (
    CONTRACT,
    LATER_ID,
    ONE_HOUR,
    RATES,
    RATES_CONTRACT,
    RollbackScene,
    rollback_event_for,
    rollback_id_of,
    rollback_record_for,
)

Supersession = Callable[[RollbackScene, ChangeRecord], None]
Interruption = Callable[[RollbackScene], None]
INTERFERING_STATUSES = (
    ChangeStatus.APPLYING,
    ChangeStatus.APPLIED,
    ChangeStatus.ROLLED_BACK,
)
HARMLESS_STATUSES = (
    ChangeStatus.PROPOSED,
    ChangeStatus.APPROVED,
    ChangeStatus.QUARANTINED,
    ChangeStatus.REJECTED,
    ChangeStatus.SUPERSEDED,
)


def crash_before_restoring(scene: RollbackScene) -> None:
    scene.catalog.crash_before_restore = True


def crash_after_restoring(scene: RollbackScene) -> None:
    scene.catalog.crash_after_restore = True


INTERRUPTIONS = [
    pytest.param(crash_before_restoring, id="before-restoring"),
    pytest.param(crash_after_restoring, id="after-restoring"),
]


def interrupt(scene: RollbackScene, change: ChangeRecord, how: Interruption) -> None:
    how(scene)
    scene.interrupted_apply(change.id)


def refuse_to_apply(scene: RollbackScene, change: ChangeRecord) -> RollbackError:
    with pytest.raises(RollbackError) as refusal:
        scene.apply(change.id)

    return refusal.value


def supersede_through_a_conflict(scene: RollbackScene, change: ChangeRecord) -> None:
    scene.catalog.fail_next_update_with_conflict()
    refuse_to_apply(scene, change)


def supersede_through_a_missing_table(
    scene: RollbackScene, change: ChangeRecord
) -> None:
    interrupt(scene, change, crash_before_restoring)
    scene.catalog.is_vanished = True
    refuse_to_apply(scene, change)
    scene.catalog.is_vanished = False


def supersede_through_interference(scene: RollbackScene, change: ChangeRecord) -> None:
    interrupt(scene, change, crash_before_restoring)
    scene.clock.advance(ONE_HOUR)
    scene.seed_change(LATER_ID, ChangeStatus.ROLLED_BACK)
    refuse_to_apply(scene, change)


SUPERSESSIONS = [
    pytest.param(supersede_through_a_conflict, id="conflict"),
    pytest.param(supersede_through_a_missing_table, id="missing-table"),
    pytest.param(supersede_through_interference, id="interference"),
]


def assert_completed(scene: RollbackScene, change: ChangeRecord) -> None:
    assert scene.current().schema == INVENTORY_SCHEMA
    assert scene.status_of(change.id) is ChangeStatus.ROLLED_BACK
    assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLIED


class TestCatalogConflict:
    def test_supersedes_the_rollback_record_and_asks_for_a_new_plan(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        before = scene.current()
        scene.catalog.fail_next_update_with_conflict()

        refuse_to_apply(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.SUPERSEDED
        assert scene.find(change.id) == change
        assert scene.current() == before
        assert scene.sink.published == ()

    def test_supersedes_an_interrupted_rollback_when_the_restore_conflicts(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        interrupt(scene, change, crash_before_restoring)
        scene.catalog.fail_next_update_with_conflict()

        refuse_to_apply(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.SUPERSEDED
        assert scene.find(change.id) == change
        assert scene.sink.published == ()

    def test_names_the_table_in_the_refusal(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.fail_next_update_with_conflict()

        refusal = refuse_to_apply(scene, change)

        assert scene.ref.qualified_name in str(refusal)


class TestMissingTable:
    def test_supersedes_an_interrupted_rollback(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        interrupt(scene, change, crash_before_restoring)
        scene.catalog.is_vanished = True
        scene.catalog.restore_calls = 0

        refuse_to_apply(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.SUPERSEDED
        assert scene.find(change.id) == change
        assert scene.catalog.restore_calls == 0
        assert scene.sink.published == ()

    def test_planning_does_not_write_anything(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        interrupt(scene, change, crash_before_restoring)
        scene.catalog.is_vanished = True
        before = scene.observe()
        scene.journal.clear()

        with pytest.raises(RollbackError):
            scene.plan(change.id)

        assert scene.journal.entries == []
        assert scene.observe() == before
        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLYING


class TestInterference:
    @pytest.mark.parametrize("status", INTERFERING_STATUSES)
    @pytest.mark.parametrize("how", INTERRUPTIONS)
    def test_supersedes_the_rollback_when_another_change_followed_it(
        self, status: ChangeStatus, how: Interruption
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, how)
        scene.clock.advance(ONE_HOUR)
        interferer = scene.seed_change(LATER_ID, status)
        scene.catalog.restore_calls = 0

        refusal = refuse_to_apply(scene, change)

        assert "before the rollback landed" in str(refusal)
        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.SUPERSEDED
        assert scene.find(LATER_ID) == interferer
        assert scene.find(change.id) == change
        assert scene.catalog.restore_calls == 0
        assert scene.sink.published == ()

    @pytest.mark.parametrize("status", HARMLESS_STATUSES)
    def test_carries_on_when_the_later_change_is_not_a_landed_change(
        self, status: ChangeStatus
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, crash_before_restoring)
        scene.clock.advance(ONE_HOUR)
        harmless = scene.seed_change(LATER_ID, status)

        scene.apply(change.id)

        assert_completed(scene, change)
        assert scene.find(LATER_ID) == harmless

    def test_carries_on_when_a_rolled_back_change_has_the_instant_of_the_record(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, crash_before_restoring)
        staged = scene.rollback_of(change)
        assert staged is not None
        simultaneous = scene.seed_change(
            LATER_ID, ChangeStatus.ROLLED_BACK, at=staged.created_at
        )

        scene.apply(change.id)

        assert_completed(scene, change)
        assert scene.find(LATER_ID) == simultaneous

    def test_carries_on_when_a_change_landed_between_the_original_and_the_record(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        between = scene.seed_change(LATER_ID, ChangeStatus.ROLLED_BACK)
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, crash_before_restoring)

        scene.apply(change.id)

        assert_completed(scene, change)
        assert scene.find(LATER_ID) == between

    def test_carries_on_when_a_later_change_belongs_to_another_table(self) -> None:
        scene = RollbackScene(configured=(CONTRACT, RATES_CONTRACT))
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, crash_before_restoring)
        scene.clock.advance(ONE_HOUR)
        scene.seed_change(LATER_ID, ChangeStatus.APPLIED, table=RATES)

        scene.apply(change.id)

        assert_completed(scene, change)

    def test_prefers_the_interference_over_a_landed_restore(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        interrupt(scene, change, crash_after_restoring)
        scene.clock.advance(ONE_HOUR)
        scene.seed_change(LATER_ID, ChangeStatus.APPLIED)

        refuse_to_apply(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.SUPERSEDED
        assert scene.status_of(change.id) is ChangeStatus.APPLIED


class TestFreshAttemptAfterSupersession:
    @pytest.mark.parametrize("supersede", SUPERSESSIONS)
    def test_completes_in_the_row_of_the_superseded_record(
        self, supersede: Supersession
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        supersede(scene, change)
        superseded = scene.rollback_of(change)
        assert superseded is not None
        assert superseded.status is ChangeStatus.SUPERSEDED
        scene.clock.advance(ONE_HOUR)
        before = scene.current()

        scene.apply(change.id)

        assert scene.row_ids().count(rollback_id_of(change)) == 1
        assert scene.rollback_of(change) == rollback_record_for(
            change, before, ChangeStatus.APPLIED, superseded.created_at
        )
        assert_completed(scene, change)

    @pytest.mark.parametrize("supersede", SUPERSESSIONS)
    def test_restores_the_table_and_publishes_one_event(
        self, supersede: Supersession
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        supersede(scene, change)
        superseded = scene.rollback_of(change)
        assert superseded is not None
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        expected = rollback_event_for(
            change, before, scene.current(), superseded.created_at
        )
        assert scene.sink.published == (scene.envelope_of(expected),)
        assert scene.catalog.restore_calls == 1

    @pytest.mark.parametrize("supersede", SUPERSESSIONS)
    def test_stages_before_the_restore_like_any_fresh_attempt(
        self, supersede: Supersession
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        supersede(scene, change)
        scene.clock.advance(ONE_HOUR)
        scene.journal.clear()

        scene.apply(change.id)

        rollback_id = rollback_id_of(change)
        assert scene.journal.entries == [
            f"record:{rollback_id}:applying",
            "restore",
            f"publish:{scene.event_id_of(change)}",
            f"record:{rollback_id}:applied",
            f"record:{change.id}:rolled_back",
        ]

    def test_can_be_superseded_again(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        supersede_through_a_conflict(scene, change)
        scene.clock.advance(ONE_HOUR)
        supersede_through_a_conflict(scene, change)

        scene.apply(change.id)

        assert scene.row_ids().count(rollback_id_of(change)) == 1
        assert_completed(scene, change)
