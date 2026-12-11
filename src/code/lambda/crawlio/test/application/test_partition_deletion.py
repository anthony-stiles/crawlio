from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_deletion import (
    DeletionError,
    PartitionDeletion,
    PendingRemoval,
)
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.events import PartitionRemoved
from crawlio.domain.layout import S3Location
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.catalog import NotOwned
from crawlio.ports.clock import Clock

from .application_fixtures import BUCKET, DEPLOYMENT, NOW, Lake
from .partition_removal_fixtures import (
    CONTRACT,
    DIRECTORY,
    FOREIGN_OWNERS,
    INVENTORY_REF,
    LATER,
    NON_REMOVED_STATES,
    OTHER_VALUES,
    PARTITION,
    VALUES,
    TickingClock,
    empty_candidate_state,
    quarantined_state,
    registered_state,
    removed_state,
    saved_state,
)

REASON = "empty_beyond_grace"
EARLIER = NOW - LATER
EARLIEST = NOW - 2 * LATER
STORED_STATES = [
    pytest.param(registered_state(EARLIER), id="registered"),
    pytest.param(empty_candidate_state(EARLIEST, EARLIER), id="empty-candidate"),
    pytest.param(quarantined_state(EARLIER), id="quarantined"),
]


class StoreUnavailable(Exception):
    pass


class DeletesFailingOnce(OwnedCatalog):
    def __init__(self, catalog: InMemoryCatalog, deployment: str) -> None:
        super().__init__(catalog, deployment)
        self._is_failing = True

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        if self._is_failing:
            self._is_failing = False
            raise StoreUnavailable

        super().delete_partitions(table, values)


class SavesFailing(InMemoryStateStore):
    def save_partition(self, state: PartitionState) -> None:
        raise StoreUnavailable


def removal_event(at: datetime, reason: str = REASON) -> PartitionRemoved:
    return PartitionRemoved(PARTITION, DIRECTORY, reason=reason, occurred_at=at)


def pending_removal(at: datetime) -> PendingRemoval:
    return PendingRemoval(removal_event(at), removed_state(at))


def new_deletion(lake: Lake, clock: Clock | None = None) -> PartitionDeletion:
    return PartitionDeletion(
        lake.owned, lake.state, lake.clock if clock is None else clock
    )


def table_with_partitions(
    lake: Lake, *partitions: PartitionValues, owner: str | None = DEPLOYMENT
) -> CatalogTable:
    table = lake.create_table(CONTRACT, owner=owner)
    for values in partitions:
        lake.add_catalog_partition(CONTRACT, values)

    return table


def removed_partitions(lake: Lake) -> list[PartitionState]:
    return list(
        lake.state.partitions_with_status(INVENTORY_REF, PartitionStatus.REMOVED)
    )


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


