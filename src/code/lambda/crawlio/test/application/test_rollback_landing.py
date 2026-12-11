import pytest
from crawlio.domain.events import EventOrigin, SchemaChangeCause
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
)
from .provenance_fixtures import (
    crash_after_restoring,
    crash_before_restoring,
    external_write,
    operator_provenance,
    overwrite_stamp,
    provenance_of_envelope,
    refusal_of_apply,
    rollback_envelopes,
    stamped_evolve,
    stamped_write,
)
from .refresh_fixtures import INVENTORY_WITH_PRICE
from .rollback_fixtures import (
    FIVE_MINUTES,
    INVENTORY_WITH_QUANTITY_AND_PRICE,
    LATER_ID,
    ONE_HOUR,
    OPERATOR_CORRELATION_ID,
    RollbackScene,
    rollback_id_of,
)

SECOND_CORRELATION_ID = "operator-session-8"
LANDED_AFTERWARDS = (ChangeStatus.APPLYING, ChangeStatus.APPLIED)
UNKNOWN_STAMPS = [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("  ", id="blank"),
]


class TestARestoreThatLanded:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.original = stamped_evolve(self.scene)
        self.scene.clock.advance(ONE_HOUR)
        crash_after_restoring(self.scene, self.original.id)
        self.scene.clock.advance(ONE_HOUR)

    def test_starts_with_the_table_stamped_by_the_rollback(self) -> None:
        assert self.scene.current().schema == INVENTORY_SCHEMA
        assert self.scene.current().change_id == rollback_id_of(self.original)
        assert self.scene.status_of(rollback_id_of(self.original)) is (
            ChangeStatus.APPLYING
        )

    def test_completes_without_restoring_again(self) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.catalog.restore_calls == 1
        self.scene.assert_rolled_back_once(self.original)

    @pytest.mark.parametrize("status", LANDED_AFTERWARDS)
    def test_completes_even_when_a_later_record_would_block_a_new_rollback(
        self, status: ChangeStatus
    ) -> None:
        later = self.scene.seed_change(LATER_ID, status)

        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.status_of(rollback_id_of(self.original)) is (
            ChangeStatus.APPLIED
        )
        assert self.scene.status_of(self.original.id) is ChangeStatus.ROLLED_BACK
        assert self.scene.find(LATER_ID) == later
        assert self.scene.catalog.restore_calls == 1
        assert len(rollback_envelopes(self.scene)) == 1


class TestAChangeEvolvedOnTopOfALandedRollback:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.original = stamped_evolve(self.scene)
        self.rollback_id = rollback_id_of(self.original)
        self.scene.clock.advance(ONE_HOUR)
        crash_after_restoring(self.scene, self.original.id)
        self.scene.clock.advance(ONE_HOUR)
        self.chained = stamped_evolve(self.scene, LATER_ID, INVENTORY_WITH_PRICE)
        self.scene.clock.advance(ONE_HOUR)

    def test_chains_the_later_change_from_the_rollback(self) -> None:
        assert self.chained.base_change_id == self.rollback_id
        assert self.scene.current().change_id == LATER_ID
        assert self.scene.current().schema == INVENTORY_WITH_PRICE

    def test_completes_the_rollback_and_the_original_without_touching_the_table(
        self,
    ) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.status_of(self.rollback_id) is ChangeStatus.APPLIED
        assert self.scene.status_of(self.original.id) is ChangeStatus.ROLLED_BACK
        assert self.scene.find(LATER_ID) == self.chained
        assert self.scene.catalog.restore_calls == 1
        assert self.scene.current().schema == INVENTORY_WITH_PRICE

    def test_publishes_one_rollback_event_with_the_correlation_id_of_the_first_apply(
        self,
    ) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(self.scene)
        assert envelope.detail["changeId"] == self.rollback_id
        assert envelope.detail["cause"] == SchemaChangeCause.ROLLBACK.value
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == OPERATOR_CORRELATION_ID
        assert provenance_of_envelope(envelope) == operator_provenance(
            self.scene.contract
        )

    def test_publishes_the_exact_fingerprints_of_the_rollback(self) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(self.scene)
        assert envelope.detail["previousFingerprint"] == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()


