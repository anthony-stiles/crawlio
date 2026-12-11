from contextlib import suppress
from dataclasses import dataclass, replace

import pytest
from crawlio.application.rollback import RollbackError
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import INVENTORY_SCHEMA
from .rollback_fixtures import (
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    LATER_ID,
    ONE_HOUR,
    ORIGINAL_ID,
    Moment,
    RollbackScene,
    rollback_event_for,
    rollback_id_of,
)

INGEST_ID = "ingest-change"


class TestAResumeThatReadTheCatalogBeforeFetchingTheIntent:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.first = self.scene.evolve(ORIGINAL_ID)
        self.scene.clock.advance(ONE_HOUR)
        self.second = self.scene.evolve(LATER_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
        self.scene.clock.advance(ONE_HOUR)
        self.tables_when_staged: list[CatalogTable] = []
        self.restores_before_resuming: list[int] = []
        self.scene.interlude.arm(self.another_attempt_stages, Moment.AFTER_CATALOG_READ)

    def another_attempt_stages(self) -> None:
        self.scene.apply(self.second.id)
        self.scene.clock.advance(ONE_HOUR)
        self.scene.catalog.crash_before_restore = True
        self.scene.interrupted_apply(self.first.id)
        self.tables_when_staged.append(self.scene.current())
        self.restores_before_resuming.append(self.scene.catalog.restore_calls)

    def test_restores_the_snapshot_of_the_change_before_finishing(self) -> None:
        self.scene.apply(self.first.id)

        assert self.scene.current().schema == INVENTORY_SCHEMA

    def test_restores_the_table_exactly_once_for_the_resumed_rollback(self) -> None:
        self.scene.apply(self.first.id)

        assert self.scene.catalog.restore_calls == self.restores_before_resuming[0] + 1

    def test_finishes_the_rollback_and_marks_the_change_rolled_back(self) -> None:
        self.scene.apply(self.first.id)

        assert self.scene.status_of(self.first.id) is ChangeStatus.ROLLED_BACK
        assert self.scene.status_of(rollback_id_of(self.first)) is ChangeStatus.APPLIED

    def test_publishes_an_event_that_describes_the_restored_table(self) -> None:
        self.scene.apply(self.first.id)

        staged = self.scene.rollback_of(self.first)
        assert staged is not None
        expected = rollback_event_for(
            self.first,
            self.tables_when_staged[0],
            replace(self.tables_when_staged[0], schema=INVENTORY_SCHEMA),
            staged.created_at,
        )
        assert self.scene.sink.published[-1] == self.scene.envelope_of(expected)


class TestAResumeThatReadTheCatalogBeforeTheRestoreLanded:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.clock.advance(ONE_HOUR)
        self.scene.interlude.arm(
            self.another_attempt_restores, Moment.AFTER_CATALOG_READ
        )

    def another_attempt_restores(self) -> None:
        self.scene.catalog.crash_after_restore = True
        self.scene.interrupted_apply(self.change.id)

    def test_finishes_the_rollback_that_already_restored_the_table(self) -> None:
        self.scene.apply(self.change.id)

        self.scene.assert_rolled_back_once(self.change)

    def test_does_not_restore_the_table_a_second_time(self) -> None:
        self.scene.apply(self.change.id)

        assert self.scene.catalog.restore_calls == 1


@dataclass(frozen=True, slots=True)
class FinishedRollback:
    intent: ChangeRecord
    table: CatalogTable
    publications: tuple[tuple[str, ...], ...]


class TestALosingAttemptThatFindsTheRollbackAlreadyFinished:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.clock.advance(ONE_HOUR)
        self.finished: list[FinishedRollback] = []
        self.scene.interlude.arm(self.another_attempt_finishes, Moment.BEFORE_RESTORE)

    def another_attempt_finishes(self) -> None:
        self.scene.state.crash_before_recording(
            self.change.id, ChangeStatus.ROLLED_BACK
        )
        self.scene.interrupted_apply(self.change.id)
        intent = self.scene.rollback_of(self.change)
        assert intent is not None
        assert intent.status is ChangeStatus.APPLIED
        self.scene.clock.advance(ONE_HOUR)
        self.scene.evolve(INGEST_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
        self.finished.append(
            FinishedRollback(
                intent, self.scene.current(), tuple(self.scene.sink.attempts)
            )
        )

    def attempt_until_settled(self) -> None:
        with suppress(RollbackError):
            self.scene.apply(self.change.id)
        with suppress(RollbackError):
            self.scene.apply(self.change.id)

    def test_keeps_the_finished_rollback_record_applied(self) -> None:
        self.attempt_until_settled()

        assert self.scene.rollback_of(self.change) == self.finished[0].intent

    def test_marks_the_change_rolled_back_despite_the_later_ingest_change(
        self,
    ) -> None:
        self.attempt_until_settled()

        assert self.scene.status_of(self.change.id) is ChangeStatus.ROLLED_BACK
        assert self.scene.row_ids() == sorted(
            [self.change.id, rollback_id_of(self.change), INGEST_ID]
        )

    def test_neither_writes_to_the_catalog_nor_publishes_a_second_event(self) -> None:
        self.attempt_until_settled()

        assert self.scene.current() == self.finished[0].table
        assert tuple(self.scene.sink.attempts) == self.finished[0].publications
        assert len(self.scene.sink.published) == 1


@dataclass(frozen=True, slots=True)
class NewerAttempt:
    intent: ChangeRecord
    table: CatalogTable


class TestALosingAttemptThatFindsANewerAttemptsIntent:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.clock.advance(ONE_HOUR)
        self.newer_attempts: list[NewerAttempt] = []
        self.scene.interlude.arm(self.two_newer_attempts_run, Moment.BEFORE_RESTORE)

    def two_newer_attempts_run(self) -> None:
        self.scene.interlude.arm(
            self.table_is_altered_outside_crawlio, Moment.BEFORE_RESTORE
        )
        with pytest.raises(RollbackError):
            self.scene.apply(self.change.id)
        assert (
            self.scene.status_of(rollback_id_of(self.change)) is ChangeStatus.SUPERSEDED
        )
        self.scene.catalog.crash_after_restore = True
        self.scene.interrupted_apply(self.change.id)
        intent = self.scene.rollback_of(self.change)
        assert intent is not None
        assert intent.status is ChangeStatus.APPLYING
        self.newer_attempts.append(NewerAttempt(intent, self.scene.current()))

    def table_is_altered_outside_crawlio(self) -> None:
        self.scene.catalog.update_schema(
            self.scene.current(), INVENTORY_WITH_QUANTITY_AND_PRICE
        )

    def lose_the_race(self) -> None:
        with pytest.raises(RollbackError):
            self.scene.apply(self.change.id)

    def test_leaves_the_intent_of_the_newer_attempt_untouched(self) -> None:
        self.lose_the_race()

        assert self.scene.rollback_of(self.change) == self.newer_attempts[0].intent

    def test_leaves_the_table_as_the_newer_attempt_restored_it(self) -> None:
        self.lose_the_race()

        assert self.scene.current() == self.newer_attempts[0].table

    def test_the_next_retry_only_publishes_and_finalizes(self) -> None:
        self.lose_the_race()
        restores_so_far = self.scene.catalog.restore_calls

        self.scene.apply(self.change.id)

        assert self.scene.catalog.restore_calls == restores_so_far
        self.scene.assert_rolled_back_once(self.change)
