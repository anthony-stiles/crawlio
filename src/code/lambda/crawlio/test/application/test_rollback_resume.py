from collections.abc import Callable

import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.rollback import RollbackError
from crawlio.domain.state import ChangeRecord, ChangeStatus

from .application_fixtures import INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY
from .provenance_fixtures import overwrite_stamp
from .rollback_fixtures import (
    ONE_HOUR,
    RollbackScene,
    rollback_event_for,
    rollback_id_of,
)

Interruption = Callable[[RollbackScene, ChangeRecord], None]


def crash_while_staging(scene: RollbackScene, change: ChangeRecord) -> None:
    scene.state.crash_before_recording(rollback_id_of(change), ChangeStatus.APPLYING)
    scene.interrupted_apply(change.id)


def crash_before_restoring(scene: RollbackScene, change: ChangeRecord) -> None:
    scene.catalog.crash_before_restore = True
    scene.interrupted_apply(change.id)


def crash_after_restoring(scene: RollbackScene, change: ChangeRecord) -> None:
    scene.catalog.crash_after_restore = True
    scene.interrupted_apply(change.id)


def fail_to_deliver(scene: RollbackScene, change: ChangeRecord) -> None:
    scene.sink.failures_remaining = 1
    with pytest.raises(DeliveryFailed):
        scene.apply(change.id)


def crash_before_marking_the_rollback_applied(
    scene: RollbackScene, change: ChangeRecord
) -> None:
    scene.state.crash_before_recording(rollback_id_of(change), ChangeStatus.APPLIED)
    scene.interrupted_apply(change.id)


def crash_before_marking_the_change_rolled_back(
    scene: RollbackScene, change: ChangeRecord
) -> None:
    scene.state.crash_before_recording(change.id, ChangeStatus.ROLLED_BACK)
    scene.interrupted_apply(change.id)


INTERRUPTIONS = [
    pytest.param(crash_while_staging, id="while-staging"),
    pytest.param(crash_before_restoring, id="before-restoring"),
    pytest.param(crash_after_restoring, id="after-restoring"),
    pytest.param(fail_to_deliver, id="delivery-failure"),
    pytest.param(crash_before_marking_the_rollback_applied, id="before-applied"),
    pytest.param(crash_before_marking_the_change_rolled_back, id="before-rolled-back"),
]


