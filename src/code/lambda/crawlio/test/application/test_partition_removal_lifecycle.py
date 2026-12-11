from dataclasses import replace

import pytest
from crawlio.application.partition_removal import (
    PartitionRemoval,
    Removal,
    RemovalOutcome,
)
from crawlio.domain.state import PartitionState, PartitionStatus

from .application_fixtures import NOW, Lake
from .partition_removal_fixtures import (
    CONTRACT,
    HIDDEN_FILE_NAMES,
    IGNORED_LOCATED,
    IGNORED_UNRESOLVED,
    INVENTORY_REF,
    LATER,
    NON_REMOVED_STATES,
    NOT_OWNED_LOCATED,
    OTHER_NON_DATA_FILE_NAMES,
    OTHER_VALUES,
    VALUES,
    TickingClock,
    empty_candidate_state,
    marked_empty_result,
    new_removal,
    object_key,
    registered_state,
    removed_report,
    removed_state,
    report_of,
    saved_state,
    seed_partition,
)

NO_PENDING_REMOVALS = [
    pytest.param(IGNORED_UNRESOLVED, id="ignored-unresolved"),
    pytest.param(IGNORED_LOCATED, id="ignored"),
    pytest.param(NOT_OWNED_LOCATED, id="not-owned"),
    pytest.param(marked_empty_result(NOW), id="marked-empty"),
    pytest.param(Removal(RemovalOutcome.REMOVED, CONTRACT), id="removed"),
]


def removed_partitions(lake: Lake) -> list[PartitionState]:
    return list(
        lake.state.partitions_with_status(INVENTORY_REF, PartitionStatus.REMOVED)
    )


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


@pytest.fixture
def removal(lake: Lake) -> PartitionRemoval:
    return new_removal(lake, CONTRACT)


