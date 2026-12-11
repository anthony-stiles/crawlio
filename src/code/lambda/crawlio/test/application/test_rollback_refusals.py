from collections.abc import Callable
from dataclasses import replace

import pytest
from crawlio.application.rollback import RollbackError, RollbackPlan
from crawlio.domain.state import ChangeStatus

from .application_fixtures import INVENTORY_SCHEMA
from .rollback_fixtures import (
    CONTRACT,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    LATER_ID,
    ONE_HOUR,
    ORIGINAL_ID,
    RATES,
    RATES_CONTRACT,
    RollbackScene,
    rollback_id_of,
)

ScenePlanner = Callable[[RollbackScene, str], RollbackPlan]


def plan_on(scene: RollbackScene, change_id: str) -> RollbackPlan:
    return scene.plan(change_id)


def apply_on(scene: RollbackScene, change_id: str) -> RollbackPlan:
    return scene.apply(change_id)


OPERATIONS = [pytest.param(plan_on, id="plan"), pytest.param(apply_on, id="apply")]
NON_APPLIED_STATUSES = tuple(
    status for status in ChangeStatus if status is not ChangeStatus.APPLIED
)
BLOCKING_STATUSES = (ChangeStatus.APPLIED, ChangeStatus.APPLYING)
NON_BLOCKING_STATUSES = (
    ChangeStatus.PROPOSED,
    ChangeStatus.APPROVED,
    ChangeStatus.QUARANTINED,
    ChangeStatus.REJECTED,
    ChangeStatus.SUPERSEDED,
    ChangeStatus.ROLLED_BACK,
)


def refusal_of(scene: RollbackScene, operation: ScenePlanner, change_id: str) -> str:
    before = scene.observe()
    scene.journal.clear()

    with pytest.raises(RollbackError) as refusal:
        operation(scene, change_id)

    assert scene.journal.entries == []
    assert scene.observe() == before

    return str(refusal.value)


