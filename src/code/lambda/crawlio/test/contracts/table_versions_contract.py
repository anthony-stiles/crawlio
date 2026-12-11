from collections.abc import Iterator

import pytest
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.table_versions import TableVersions

DATABASE = "example_db"
INVENTORY = TableRef(DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
SEVERAL_VERSIONS = 3
VERSIONS_BEYOND_ONE_PAGE = 101
UNKNOWN_VERSION_ID = "999999"


def listed_versions(
    table_versions: TableVersions, ref: TableRef = INVENTORY
) -> list[TableVersion]:
    return list(table_versions.list_versions(ref))


def listed_version_ids(
    table_versions: TableVersions, ref: TableRef = INVENTORY
) -> set[str]:
    return {version.version_id for version in listed_versions(table_versions, ref)}


class TableVersionsContract:
    @pytest.fixture
    def table_versions(self) -> TableVersions:
        raise NotImplementedError

    def add_version(self, table_versions: TableVersions, ref: TableRef) -> str:
        raise NotImplementedError

    def add_versions(
        self, table_versions: TableVersions, ref: TableRef, count: int
    ) -> list[str]:
        return [self.add_version(table_versions, ref) for _ in range(count)]

    def test_listing_versions_is_lazy(self, table_versions: TableVersions) -> None:
        listing = table_versions.list_versions(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_table_without_versions_lists_nothing(
        self, table_versions: TableVersions
    ) -> None:
        assert listed_versions(table_versions) == []

    def test_lists_every_added_version_once(
        self, table_versions: TableVersions
    ) -> None:
        added = self.add_versions(table_versions, INVENTORY, SEVERAL_VERSIONS)

        listed = listed_versions(table_versions)

        assert len(set(added)) == SEVERAL_VERSIONS
        assert sorted(version.version_id for version in listed) == sorted(added)

    def test_listed_versions_have_timezone_aware_timestamps(
        self, table_versions: TableVersions
    ) -> None:
        self.add_versions(table_versions, INVENTORY, SEVERAL_VERSIONS)

        listed = listed_versions(table_versions)

        assert listed
        assert all(version.updated_at.utcoffset() is not None for version in listed)

    def test_listed_versions_have_snapshots(
        self, table_versions: TableVersions
    ) -> None:
        self.add_versions(table_versions, INVENTORY, SEVERAL_VERSIONS)

        listed = listed_versions(table_versions)

        assert listed
        assert all(version.snapshot.strip() for version in listed)

    def test_lists_more_versions_than_fit_in_one_page(
        self, table_versions: TableVersions
    ) -> None:
        added = self.add_versions(table_versions, INVENTORY, VERSIONS_BEYOND_ONE_PAGE)

        listed = listed_versions(table_versions)

        assert len(listed) == VERSIONS_BEYOND_ONE_PAGE
        assert {version.version_id for version in listed} == set(added)

    def test_delete_removes_exactly_the_given_versions(
        self, table_versions: TableVersions
    ) -> None:
        first, second, third = self.add_versions(table_versions, INVENTORY, 3)

        table_versions.delete_versions(INVENTORY, [first, third])

        assert listed_version_ids(table_versions) == {second}

    def test_deleting_unknown_versions_is_not_an_error(
        self, table_versions: TableVersions
    ) -> None:
        first, second = self.add_versions(table_versions, INVENTORY, 2)

        table_versions.delete_versions(INVENTORY, [UNKNOWN_VERSION_ID, first])

        assert listed_version_ids(table_versions) == {second}

    def test_deleting_the_same_versions_twice_is_not_an_error(
        self, table_versions: TableVersions
    ) -> None:
        first, second = self.add_versions(table_versions, INVENTORY, 2)
        table_versions.delete_versions(INVENTORY, [first])

        table_versions.delete_versions(INVENTORY, [first])

        assert listed_version_ids(table_versions) == {second}

    def test_empty_delete_request_changes_nothing(
        self, table_versions: TableVersions
    ) -> None:
        added = self.add_versions(table_versions, INVENTORY, 2)

        table_versions.delete_versions(INVENTORY, [])

        assert listed_version_ids(table_versions) == set(added)

    def test_versions_of_one_table_are_invisible_to_another(
        self, table_versions: TableVersions
    ) -> None:
        self.add_versions(table_versions, INVENTORY, 2)
        (rates_version,) = self.add_versions(table_versions, RATES, 1)

        assert listed_version_ids(table_versions, RATES) == {rates_version}

    def test_deleting_versions_of_one_table_leaves_another_untouched(
        self, table_versions: TableVersions
    ) -> None:
        inventory_versions = self.add_versions(table_versions, INVENTORY, 2)
        rates_versions = self.add_versions(table_versions, RATES, 2)

        table_versions.delete_versions(INVENTORY, inventory_versions)

        assert listed_version_ids(table_versions, INVENTORY) == set()
        assert listed_version_ids(table_versions, RATES) == set(rates_versions)

    def test_deleting_by_the_version_ids_of_another_table_leaves_the_table_untouched(
        self, table_versions: TableVersions
    ) -> None:
        inventory_versions = self.add_versions(table_versions, INVENTORY, 2)
        self.add_versions(table_versions, RATES, 2)

        table_versions.delete_versions(RATES, inventory_versions)

        assert listed_version_ids(table_versions, INVENTORY) == set(inventory_versions)

    def test_deleted_version_ids_are_not_reused(
        self, table_versions: TableVersions
    ) -> None:
        first, second, third = self.add_versions(table_versions, INVENTORY, 3)
        table_versions.delete_versions(INVENTORY, [first, third])

        (fourth,) = self.add_versions(table_versions, INVENTORY, 1)

        assert fourth not in {first, second, third}
        assert listed_version_ids(table_versions) == {second, fourth}
