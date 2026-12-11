import pytest
from crawlio.application.rollback import RollbackError
from crawlio.domain.state import ChangeStatus

from .rollback_fixtures import (
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    ONE_HOUR,
    RollbackScene,
    rollback_id_of,
    rollback_record_for,
)

INGEST_ID = "ingest-change"


def land_an_ingest_change(scene: RollbackScene) -> None:
    scene.clock.advance(ONE_HOUR)
    scene.evolve(INGEST_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)


class TestAChangeLandingAfterTheScreening:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.clock.advance(ONE_HOUR)
        self.scene.interlude.arm(self.ingest_lands)

    def ingest_lands(self) -> None:
        land_an_ingest_change(self.scene)

    def rollback_is_refused(self) -> None:
        with pytest.raises(RollbackError):
            self.scene.apply(self.change.id)

    def test_refuses_to_restore_over_the_change_that_landed(self) -> None:
        self.rollback_is_refused()

        assert self.scene.current().schema == INVENTORY_WITH_QUANTITY_AND_PRICE

    def test_keeps_the_ingest_change_as_it_was(self) -> None:
        self.rollback_is_refused()

        ingest = self.scene.find(INGEST_ID)
        assert ingest is not None
        assert ingest.status is ChangeStatus.APPLIED

    def test_supersedes_the_rollback_record_and_keeps_the_change_applied(self) -> None:
        self.rollback_is_refused()

        assert (
            self.scene.status_of(rollback_id_of(self.change)) is ChangeStatus.SUPERSEDED
        )
        assert self.scene.status_of(self.change.id) is ChangeStatus.APPLIED
        assert self.scene.row_ids().count(rollback_id_of(self.change)) == 1

    def test_publishes_no_event(self) -> None:
        self.rollback_is_refused()

        assert self.scene.sink.published == ()


class TestAChangeLandingBeforeAResumedRestore:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.scene.catalog.crash_before_restore = True
        self.scene.interrupted_apply(self.change.id)
        self.scene.clock.advance(ONE_HOUR)
        self.scene.interlude.arm(self.ingest_lands)

    def ingest_lands(self) -> None:
        land_an_ingest_change(self.scene)

    def test_refuses_to_restore_over_the_change_that_landed(self) -> None:
        with pytest.raises(RollbackError):
            self.scene.apply(self.change.id)

        assert self.scene.current().schema == INVENTORY_WITH_QUANTITY_AND_PRICE
        assert (
            self.scene.status_of(rollback_id_of(self.change)) is ChangeStatus.SUPERSEDED
        )
        assert self.scene.sink.published == ()


class TestTwoAttemptsClaimingTheSameRollback:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.change = self.scene.evolve()
        self.before = self.scene.current()
        self.claim = rollback_record_for(
            self.change, self.before, ChangeStatus.APPLYING, self.scene.clock.now()
        )
        self.scene.interlude.arm(self.rival_claims_the_rollback)
        self.scene.journal.clear()

    def rival_claims_the_rollback(self) -> None:
        self.scene.state.seed(self.claim)

    def lose_the_race(self) -> str:
        with pytest.raises(RollbackError) as refusal:
            self.scene.apply(self.change.id)

        return str(refusal.value)

    def test_says_that_a_rollback_of_the_change_is_already_in_progress(self) -> None:
        message = self.lose_the_race()

        assert "already in progress" in message
        assert "rerun" in message

    def test_only_tries_to_add_the_rollback_record(self) -> None:
        self.lose_the_race()

        assert self.scene.journal.entries == [
            f"add:{rollback_id_of(self.change)}:applying"
        ]

    def test_leaves_the_claim_of_the_rival_as_the_only_record(self) -> None:
        self.lose_the_race()

        assert self.scene.row_ids().count(rollback_id_of(self.change)) == 1
        assert self.scene.rollback_of(self.change) == self.claim

    def test_writes_nothing_to_the_catalog_or_the_sink(self) -> None:
        self.lose_the_race()

        assert self.scene.catalog.restore_calls == 0
        assert self.scene.current() == self.before
        assert self.scene.sink.published == ()
        assert self.scene.status_of(self.change.id) is ChangeStatus.APPLIED

    def test_rerunning_apply_resumes_the_claimed_rollback(self) -> None:
        self.lose_the_race()

        self.scene.apply(self.change.id)

        assert self.scene.catalog.restore_calls == 1
        self.scene.assert_rolled_back_once(self.change)