class TestPartitionDeletionOfACataloguedPartition:
    @pytest.mark.parametrize("state", STORED_STATES)
    def test_deletes_the_partition_and_keeps_the_other_partitions(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES, OTHER_VALUES)

        new_deletion(lake).remove(table, state, REASON)

        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}

    @pytest.mark.parametrize("state", STORED_STATES)
    def test_announces_the_removal_at_the_time_the_marker_was_saved(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES)

        pending = new_deletion(lake).remove(table, state, REASON)

        assert pending.event == removal_event(NOW)

    @pytest.mark.parametrize("state", STORED_STATES)
    def test_prepares_the_removed_state_at_the_time_of_the_event(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES)

        pending = new_deletion(lake).remove(table, state, REASON)

        assert pending.removed_state == removed_state(NOW)

    @pytest.mark.parametrize("state", STORED_STATES)
    def test_saves_a_marker_with_the_same_status_stamped_now_and_no_removed_state(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        lake.state.save_partition(state)

        new_deletion(lake).remove(table, state, REASON)

        assert saved_state(lake) == replace(state, updated_at=NOW)
        assert removed_partitions(lake) == []

    @pytest.mark.parametrize("reason", ["empty_beyond_grace", "lifecycle_expired"])
    def test_carries_the_given_reason_into_the_event(
        self, lake: Lake, reason: str
    ) -> None:
        table = table_with_partitions(lake, VALUES)

        pending = new_deletion(lake).remove(table, registered_state(EARLIER), reason)

        assert pending.event == removal_event(NOW, reason)

    def test_announces_the_location_recorded_in_the_state(self, lake: Lake) -> None:
        table = table_with_partitions(lake, VALUES)
        relocated = S3Location(BUCKET, "lake/inventory/relocated/")
        state = replace(registered_state(EARLIER), location=relocated)

        pending = new_deletion(lake).remove(table, state, REASON)

        assert pending.event.location == relocated
        assert pending.removed_state.location == relocated

    def test_stamps_the_marker_the_event_and_the_removed_state_with_one_clock_reading(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        state = registered_state(EARLIER)
        lake.state.save_partition(state)

        pending = new_deletion(lake, TickingClock(NOW)).remove(table, state, REASON)

        assert saved_state(lake) == replace(state, updated_at=NOW)
        assert pending == pending_removal(NOW)


class TestPartitionDeletionOfAPartitionThatIsAlreadyGone:
    @pytest.mark.parametrize("state", NON_REMOVED_STATES)
    def test_writes_nothing_and_leaves_the_recorded_state_as_it_was(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, OTHER_VALUES)
        lake.state.save_partition(state)
        lake.clock.advance(LATER)

        new_deletion(lake).remove(table, state, REASON)

        assert saved_state(lake) == state
        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}

    def test_does_not_save_a_state_that_was_not_stored(self, lake: Lake) -> None:
        table = table_with_partitions(lake, OTHER_VALUES)

        new_deletion(lake).remove(table, registered_state(NOW), REASON)

        assert saved_state(lake) is None

    @pytest.mark.parametrize("state", NON_REMOVED_STATES)
    def test_announces_the_removal_at_the_recorded_update_time_whatever_the_clock_says(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, OTHER_VALUES)
        lake.clock.advance(LATER)

        pending = new_deletion(lake).remove(table, state, REASON)

        assert pending == pending_removal(NOW)

    def test_announces_the_removal_at_the_recorded_update_time_while_the_clock_ticks(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, OTHER_VALUES)

        pending = new_deletion(lake, TickingClock(NOW + LATER)).remove(
            table, registered_state(NOW), REASON
        )

        assert pending == pending_removal(NOW)


class TestPartitionDeletionRetries:
    @pytest.mark.parametrize("state", STORED_STATES)
    def test_a_retry_after_a_lost_publish_yields_the_identical_event(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        lake.state.save_partition(state)
        first = new_deletion(lake).remove(table, state, REASON)
        recorded = saved_state(lake)
        assert recorded is not None
        lake.clock.advance(LATER)

        retry = new_deletion(lake).remove(table, recorded, REASON)

        assert first == pending_removal(NOW)
        assert retry == first
        assert retry.event.event_id == first.event.event_id

    def test_a_retry_after_a_lost_publish_yields_the_identical_event_while_the_clock_ticks(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        state = registered_state(EARLIER)
        lake.state.save_partition(state)
        clock = TickingClock(NOW)
        first = new_deletion(lake, clock).remove(table, state, REASON)
        recorded = saved_state(lake)
        assert recorded is not None

        retry = new_deletion(lake, clock).remove(table, recorded, REASON)

        assert retry == first
        assert retry.event.event_id == first.event.event_id

    def test_a_retry_leaves_the_marker_unconfirmed_until_the_publish_succeeded(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        state = registered_state(EARLIER)
        lake.state.save_partition(state)
        new_deletion(lake).remove(table, state, REASON)
        recorded = saved_state(lake)
        assert recorded is not None
        lake.clock.advance(LATER)

        new_deletion(lake).remove(table, recorded, REASON)

        assert saved_state(lake) == recorded
        assert removed_partitions(lake) == []

    def test_keeps_the_marker_and_the_partition_when_the_catalog_deletion_fails(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES, OTHER_VALUES)
        state = registered_state(EARLIER)
        lake.state.save_partition(state)
        deletion = PartitionDeletion(
            DeletesFailingOnce(lake.catalog, DEPLOYMENT), lake.state, lake.clock
        )

        with pytest.raises(StoreUnavailable):
            deletion.remove(table, state, REASON)

        assert saved_state(lake) == replace(state, updated_at=NOW)
        assert lake.catalog_partition_values(CONTRACT) == {VALUES, OTHER_VALUES}
        assert removed_partitions(lake) == []

    def test_a_retry_after_a_failed_catalog_deletion_removes_the_partition_at_the_retry_time(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES, OTHER_VALUES)
        state = registered_state(EARLIER)
        lake.state.save_partition(state)
        deletion = PartitionDeletion(
            DeletesFailingOnce(lake.catalog, DEPLOYMENT), lake.state, lake.clock
        )
        with pytest.raises(StoreUnavailable):
            deletion.remove(table, state, REASON)
        recorded = saved_state(lake)
        assert recorded is not None
        lake.clock.advance(LATER)

        retry = deletion.remove(table, recorded, REASON)

        assert retry == pending_removal(NOW + LATER)
        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}
        assert saved_state(lake) == replace(recorded, updated_at=NOW + LATER)

    def test_does_not_delete_the_partition_when_the_marker_cannot_be_saved(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES, OTHER_VALUES)
        deletion = PartitionDeletion(lake.owned, SavesFailing(), lake.clock)

        with pytest.raises(StoreUnavailable):
            deletion.remove(table, registered_state(EARLIER), REASON)

        assert lake.catalog_partition_values(CONTRACT) == {VALUES, OTHER_VALUES}

    def test_a_partition_that_came_back_and_is_removed_again_announces_a_new_event(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        deletion = new_deletion(lake)
        first = deletion.remove(table, registered_state(EARLIER), REASON)
        deletion.confirm(first)
        lake.clock.advance(LATER)
        lake.add_catalog_partition(CONTRACT, VALUES)
        returned = registered_state(lake.clock.now())
        lake.state.save_partition(returned)
        lake.clock.advance(LATER)

        second = deletion.remove(table, returned, REASON)

        assert second == pending_removal(NOW + 2 * LATER)
        assert second.event.event_id != first.event.event_id


class TestPartitionDeletionOfARemovedState:
    def test_refuses_a_removed_state_while_the_partition_is_still_in_the_catalog(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        lake.state.save_partition(removed_state(NOW))

        with pytest.raises(DeletionError):
            new_deletion(lake).remove(table, removed_state(NOW), REASON)

        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert saved_state(lake) == removed_state(NOW)

    def test_refuses_a_removed_state_when_the_partition_is_already_gone(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, OTHER_VALUES)
        lake.state.save_partition(removed_state(NOW))

        with pytest.raises(DeletionError):
            new_deletion(lake).remove(table, removed_state(NOW), REASON)

        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}
        assert saved_state(lake) == removed_state(NOW)

    def test_refuses_a_partition_whose_removal_was_confirmed(self, lake: Lake) -> None:
        table = table_with_partitions(lake, VALUES)
        deletion = new_deletion(lake)
        deletion.confirm(deletion.remove(table, registered_state(EARLIER), REASON))
        confirmed = saved_state(lake)
        assert confirmed is not None

        with pytest.raises(DeletionError):
            deletion.remove(table, confirmed, REASON)


class TestPartitionDeletionOwnership:
    @pytest.mark.parametrize("owner", FOREIGN_OWNERS)
    def test_propagates_not_owned_and_keeps_the_partition_of_a_foreign_table(
        self, lake: Lake, owner: str | None
    ) -> None:
        table = table_with_partitions(lake, VALUES, owner=owner)

        with pytest.raises(NotOwned):
            new_deletion(lake).remove(table, registered_state(EARLIER), REASON)

        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert removed_partitions(lake) == []


class TestPartitionDeletionConfirmation:
    def test_confirming_saves_the_removed_state(self, lake: Lake) -> None:
        table = table_with_partitions(lake, VALUES)
        deletion = new_deletion(lake)
        pending = deletion.remove(table, registered_state(EARLIER), REASON)

        deletion.confirm(pending)

        assert saved_state(lake) == removed_state(NOW)

    @pytest.mark.parametrize("state", STORED_STATES)
    def test_confirming_clears_whatever_the_state_held_before_the_removal(
        self, lake: Lake, state: PartitionState
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        lake.state.save_partition(state)
        deletion = new_deletion(lake)
        pending = deletion.remove(table, state, REASON)

        deletion.confirm(pending)

        assert saved_state(lake) == removed_state(NOW)
        assert removed_partitions(lake) == [removed_state(NOW)]

    def test_confirming_through_another_instance_saves_the_same_removed_state(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES)
        pending = new_deletion(lake).remove(table, registered_state(EARLIER), REASON)

        new_deletion(lake).confirm(pending)

        assert saved_state(lake) == removed_state(NOW)

    def test_confirming_a_pending_removal_saves_its_removed_state_as_given(
        self, lake: Lake
    ) -> None:
        pending = pending_removal(NOW + LATER)

        new_deletion(lake).confirm(pending)

        assert saved_state(lake) == removed_state(NOW + LATER)

    def test_confirming_twice_keeps_the_removed_state(self, lake: Lake) -> None:
        table = table_with_partitions(lake, VALUES)
        deletion = new_deletion(lake)
        pending = deletion.remove(table, registered_state(EARLIER), REASON)
        deletion.confirm(pending)
        lake.clock.advance(LATER)

        deletion.confirm(pending)

        assert saved_state(lake) == removed_state(NOW)

    def test_confirming_leaves_the_catalog_as_the_deletion_left_it(
        self, lake: Lake
    ) -> None:
        table = table_with_partitions(lake, VALUES, OTHER_VALUES)
        deletion = new_deletion(lake)
        pending = deletion.remove(table, registered_state(EARLIER), REASON)

        deletion.confirm(pending)

        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}
