from datetime import UTC, datetime, timedelta

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.table_versions import InMemoryTableVersions
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.table_versions import TableVersions

from ...contracts.table_versions_contract import (
    INVENTORY,
    RATES,
    TableVersionsContract,
    listed_versions,
)

START = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
ONE_HOUR = timedelta(hours=1)
SNAPSHOT = '{"classification": "parquet"}'
OTHER_SNAPSHOT = '{"classification": "csv"}'


class TestInMemoryTableVersions(TableVersionsContract):
    @pytest.fixture
    def table_versions(self) -> TableVersions:
        return InMemoryTableVersions(ManualClock(START))

    def add_version(self, table_versions: TableVersions, ref: TableRef) -> str:
        assert isinstance(table_versions, InMemoryTableVersions)

        return table_versions.add(ref, SNAPSHOT).version_id


class TestInMemoryTableVersionsRecording:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.table_versions = InMemoryTableVersions(self.clock)

    def test_added_version_is_listed(self) -> None:
        added = self.table_versions.add(INVENTORY, SNAPSHOT)

        assert listed_versions(self.table_versions) == [added]

    def test_added_version_keeps_the_given_snapshot(self) -> None:
        added = self.table_versions.add(INVENTORY, OTHER_SNAPSHOT)

        assert added.snapshot == OTHER_SNAPSHOT

    def test_added_version_is_stamped_with_the_clock_time(self) -> None:
        first = self.table_versions.add(INVENTORY, SNAPSHOT)
        self.clock.advance(ONE_HOUR)

        second = self.table_versions.add(INVENTORY, SNAPSHOT)

        assert (first.updated_at, second.updated_at) == (START, START + ONE_HOUR)

    def test_added_versions_of_one_table_have_distinct_ids(self) -> None:
        first = self.table_versions.add(INVENTORY, SNAPSHOT)
        second = self.table_versions.add(INVENTORY, SNAPSHOT)

        assert first.version_id != second.version_id

    def test_added_version_belongs_to_its_own_table(self) -> None:
        self.table_versions.add(RATES, SNAPSHOT)

        assert listed_versions(self.table_versions, INVENTORY) == []

    def test_versions_can_be_deleted_while_listing(self) -> None:
        added = {self.table_versions.add(INVENTORY, SNAPSHOT) for _ in range(3)}
        visited: set[TableVersion] = set()

        for version in self.table_versions.list_versions(INVENTORY):
            self.table_versions.delete_versions(INVENTORY, [version.version_id])
            visited.add(version)

        assert visited == added
        assert listed_versions(self.table_versions) == []