def scene_with_two_applied_changes() -> RollbackScene:
    scene = RollbackScene()
    scene.evolve(ORIGINAL_ID)
    scene.clock.advance(ONE_HOUR)
    scene.evolve(LATER_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
    scene.clock.advance(ONE_HOUR)

    return scene


@pytest.mark.parametrize("operation", OPERATIONS)
class TestRefusalsAboutTheRequest:
    def test_refuses_a_table_that_is_not_in_the_config(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene(configured=(RATES_CONTRACT,))
        change = scene.evolve()

        message = refusal_of(scene, operation, change.id)

        assert scene.ref.qualified_name in message

    def test_refuses_an_unknown_change_id(self, operation: ScenePlanner) -> None:
        scene = RollbackScene()
        scene.evolve()

        message = refusal_of(scene, operation, "change-404")

        assert "change-404" in message

    @pytest.mark.parametrize("status", NON_APPLIED_STATUSES)
    def test_refuses_a_change_that_is_not_applied(
        self, operation: ScenePlanner, status: ChangeStatus
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve(status=status)

        message = refusal_of(scene, operation, change.id)

        assert status.value in message
        assert "only applied changes" in message

    def test_refuses_a_change_without_a_previous_snapshot(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.state.seed(replace(change, previous_snapshot=None))

        message = refusal_of(scene, operation, change.id)

        assert "no previous snapshot" in message

    def test_refuses_a_table_that_is_not_in_the_catalog(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.is_vanished = True

        message = refusal_of(scene, operation, change.id)

        assert scene.ref.qualified_name in message


@pytest.mark.parametrize("operation", OPERATIONS)
class TestRefusalOfARollbackRecord:
    def test_refuses_the_record_of_a_finished_rollback(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.apply(change.id)

        message = refusal_of(scene, operation, rollback_id_of(change))

        assert change.id in message
        assert "cannot be rolled back" in message

    def test_refuses_the_record_of_an_interrupted_rollback(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.crash_after_restore = True
        scene.interrupted_apply(change.id)

        refusal_of(scene, operation, rollback_id_of(change))


@pytest.mark.parametrize("operation", OPERATIONS)
class TestRefusalOfAChangeFollowedByAnotherChange:
    @pytest.mark.parametrize("status", BLOCKING_STATUSES)
    def test_refuses_when_a_later_change_is_applied_or_applying(
        self, operation: ScenePlanner, status: ChangeStatus
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.seed_change(LATER_ID, status)

        message = refusal_of(scene, operation, change.id)

        assert LATER_ID in message
        assert "first" in message

    def test_names_every_blocking_change(self, operation: ScenePlanner) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.seed_change("change-3", ChangeStatus.APPLIED)
        scene.clock.advance(ONE_HOUR)
        scene.seed_change("change-4", ChangeStatus.APPLYING)

        message = refusal_of(scene, operation, change.id)

        assert "change-3" in message
        assert "change-4" in message

    def test_names_the_rollback_record_of_a_change_that_is_still_applied(
        self, operation: ScenePlanner
    ) -> None:
        scene = scene_with_two_applied_changes()
        later = scene.find(LATER_ID)
        assert later is not None
        scene.state.crash_before_recording(later.id, ChangeStatus.ROLLED_BACK)
        scene.interrupted_apply(later.id)

        message = refusal_of(scene, operation, ORIGINAL_ID)

        assert LATER_ID in message
        assert rollback_id_of(later) in message

    def test_refuses_while_the_rollback_of_the_later_change_is_unfinished(
        self, operation: ScenePlanner
    ) -> None:
        scene = scene_with_two_applied_changes()
        scene.catalog.crash_after_restore = True
        scene.interrupted_apply(LATER_ID)

        message = refusal_of(scene, operation, ORIGINAL_ID)

        assert LATER_ID in message

    @pytest.mark.parametrize("status", NON_BLOCKING_STATUSES)
    def test_allows_it_when_the_later_change_is_in_another_status(
        self, operation: ScenePlanner, status: ChangeStatus
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.seed_change(LATER_ID, status)

        plan = operation(scene, change.id)

        assert plan.change == change

    def test_allows_it_when_another_applied_change_has_the_same_instant(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.seed_change(LATER_ID, ChangeStatus.APPLIED, at=change.created_at)

        plan = operation(scene, change.id)

        assert plan.change == change

    def test_allows_it_when_another_applied_change_is_older(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        scene.evolve(ORIGINAL_ID)
        scene.clock.advance(ONE_HOUR)
        newer = scene.evolve(LATER_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)

        plan = operation(scene, newer.id)

        assert plan.change == newer

    def test_allows_it_when_the_later_change_belongs_to_another_table(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene(configured=(CONTRACT, RATES_CONTRACT))
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.seed_change(LATER_ID, ChangeStatus.APPLIED, table=RATES)

        plan = operation(scene, change.id)

        assert plan.change == change


class TestRollingBackInReverseOrder:
    def test_allows_the_earlier_change_once_the_later_one_was_rolled_back(
        self,
    ) -> None:
        scene = scene_with_two_applied_changes()
        scene.apply(LATER_ID)
        scene.clock.advance(ONE_HOUR)

        plan = scene.plan(ORIGINAL_ID)

        assert plan.change.id == ORIGINAL_ID

    def test_restores_the_original_schema_after_both_rollbacks(self) -> None:
        scene = scene_with_two_applied_changes()
        scene.apply(LATER_ID)
        scene.clock.advance(ONE_HOUR)

        scene.apply(ORIGINAL_ID)

        assert scene.current().schema == INVENTORY_SCHEMA
        assert scene.status_of(ORIGINAL_ID) is ChangeStatus.ROLLED_BACK
        assert scene.status_of(LATER_ID) is ChangeStatus.ROLLED_BACK

    def test_still_refuses_the_earlier_change_before_the_later_one_is_rolled_back(
        self,
    ) -> None:
        scene = scene_with_two_applied_changes()

        message = refusal_of(scene, apply_on, ORIGINAL_ID)

        assert LATER_ID in message

    def test_the_rollback_of_the_earlier_change_waits_for_a_later_rollback(
        self,
    ) -> None:
        scene = scene_with_two_applied_changes()
        scene.apply(LATER_ID)
        scene.clock.advance(ONE_HOUR)
        scene.evolve("change-3", INVENTORY_WITH_QUANTITY_AND_PRICE)

        message = refusal_of(scene, apply_on, ORIGINAL_ID)

        assert "change-3" in message


@pytest.mark.parametrize("operation", OPERATIONS)
class TestOwnRollbackRecordDoesNotBlock:
    def test_allows_the_change_after_an_interrupted_rollback(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.catalog.crash_after_restore = True
        scene.interrupted_apply(change.id)

        plan = operation(scene, change.id)

        assert plan.change.id == change.id

    def test_allows_the_change_when_only_the_last_finalize_write_is_missing(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        scene.state.crash_before_recording(change.id, ChangeStatus.ROLLED_BACK)
        scene.interrupted_apply(change.id)

        plan = operation(scene, change.id)

        assert plan.change.id == change.id

    def test_refuses_the_change_once_it_is_rolled_back(
        self, operation: ScenePlanner
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.apply(change.id)

        message = refusal_of(scene, operation, change.id)

        assert "only applied changes" in message
