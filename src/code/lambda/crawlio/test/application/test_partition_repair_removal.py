from dataclasses import replace

import pytest
from crawlio.adapters.memory.event_sink import FailingSink
from crawlio.application.partition_repair import (
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.domain.events import (
    LayoutViolation,
    PartitionEmptyCandidate,
    PartitionRemoved,
)
from crawlio.domain.identity import ObjectKey
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.state import PartitionState, PartitionStatus

from .application_fixtures import CORRELATION_ID, NOW
from .partition_repair_fixtures import (
    CONTRACT,
    GRACE,
    LATER,
    OTHER_VALUES,
    REMOVAL_REASON,
    RUN_ID,
    STRAY_DIRECTORY,
    TICK,
    VALUES,
    Scene,
    inventory_file,
)

VIOLATION_REASON = "directory does not match the partition layout"


class TestMarkingAPartitionEmpty:
    def test_records_the_empty_candidate_and_publishes_partition_empty_candidate(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()

        outcome = scene.apply(scene.item(ReconcileAction.MARK_EMPTY), RUN_ID)

        candidate = PartitionState(
            scene.partition_ref(),
            PartitionStatus.EMPTY_CANDIDATE,
            scene.directory(),
            NOW,
            NOW,
        )
        event = PartitionEmptyCandidate(
            scene.partition_ref(), scene.directory(), NOW, NOW
        )
        assert outcome is RepairOutcome.MARKED_EMPTY
        assert scene.lake.state.find_partition(scene.ref, VALUES) == candidate
        assert scene.catalog_locations() == {VALUES: scene.directory()}
        assert scene.published() == (scene.envelope(event, RUN_ID),)

    def test_treats_a_directory_with_only_hidden_files_as_empty(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        scene.put_data("_SUCCESS", b"")

        outcome = scene.apply(scene.item(ReconcileAction.MARK_EMPTY))

        assert outcome is RepairOutcome.MARKED_EMPTY

    def test_keeps_the_original_empty_since_and_event_id_when_applied_again_later(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        item = scene.item(ReconcileAction.MARK_EMPTY)

        scene.apply(item)
        scene.lake.clock.advance(LATER)
        outcome = scene.apply(item)

        candidate = PartitionState(
            scene.partition_ref(),
            PartitionStatus.EMPTY_CANDIDATE,
            scene.directory(),
            NOW,
            NOW + LATER,
        )
        first, second = scene.published()
        assert outcome is RepairOutcome.MARKED_EMPTY
        assert scene.lake.state.find_partition(scene.ref, VALUES) == candidate
        assert first == second

    def test_starts_the_empty_period_from_a_registered_partition_state(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        scene.save_registered_state()
        scene.lake.clock.advance(LATER)

        scene.apply(scene.item(ReconcileAction.MARK_EMPTY))

        state = scene.lake.state.find_partition(scene.ref, VALUES)
        assert state is not None
        assert state.status is PartitionStatus.EMPTY_CANDIDATE
        assert state.empty_since == NOW + LATER

    def test_skips_a_partition_whose_data_is_present(self) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.MARK_EMPTY)
        scene.put_data("part-0.parquet", inventory_file(1))
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before

    def test_skips_a_partition_the_catalog_does_not_have(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        item = scene.item(ReconcileAction.MARK_EMPTY)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before


class TestRemovingAPartition:
    def test_deletes_only_that_catalog_partition_once_the_grace_period_has_passed(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        scene.register_in_catalog(OTHER_VALUES)
        scene.mark_empty_since(NOW - GRACE - TICK)

        outcome = scene.apply(scene.item(ReconcileAction.REMOVE), RUN_ID)

        removed = PartitionState(
            scene.partition_ref(), PartitionStatus.REMOVED, scene.directory(), None, NOW
        )
        event = PartitionRemoved(
            scene.partition_ref(), scene.directory(), REMOVAL_REASON, NOW
        )
        assert outcome is RepairOutcome.REMOVED
        assert scene.catalog_locations() == {
            OTHER_VALUES: scene.directory(OTHER_VALUES)
        }
        assert scene.lake.state.find_partition(scene.ref, VALUES) == removed
        assert scene.published() == (scene.envelope(event, RUN_ID),)

    def test_removes_at_the_exact_moment_the_grace_period_ends(self) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.REMOVED
        assert scene.catalog_locations() == {}

    def test_keeps_the_partition_when_the_grace_period_has_not_passed(self) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)
        scene.mark_empty_since(NOW - GRACE + TICK)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before

    def test_keeps_a_partition_whose_data_reappeared(self) -> None:
        scene = Scene(CONTRACT)
        item = scene.stage(ReconcileAction.REMOVE)
        scene.put_data("part-0.parquet", inventory_file(1))
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before

    def test_keeps_a_partition_that_was_never_marked_empty(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        item = scene.item(ReconcileAction.REMOVE)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before
        assert before.state is None

    def test_keeps_a_partition_whose_state_is_still_registered(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        scene.save_registered_state()
        scene.lake.clock.advance(GRACE + LATER)
        item = scene.item(ReconcileAction.REMOVE)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before

    def test_finishes_a_removal_whose_partition_the_catalog_no_longer_has(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        expired_since = NOW - GRACE - TICK
        scene.mark_empty_since(expired_since)

        outcome = scene.apply(scene.item(ReconcileAction.REMOVE), RUN_ID)

        removed = PartitionState(
            scene.partition_ref(),
            PartitionStatus.REMOVED,
            scene.directory(),
            None,
            expired_since,
        )
        event = PartitionRemoved(
            scene.partition_ref(), scene.directory(), REMOVAL_REASON, expired_since
        )
        assert outcome is RepairOutcome.REMOVED
        assert scene.catalog_locations() == {}
        assert scene.lake.state.find_partition(scene.ref, VALUES) == removed
        assert scene.published() == (scene.envelope(event, RUN_ID),)

    def test_skips_a_candidate_within_its_grace_period_the_catalog_no_longer_has(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.mark_empty_since(NOW - GRACE + TICK)
        item = scene.item(ReconcileAction.REMOVE)
        before = scene.footprint()

        outcome = scene.apply(item)

        assert outcome is RepairOutcome.SKIPPED
        assert scene.footprint() == before


class TestReportingALayoutViolation:
    def test_publishes_layout_violation_for_the_directory_without_writing(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        before = scene.footprint()

        outcome = scene.apply(scene.violation_item(), RUN_ID)

        violation = LayoutViolation(
            scene.ref,
            ObjectKey(STRAY_DIRECTORY.bucket, STRAY_DIRECTORY.prefix),
            VIOLATION_REASON,
            NOW,
        )
        published = (scene.envelope(violation, RUN_ID),)
        assert outcome is RepairOutcome.REPORTED
        assert scene.footprint() == replace(before, published=published)

    def test_reports_the_same_directory_again_under_the_same_event_id(self) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        item = scene.violation_item()

        scene.apply(item)
        scene.lake.clock.advance(LATER)
        scene.apply(item)

        first, second = scene.published()
        assert first.id == second.id
        assert first.occurred_at != second.occurred_at


class TestMarkingEmptyAfterAPublishFailure:
    def test_a_retry_emits_the_same_event_id_and_keeps_the_original_empty_since(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        scene.register_in_catalog()
        item = scene.item(ReconcileAction.MARK_EMPTY)
        event = PartitionEmptyCandidate(
            scene.partition_ref(), scene.directory(), NOW, NOW
        )

        with pytest.raises(RepairPublishFailed):
            scene.repair_publishing_to(FailingSink.failing_all()).apply(
                item, CORRELATION_ID
            )
        scene.lake.clock.advance(LATER)
        outcome = scene.apply(item)

        assert outcome is RepairOutcome.MARKED_EMPTY
        assert scene.published() == (scene.envelope(event),)
