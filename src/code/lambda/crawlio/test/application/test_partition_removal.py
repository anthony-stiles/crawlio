import pytest
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.domain.state import PartitionState

from .application_fixtures import NOW, Lake
from .partition_removal_fixtures import (
    CONTRACT,
    HIDDEN_FILE_NAMES,
    IGNORED_LOCATED,
    LATER,
    OTHER_NON_DATA_FILE_NAMES,
    OTHER_VALUES,
    VALUES,
    TickingClock,
    empty_candidate_state,
    marked_empty_result,
    new_removal,
    object_key,
    quarantined_state,
    registered_state,
    removed_state,
    saved_state,
    seed_partition,
)


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


@pytest.fixture
def removal(lake: Lake) -> PartitionRemoval:
    return new_removal(lake, CONTRACT)


class TestPartitionRemovalOfObjects:
    def test_removing_the_last_data_object_marks_the_partition_empty_candidate(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)

        result = removal.handle(lake.removed(object_key()))

        assert result == marked_empty_result(NOW)
        assert saved_state(lake) == empty_candidate_state(NOW, NOW)

    def test_keeps_the_catalog_partition_until_the_grace_period_is_over(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)

        removal.handle(lake.removed(object_key()))

        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_builds_on_the_existing_registered_state(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(registered_state(NOW))
        lake.clock.advance(LATER)

        result = removal.handle(lake.removed(object_key()))

        later = NOW + LATER
        assert result == marked_empty_result(later)
        assert saved_state(lake) == empty_candidate_state(later, later)

    def test_stamps_the_partition_with_the_clock_rather_than_the_event_time(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.removed(object_key())
        lake.clock.advance(LATER)

        result = removal.handle(event)

        assert result == marked_empty_result(NOW + LATER)

    def test_marks_the_partition_once_its_final_data_object_is_removed(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        first = lake.put(object_key("part-0.parquet"), b"one")
        second = lake.put(object_key("part-1.parquet"), b"two")
        lake.objects.delete(first.key)
        after_first_removal = removal.handle(lake.removed(first.key))
        lake.objects.delete(second.key)

        after_second_removal = removal.handle(lake.removed(second.key))

        assert after_first_removal == IGNORED_LOCATED
        assert after_second_removal == marked_empty_result(NOW)
        assert saved_state(lake) == empty_candidate_state(NOW, NOW)

    def test_ignores_the_removal_while_another_data_object_remains(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.put(object_key("part-1.parquet"), b"remaining")

        result = removal.handle(lake.removed(object_key("part-0.parquet")))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) is None
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_ignores_the_removal_when_the_object_was_written_again(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.put(object_key(), b"rewritten")

        result = removal.handle(lake.removed(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) is None

    @pytest.mark.parametrize("file_name", HIDDEN_FILE_NAMES)
    def test_marks_the_partition_empty_when_only_hidden_objects_remain(
        self, lake: Lake, removal: PartitionRemoval, file_name: str
    ) -> None:
        seed_partition(lake)
        lake.put(object_key(file_name), b"")

        result = removal.handle(lake.removed(object_key()))

        assert result == marked_empty_result(NOW)
        assert saved_state(lake) == empty_candidate_state(NOW, NOW)

    @pytest.mark.parametrize("file_name", OTHER_NON_DATA_FILE_NAMES)
    def test_marks_the_partition_empty_when_only_other_objects_that_are_not_data_remain(
        self, lake: Lake, removal: PartitionRemoval, file_name: str
    ) -> None:
        seed_partition(lake)
        lake.put(object_key(file_name), b"")

        result = removal.handle(lake.removed(object_key()))

        assert result == marked_empty_result(NOW)
        assert saved_state(lake) == empty_candidate_state(NOW, NOW)

    def test_marks_the_partition_empty_when_only_other_partitions_hold_data(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.put_in_partition(CONTRACT, OTHER_VALUES, "part-0.parquet", b"elsewhere")

        result = removal.handle(lake.removed(object_key()))

        assert result == marked_empty_result(NOW)

    def test_ignores_the_removal_when_the_catalog_has_no_such_partition(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        lake.create_table(CONTRACT)

        result = removal.handle(lake.removed(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) is None
        assert lake.catalog_partition_values(CONTRACT) == set()


class TestPartitionRemovalRecordedState:
    @pytest.mark.parametrize(
        "state",
        [
            pytest.param(registered_state(NOW), id="registered"),
            pytest.param(empty_candidate_state(NOW, NOW), id="empty-candidate"),
            pytest.param(removed_state(NOW), id="removed"),
            pytest.param(quarantined_state(NOW), id="quarantined"),
        ],
    )
    def test_ignores_the_removal_when_the_catalog_has_no_partition_whatever_the_recorded_state(
        self, lake: Lake, removal: PartitionRemoval, state: PartitionState
    ) -> None:
        lake.create_table(CONTRACT)
        lake.state.save_partition(state)
        lake.clock.advance(LATER)

        result = removal.handle(lake.removed(object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) == state
        assert lake.catalog_partition_values(CONTRACT) == set()

    def test_marks_a_removed_partition_empty_again_once_the_catalog_has_it_back(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        lake.state.save_partition(removed_state(NOW))
        lake.clock.advance(LATER)

        result = removal.handle(lake.removed(object_key()))

        later = NOW + LATER
        assert result == marked_empty_result(later)
        assert saved_state(lake) == empty_candidate_state(later, later)


class TestPartitionRemovalRedelivery:
    def test_a_partition_that_was_loaded_and_emptied_again_announces_a_new_event(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        first = removal.handle(lake.removed(object_key()))
        lake.clock.advance(LATER)
        lake.state.save_partition(registered_state(lake.clock.now()))
        lake.clock.advance(LATER)
        emptied_again = lake.clock.now()

        second = removal.handle(lake.removed(object_key()))

        assert first == marked_empty_result(NOW)
        assert second == marked_empty_result(emptied_again)
        assert second.events[0].event_id != first.events[0].event_id
        assert saved_state(lake) == empty_candidate_state(emptied_again, emptied_again)

    def test_handling_the_same_removal_again_keeps_the_event_identical(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.removed(object_key())
        first = removal.handle(event)
        lake.clock.advance(LATER)

        second = removal.handle(event)

        assert second == first == marked_empty_result(NOW)
        assert second.events[0].event_id == first.events[0].event_id

    def test_keeps_the_first_empty_since_when_handled_again_later(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        event = lake.removed(object_key())
        removal.handle(event)
        lake.clock.advance(LATER)

        removal.handle(event)

        assert saved_state(lake) == empty_candidate_state(NOW, NOW + LATER)

    def test_two_removals_of_one_partition_announce_the_same_event(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        first = removal.handle(lake.removed(object_key("part-0.parquet")))
        lake.clock.advance(LATER)

        second = removal.handle(lake.removed(object_key("part-1.parquet")))

        assert second.events == first.events
        assert second.events[0].event_id == first.events[0].event_id


class TestPartitionRemovalClockReadings:
    def test_stamps_the_empty_candidate_state_and_event_with_one_clock_reading(
        self, lake: Lake
    ) -> None:
        seed_partition(lake)
        ticking_removal = new_removal(lake, CONTRACT, clock=TickingClock(NOW))

        result = ticking_removal.handle(lake.removed(object_key()))

        assert result == marked_empty_result(NOW)
        assert saved_state(lake) == empty_candidate_state(NOW, NOW)

    def test_a_redelivered_removal_announces_the_identical_event_while_the_clock_ticks(
        self, lake: Lake
    ) -> None:
        seed_partition(lake)
        ticking_removal = new_removal(lake, CONTRACT, clock=TickingClock(NOW))
        event = lake.removed(object_key())
        first = ticking_removal.handle(event)

        second = ticking_removal.handle(event)

        assert second == first == marked_empty_result(NOW)
        assert second.events[0].event_id == first.events[0].event_id