class TestPartitionRemovalLifecycleExpiry:
    def test_expiring_the_last_data_object_deletes_the_partition_and_announces_the_removal(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.add_catalog_partition(CONTRACT, OTHER_VALUES)

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW)
        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}

    def test_expiring_an_empty_candidate_announces_a_removal_that_clears_its_empty_since(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(empty_candidate_state(NOW, NOW))
        lake.clock.advance(LATER)

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW + LATER)
        assert lake.catalog_partition_values(CONTRACT) == set()

    @pytest.mark.parametrize("file_name", HIDDEN_FILE_NAMES)
    def test_removes_the_partition_when_only_hidden_objects_remain(
        self, lake: Lake, removal: PartitionRemoval, file_name: str
    ) -> None:
        seed_partition(lake)
        lake.put(object_key(file_name), b"")

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW)
        assert lake.catalog_partition_values(CONTRACT) == set()

    @pytest.mark.parametrize("file_name", OTHER_NON_DATA_FILE_NAMES)
    def test_removes_the_partition_when_only_other_objects_that_are_not_data_remain(
        self, lake: Lake, removal: PartitionRemoval, file_name: str
    ) -> None:
        seed_partition(lake)
        lake.put(object_key(file_name), b"")

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW)
        assert lake.catalog_partition_values(CONTRACT) == set()

    def test_ignores_the_expiry_while_another_data_object_remains(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.put(object_key("part-1.parquet"), b"remaining")

        result = removal.handle(lake.expired(object_key("part-0.parquet")))

        assert result == IGNORED_LOCATED
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert saved_state(lake) is None

    def test_ignores_the_expiry_when_the_catalog_has_no_partition_and_no_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        lake.create_table(CONTRACT)

        result = removal.handle(lake.expired(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) is None

    def test_ignores_a_retried_expiry_once_new_data_arrived(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        lake.create_table(CONTRACT)
        lake.state.save_partition(removed_state(NOW))
        lake.clock.advance(LATER)
        lake.put(object_key("part-1.parquet"), b"new data")

        result = removal.handle(lake.expired(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) == removed_state(NOW)


class TestPartitionRemovalPendingRemoval:
    def test_handling_saves_a_registered_marker_for_a_partition_without_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)

        removal.handle(lake.expired(object_key()))

        assert saved_state(lake) == registered_state(NOW)
        assert removed_partitions(lake) == []

    @pytest.mark.parametrize("state", NON_REMOVED_STATES)
    def test_handling_saves_a_marker_with_the_same_status_instead_of_a_removed_state(
        self, lake: Lake, removal: PartitionRemoval, state: PartitionState
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(state)
        lake.clock.advance(LATER)

        removal.handle(lake.expired(object_key()))

        assert saved_state(lake) == replace(state, updated_at=NOW + LATER)
        assert removed_partitions(lake) == []

    @pytest.mark.parametrize("state", NON_REMOVED_STATES)
    def test_hands_the_removal_event_and_the_removed_state_over_for_confirmation(
        self, lake: Lake, removal: PartitionRemoval, state: PartitionState
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(state)
        lake.clock.advance(LATER)

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW + LATER)


class TestPartitionRemovalConfirmation:
    def test_confirming_saves_the_removed_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        result = removal.handle(lake.expired(object_key()))

        removal.confirm(result)

        assert saved_state(lake) == removed_state(NOW)

    def test_confirming_an_empty_candidate_removal_clears_its_empty_since(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(empty_candidate_state(NOW, NOW))
        lake.clock.advance(LATER)
        result = removal.handle(lake.expired(object_key()))

        removal.confirm(result)

        assert saved_state(lake) == removed_state(NOW + LATER)

    def test_confirming_through_another_removal_instance_saves_the_removed_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        result = removal.handle(lake.expired(object_key()))

        new_removal(lake, CONTRACT).confirm(result)

        assert saved_state(lake) == removed_state(NOW)

    def test_confirming_twice_keeps_the_removed_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        result = removal.handle(lake.expired(object_key()))
        removal.confirm(result)
        lake.clock.advance(LATER)

        removal.confirm(result)

        assert saved_state(lake) == removed_state(NOW)

    def test_confirming_leaves_the_catalog_as_the_deletion_left_it(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.add_catalog_partition(CONTRACT, OTHER_VALUES)
        result = removal.handle(lake.expired(object_key()))

        removal.confirm(result)

        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}

    def test_ignores_a_lifecycle_expiry_after_the_removal_was_confirmed(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        removal.confirm(removal.handle(lake.expired(object_key())))
        lake.clock.advance(LATER)

        result = removal.handle(lake.expired(object_key("part-1.parquet")))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) == removed_state(NOW)
        assert lake.catalog_partition_values(CONTRACT) == set()

    @pytest.mark.parametrize("result", NO_PENDING_REMOVALS)
    def test_confirming_a_removal_without_a_pending_removal_changes_nothing(
        self, lake: Lake, removal: PartitionRemoval, result: Removal
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(registered_state(NOW))
        lake.clock.advance(LATER)

        removal.confirm(result)

        assert saved_state(lake) == registered_state(NOW)
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    @pytest.mark.parametrize("result", NO_PENDING_REMOVALS)
    def test_confirming_a_removal_without_a_pending_removal_saves_no_state(
        self, lake: Lake, removal: PartitionRemoval, result: Removal
    ) -> None:
        seed_partition(lake)

        removal.confirm(result)

        assert saved_state(lake) is None

    def test_confirming_a_marked_empty_removal_keeps_the_empty_candidate_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        result = removal.handle(lake.removed(object_key()))

        removal.confirm(result)

        assert saved_state(lake) == empty_candidate_state(NOW, NOW)
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}


class TestPartitionRemovalRedeliveredExpiry:
    def test_a_redelivered_expiry_before_the_confirmation_announces_the_identical_event(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.expired(object_key())
        first = removal.handle(event)
        lake.clock.advance(LATER)

        second = removal.handle(event)

        assert report_of(first) == removed_report(NOW)
        assert second == first
        assert second.events[0].event_id == first.events[0].event_id

    def test_a_redelivered_expiry_before_the_confirmation_writes_nothing(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.expired(object_key())
        removal.handle(event)
        lake.clock.advance(LATER)

        removal.handle(event)

        assert saved_state(lake) == registered_state(NOW)
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert removed_partitions(lake) == []

    def test_confirming_the_redelivered_expiry_saves_the_removed_state_of_the_first_attempt(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.expired(object_key())
        removal.handle(event)
        lake.clock.advance(LATER)
        redelivered = removal.handle(event)

        removal.confirm(redelivered)

        assert saved_state(lake) == removed_state(NOW)

    def test_a_redelivered_expiry_of_an_empty_candidate_announces_the_identical_event(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(empty_candidate_state(NOW, NOW))
        lake.clock.advance(LATER)
        event = lake.expired(object_key())
        first = removal.handle(event)
        lake.clock.advance(LATER)

        second = removal.handle(event)

        assert report_of(first) == removed_report(NOW + LATER)
        assert second == first
        assert second.events[0].event_id == first.events[0].event_id

    def test_two_expiries_of_one_partition_handled_back_to_back_announce_the_same_event(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        first = removal.handle(lake.expired(object_key("part-0.parquet")))
        lake.clock.advance(LATER)

        second = removal.handle(lake.expired(object_key("part-1.parquet")))

        assert second == first
        assert second.events[0].event_id == first.events[0].event_id

    @pytest.mark.parametrize("state", NON_REMOVED_STATES)
    def test_a_state_left_behind_by_an_earlier_deletion_is_announced_at_its_recorded_time(
        self, lake: Lake, removal: PartitionRemoval, state: PartitionState
    ) -> None:
        lake.create_table(CONTRACT)
        lake.state.save_partition(state)
        lake.clock.advance(LATER)

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW)
        assert saved_state(lake) == state

    def test_ignores_a_redelivered_expiry_once_new_data_arrived_before_the_confirmation(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.expired(object_key())
        removal.handle(event)
        lake.put(object_key("part-1.parquet"), b"new data")
        lake.clock.advance(LATER)

        result = removal.handle(event)

        assert result == IGNORED_LOCATED
        assert saved_state(lake) == registered_state(NOW)

    def test_ignores_an_expiry_when_the_removed_state_is_recorded_and_the_partition_is_gone(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        lake.create_table(CONTRACT)
        lake.state.save_partition(removed_state(NOW))
        lake.clock.advance(LATER)

        result = removal.handle(lake.expired(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) == removed_state(NOW)


class TestPartitionRemovalExpiryClockReadings:
    def test_stamps_the_marker_the_event_and_the_removed_state_with_one_clock_reading(
        self, lake: Lake
    ) -> None:
        seed_partition(lake)
        ticking_removal = new_removal(lake, CONTRACT, clock=TickingClock(NOW))

        result = ticking_removal.handle(lake.expired(object_key()))

        marker = saved_state(lake)
        assert marker is not None
        assert report_of(result) == removed_report(marker.updated_at)

    def test_a_redelivered_expiry_announces_the_identical_event_while_the_clock_ticks(
        self, lake: Lake
    ) -> None:
        seed_partition(lake)
        ticking_removal = new_removal(lake, CONTRACT, clock=TickingClock(NOW))
        event = lake.expired(object_key())
        first = ticking_removal.handle(event)

        second = ticking_removal.handle(event)

        assert second == first
        assert second.events[0].event_id == first.events[0].event_id

    def test_confirming_after_a_redelivery_while_the_clock_ticks_saves_the_first_removed_state(
        self, lake: Lake
    ) -> None:
        seed_partition(lake)
        ticking_removal = new_removal(lake, CONTRACT, clock=TickingClock(NOW))
        event = lake.expired(object_key())
        first = ticking_removal.handle(event)
        redelivered = ticking_removal.handle(event)

        ticking_removal.confirm(redelivered)

        confirmed = saved_state(lake)
        assert confirmed is not None
        assert confirmed.status is PartitionStatus.REMOVED
        assert confirmed == report_of(first).pending_state