class TestRetryAfterAnyInterruption:
    @pytest.mark.parametrize("interruption", INTERRUPTIONS)
    def test_completes_the_rollback_with_one_record_per_rollback_id(
        self, interruption: Interruption
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        interruption(scene, change)
        scene.clock.advance(ONE_HOUR)

        scene.apply(change.id)

        scene.assert_rolled_back_once(change)

    @pytest.mark.parametrize("interruption", INTERRUPTIONS)
    def test_a_finished_rollback_cannot_be_applied_again(
        self, interruption: Interruption
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        interruption(scene, change)
        scene.apply(change.id)
        finished = scene.observe()

        with pytest.raises(RollbackError, match="only applied changes"):
            scene.apply(change.id)

        assert scene.observe() == finished


class TestCrashBeforeTheCatalogWrite:
    def test_a_crash_before_staging_leaves_nothing_behind(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        before = scene.observe()

        crash_while_staging(scene, change)

        assert scene.observe() == before

    def test_a_retry_restores_the_table_once(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_before_restoring(scene, change)
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        assert scene.catalog.restore_calls == 1
        assert scene.current().schema == INVENTORY_SCHEMA

    def test_a_retry_publishes_the_event_staged_by_the_first_attempt(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        staged_at = scene.clock.now()
        crash_before_restoring(scene, change)
        scene.clock.advance(ONE_HOUR)

        scene.apply(change.id)

        expected = rollback_event_for(change, before, scene.current(), staged_at)
        assert scene.sink.published == (scene.envelope_of(expected),)

    def test_a_retry_keeps_the_row_of_the_first_attempt(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        crash_before_restoring(scene, change)
        staged = scene.rollback_of(change)
        assert staged is not None
        scene.clock.advance(ONE_HOUR)

        scene.apply(change.id)

        finished = scene.rollback_of(change)
        assert finished is not None
        assert finished.created_at == staged.created_at


class TestCrashAfterTheCatalogWrite:
    def test_a_retry_does_not_restore_the_table_again(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_after_restoring(scene, change)
        restored = scene.current()
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        assert scene.catalog.restore_calls == 0
        assert scene.current() == restored

    def test_a_retry_publishes_the_event_with_the_fingerprints_of_the_rollback(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        staged_at = scene.clock.now()
        crash_after_restoring(scene, change)
        scene.clock.advance(ONE_HOUR)

        scene.apply(change.id)

        (envelope,) = scene.sink.published
        assert envelope.detail["previousFingerprint"] == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )
        assert envelope.detail["fingerprint"] == INVENTORY_SCHEMA.fingerprint()
        expected = rollback_event_for(change, before, scene.current(), staged_at)
        assert envelope == scene.envelope_of(expected)

    def test_a_retry_finalizes_the_rollback_record_before_the_original(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_after_restoring(scene, change)
        scene.journal.clear()

        scene.apply(change.id)

        finalizing = [
            entry for entry in scene.journal.entries if not entry.endswith(":applying")
        ]
        assert finalizing == [
            f"publish:{scene.event_id_of(change)}",
            f"record:{rollback_id_of(change)}:applied",
            f"record:{change.id}:rolled_back",
        ]


class TestCatalogWithoutVersions:
    def test_does_not_restore_again_when_the_stamp_shows_it_landed_at_the_retry(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_after_restoring(scene, change)
        scene.catalog.hides_versions = True
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        assert scene.catalog.restore_calls == 0
        scene.assert_rolled_back_once(change)

    def test_does_not_restore_again_when_the_stamp_shows_it_landed_without_versions(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.hides_versions = True
        crash_after_restoring(scene, change)
        staged = scene.rollback_of(change)
        assert staged is not None
        assert staged.base_version_id is None
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        assert scene.catalog.restore_calls == 0
        scene.assert_rolled_back_once(change)

    def test_restores_again_when_no_version_was_known_and_the_stamp_is_gone(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.hides_versions = True
        crash_after_restoring(scene, change)
        overwrite_stamp(scene, None)
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        assert scene.catalog.restore_calls == 1
        scene.assert_rolled_back_once(change)

    def test_restores_from_the_snapshot_of_the_original_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.catalog.hides_versions = True
        crash_before_restoring(scene, change)

        scene.apply(change.id)

        assert scene.current().schema == INVENTORY_SCHEMA


class TestDeliveryFailure:
    def test_propagates_with_the_id_of_the_event(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.sink.failures_remaining = 1

        with pytest.raises(DeliveryFailed) as failure:
            scene.apply(change.id)

        assert failure.value.failed_ids == {scene.event_id_of(change)}

    def test_leaves_the_rollback_record_applying_and_the_original_applied(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        fail_to_deliver(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLYING
        assert scene.find(change.id) == change
        assert scene.current().schema == INVENTORY_SCHEMA

    def test_a_retry_delivers_the_same_event_id_without_a_second_restore(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        fail_to_deliver(scene, change)
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        event_id = scene.event_id_of(change)
        assert scene.sink.attempts == [(event_id,), (event_id,)]
        assert scene.catalog.restore_calls == 0
        scene.assert_rolled_back_once(change)

    def test_a_retry_keeps_the_staged_time_in_the_event(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(ONE_HOUR)
        before = scene.current()
        staged_at = scene.clock.now()
        fail_to_deliver(scene, change)
        scene.clock.advance(ONE_HOUR)

        scene.apply(change.id)

        expected = rollback_event_for(change, before, scene.current(), staged_at)
        assert scene.sink.published == (scene.envelope_of(expected),)

    def test_keeps_failing_until_the_sink_accepts_the_event(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.sink.failures_remaining = 2
        for _ in range(2):
            with pytest.raises(DeliveryFailed):
                scene.apply(change.id)

        scene.apply(change.id)

        assert len(scene.sink.attempts) == 3
        assert scene.catalog.restore_calls == 1
        scene.assert_rolled_back_once(change)


class TestCrashBetweenTheFinalizeWrites:
    def test_a_retry_only_marks_the_original_rolled_back(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_before_marking_the_change_rolled_back(scene, change)
        scene.journal.clear()
        scene.catalog.restore_calls = 0
        attempts_before = list(scene.sink.attempts)

        scene.apply(change.id)

        assert scene.journal.entries == [f"record:{change.id}:rolled_back"]
        assert scene.catalog.restore_calls == 0
        assert scene.sink.attempts == attempts_before
        scene.assert_rolled_back_once(change)

    def test_the_interrupted_rollback_has_already_published_its_event(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        crash_before_marking_the_change_rolled_back(scene, change)

        assert scene.status_of(rollback_id_of(change)) is ChangeStatus.APPLIED
        assert scene.find(change.id) == change
        assert [envelope.id for envelope in scene.sink.published] == [
            scene.event_id_of(change)
        ]

    def test_a_crash_before_the_rollback_record_is_applied_publishes_again(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        crash_before_marking_the_rollback_applied(scene, change)
        scene.catalog.restore_calls = 0

        scene.apply(change.id)

        event_id = scene.event_id_of(change)
        assert scene.sink.attempts == [(event_id,), (event_id,)]
        assert scene.catalog.restore_calls == 0
        scene.assert_rolled_back_once(change)