class TestARestoreThatDidNotLandOnTheStagedVersion:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.original = stamped_evolve(self.scene)
        self.scene.clock.advance(ONE_HOUR)
        crash_before_restoring(self.scene, self.original.id)
        self.scene.clock.advance(ONE_HOUR)

    def test_restores_now_and_completes(self) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.catalog.restore_calls == 2
        self.scene.assert_rolled_back_once(self.original)

    def test_refuses_while_a_later_landed_change_follows_the_original(self) -> None:
        later = self.scene.seed_change(LATER_ID, ChangeStatus.APPLIED)

        refusal = refusal_of_apply(self.scene, self.original.id, SECOND_CORRELATION_ID)

        assert f"followed by changes ['{LATER_ID}']" in str(refusal)
        assert self.scene.status_of(rollback_id_of(self.original)) is (
            ChangeStatus.APPLYING
        )
        assert self.scene.find(LATER_ID) == later
        assert self.scene.catalog.restore_calls == 1
        assert self.scene.sink.published == ()


class TestARestoreThatDidNotLandAndTheTableMoved:
    @pytest.mark.parametrize("has_record", [True, False])
    def test_supersedes_the_rollback_and_leaves_the_table_alone(
        self, has_record: bool
    ) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        scene.clock.advance(ONE_HOUR)
        crash_before_restoring(scene, original.id)
        scene.clock.advance(ONE_HOUR)
        if has_record:
            stamped_evolve(scene, LATER_ID, INVENTORY_WITH_QUANTITY_AND_PRICE)
        else:
            stamped_write(scene, INVENTORY_WITH_QUANTITY_AND_PRICE, LATER_ID)

        refusal = refusal_of_apply(scene, original.id, SECOND_CORRELATION_ID)

        assert "changed before the rollback landed" in str(refusal)
        assert scene.status_of(rollback_id_of(original)) is ChangeStatus.SUPERSEDED
        assert scene.find(original.id) == original
        assert scene.catalog.restore_calls == 1
        assert scene.current().schema == INVENTORY_WITH_QUANTITY_AND_PRICE
        assert scene.sink.published == ()


class TestAnUnknownStampAtTheStagedVersion:
    @pytest.mark.parametrize("stamp", UNKNOWN_STAMPS)
    def test_restores_now_and_completes(self, stamp: str | None) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        overwrite_stamp(scene, stamp)
        scene.clock.advance(ONE_HOUR)
        crash_before_restoring(scene, original.id)
        scene.clock.advance(ONE_HOUR)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        assert scene.catalog.restore_calls == 2
        scene.assert_rolled_back_once(original)


class TestAnUnknownStampAtAnotherVersion:
    @pytest.mark.parametrize("stamp", UNKNOWN_STAMPS)
    def test_treats_the_restore_as_landed_and_completes(
        self, stamp: str | None
    ) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        scene.clock.advance(ONE_HOUR)
        crash_before_restoring(scene, original.id)
        scene.clock.advance(ONE_HOUR)
        external_write(scene, INVENTORY_WITH_QUANTITY_AND_PRICE, stamp)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        assert scene.catalog.restore_calls == 1
        assert scene.current().schema == INVENTORY_WITH_QUANTITY_AND_PRICE
        assert scene.status_of(rollback_id_of(original)) is ChangeStatus.APPLIED
        assert scene.status_of(original.id) is ChangeStatus.ROLLED_BACK
        assert len(rollback_envelopes(scene)) == 1


