from dataclasses import dataclass

import pytest
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .rollback_fixtures import (
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    ONE_HOUR,
    RollbackScene,
    rollback_id_of,
)

INGEST_ID = "ingest-change"
LANDED_STATUSES = (ChangeStatus.APPLIED, ChangeStatus.APPLYING)


@dataclass(frozen=True, slots=True)
class Aftermath:
    scene: RollbackScene
    change: ChangeRecord
    rollback: ChangeRecord
    ingest: ChangeRecord


def ingest_lands_after_the_rollback_was_applied(status: ChangeStatus) -> Aftermath:
    scene = RollbackScene()
    change = scene.evolve()
    scene.state.crash_before_recording(change.id, ChangeStatus.ROLLED_BACK)
    scene.interrupted_apply(change.id)
    rollback = scene.rollback_of(change)
    assert rollback is not None
    assert rollback.status is ChangeStatus.APPLIED
    scene.clock.advance(ONE_HOUR)
    ingest = scene.evolve(INGEST_ID, INVENTORY_WITH_QUANTITY_AND_PRICE, status)
    scene.journal.clear()
    scene.catalog.restore_calls = 0

    return Aftermath(scene, change, rollback, ingest)


@pytest.mark.parametrize("ingest_status", LANDED_STATUSES)
class TestFinishingARollbackWhoseRestoreAlreadyLanded:
    def test_marks_the_original_rolled_back_although_an_ingest_change_followed(
        self, ingest_status: ChangeStatus
    ) -> None:
        aftermath = ingest_lands_after_the_rollback_was_applied(ingest_status)

        aftermath.scene.apply(aftermath.change.id)

        assert aftermath.scene.find(aftermath.change.id) == (
            aftermath.change.with_status(ChangeStatus.ROLLED_BACK)
        )

    def test_writes_nothing_but_the_original_record(
        self, ingest_status: ChangeStatus
    ) -> None:
        aftermath = ingest_lands_after_the_rollback_was_applied(ingest_status)

        aftermath.scene.apply(aftermath.change.id)

        assert aftermath.scene.journal.entries == [
            f"record:{aftermath.change.id}:rolled_back"
        ]
        assert aftermath.scene.rollback_of(aftermath.change) == aftermath.rollback
        assert aftermath.scene.find(INGEST_ID) == aftermath.ingest

    def test_neither_restores_the_table_nor_publishes_an_event(
        self, ingest_status: ChangeStatus
    ) -> None:
        aftermath = ingest_lands_after_the_rollback_was_applied(ingest_status)
        table_before = aftermath.scene.current()
        published_before = aftermath.scene.sink.published
        attempts_before = list(aftermath.scene.sink.attempts)

        aftermath.scene.apply(aftermath.change.id)

        assert aftermath.scene.catalog.restore_calls == 0
        assert aftermath.scene.current() == table_before
        assert aftermath.scene.sink.published == published_before
        assert aftermath.scene.sink.attempts == attempts_before

    def test_leaves_one_record_for_the_rollback_and_one_for_the_ingest_change(
        self, ingest_status: ChangeStatus
    ) -> None:
        aftermath = ingest_lands_after_the_rollback_was_applied(ingest_status)

        aftermath.scene.apply(aftermath.change.id)

        assert aftermath.scene.row_ids() == sorted(
            [aftermath.change.id, rollback_id_of(aftermath.change), INGEST_ID]
        )
