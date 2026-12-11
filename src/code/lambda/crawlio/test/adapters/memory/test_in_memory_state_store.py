from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.domain.identity import TableRef
from crawlio.domain.state import PartitionStatus
from crawlio.ports.state_store import StateStore

from ...contracts.state_store_contract import (
    DECEMBER,
    INVENTORY,
    NOVEMBER,
    OCTOBER,
    RememberedSchema,
    StateStoreContract,
    change_ids,
    change_record,
    minutes_after,
    registered_partition,
)


def memory_store(state_store: StateStore) -> InMemoryStateStore:
    assert isinstance(state_store, InMemoryStateStore)

    return state_store


class TestInMemoryStateStore(StateStoreContract):
    @pytest.fixture
    def state_store(self) -> StateStore:
        return InMemoryStateStore()

    def remembered_schema_record(
        self, state_store: StateStore, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        remembered = memory_store(state_store).remembered_schema_record(
            ref, fingerprint
        )
        if remembered is None:
            return None

        return RememberedSchema(remembered.schema, remembered.first_seen, remembered.at)


REPEATED_LOCAL_TIME = datetime(
    2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1
)


class TestInMemoryStateStoreOrdering:
    def setup_method(self) -> None:
        self.store = InMemoryStateStore()

    @pytest.mark.parametrize(
        ("local_id", "utc_id"), [("change-a", "change-b"), ("change-b", "change-a")]
    )
    def test_changes_created_at_one_instant_in_different_zones_yield_in_id_order(
        self, local_id: str, utc_id: str
    ) -> None:
        self.store.record_change(
            change_record(utc_id, created_at=REPEATED_LOCAL_TIME.astimezone(UTC))
        )
        self.store.record_change(
            change_record(local_id, created_at=REPEATED_LOCAL_TIME)
        )

        listed = self.store.changes(INVENTORY)

        assert change_ids(listed) == ["change-a", "change-b"]


class TestInMemoryStateStoreIteration:
    def setup_method(self) -> None:
        self.store = InMemoryStateStore()

    def test_recording_a_change_while_listing_changes_does_not_break_the_listing(
        self,
    ) -> None:
        self.store.record_change(change_record("change-1", created_at=minutes_after(1)))
        self.store.record_change(change_record("change-2", created_at=minutes_after(2)))
        listing = self.store.changes(INVENTORY)
        first = next(listing)

        self.store.record_change(change_record("change-3", created_at=minutes_after(3)))

        assert change_ids([first, *listing]) == ["change-1", "change-2"]

    def test_saving_a_partition_while_listing_partitions_does_not_break_the_listing(
        self,
    ) -> None:
        october = registered_partition(OCTOBER)
        november = registered_partition(NOVEMBER)
        self.store.save_partition(october)
        self.store.save_partition(november)
        listing = self.store.partitions_with_status(
            INVENTORY, PartitionStatus.REGISTERED
        )
        first = next(listing)

        self.store.save_partition(registered_partition(DECEMBER))

        assert {first, *listing} == {october, november}