class TestARestagedRollbackAmongUnrelatedChanges:
    def setup_method(self) -> None:
        self.scene = RollbackScene()
        self.earlier = self.scene.seed_change("change-0", ChangeStatus.APPLIED)
        self.scene.clock.advance(ONE_HOUR)
        self.original = stamped_evolve(self.scene)
        self.rollback_id = rollback_id_of(self.original)
        self.scene.clock.advance(ONE_HOUR)
        self.scene.catalog.fail_next_update_with_conflict()
        refusal_of_apply(self.scene, self.original.id)
        self.superseded = self.scene.find(self.rollback_id)
        self.scene.clock.advance(FIVE_MINUTES)
        self.unrelated = self.scene.seed_change(LATER_ID, ChangeStatus.ROLLED_BACK)
        self.scene.clock.advance(FIVE_MINUTES)
        crash_before_restoring(self.scene, self.original.id)
        self.scene.clock.advance(FIVE_MINUTES)
        self.scene.catalog.restore_calls = 0

    def test_starts_with_the_restaged_record_applying_among_newer_changes(
        self,
    ) -> None:
        restaged = self.scene.find(self.rollback_id)
        assert self.superseded is not None
        assert self.superseded.status is ChangeStatus.SUPERSEDED
        assert restaged is not None
        assert restaged.status is ChangeStatus.APPLYING
        assert self.unrelated.created_at > self.superseded.created_at

    def test_decides_by_the_stamp_and_the_version_and_completes(self) -> None:
        self.scene.apply(self.original.id, SECOND_CORRELATION_ID)

        assert self.scene.catalog.restore_calls == 1
        assert self.scene.current().schema == INVENTORY_SCHEMA
        assert self.scene.status_of(self.rollback_id) is ChangeStatus.APPLIED
        assert self.scene.status_of(self.original.id) is ChangeStatus.ROLLED_BACK
        assert self.scene.find(LATER_ID) == self.unrelated
        assert self.scene.find(self.earlier.id) == self.earlier
        assert len(rollback_envelopes(self.scene)) == 1


class TestASupersededRollbackWhoseRestoreLanded:
    @pytest.mark.parametrize(
        "chained",
        [
            pytest.param(False, id="the-stamp-is-the-rollback"),
            pytest.param(True, id="a-change-is-chained-on-the-rollback"),
        ],
    )
    def test_completes_it_in_place_without_staging_again(self, chained: bool) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        rollback_id = rollback_id_of(original)
        scene.clock.advance(ONE_HOUR)
        crash_after_restoring(scene, original.id)
        staged = scene.find(rollback_id)
        assert staged is not None
        scene.state.seed(staged.with_status(ChangeStatus.SUPERSEDED))
        scene.clock.advance(ONE_HOUR)
        if chained:
            stamped_evolve(scene, LATER_ID, INVENTORY_WITH_PRICE)
            scene.clock.advance(ONE_HOUR)
        scene.catalog.restore_calls = 0
        scene.journal.clear()

        scene.apply(original.id, SECOND_CORRELATION_ID)

        assert scene.catalog.restore_calls == 0
        assert scene.row_ids().count(rollback_id) == 1
        assert scene.status_of(rollback_id) is ChangeStatus.APPLIED
        assert scene.status_of(original.id) is ChangeStatus.ROLLED_BACK
        assert scene.journal.entries == [
            f"record:{rollback_id}:applying",
            f"publish:{scene.event_id_of(original)}",
            f"record:{rollback_id}:applied",
            f"record:{original.id}:rolled_back",
        ]

    def test_delivers_the_event_with_the_provenance_of_the_first_apply(self) -> None:
        scene = RollbackScene()
        original = stamped_evolve(scene)
        scene.clock.advance(ONE_HOUR)
        crash_after_restoring(scene, original.id)
        staged = scene.find(rollback_id_of(original))
        assert staged is not None
        scene.state.seed(staged.with_status(ChangeStatus.SUPERSEDED))
        scene.clock.advance(ONE_HOUR)

        scene.apply(original.id, SECOND_CORRELATION_ID)

        [envelope] = rollback_envelopes(scene)
        assert provenance_of_envelope(envelope) == operator_provenance(scene.contract)
