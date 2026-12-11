from collections.abc import Iterator, Mapping, Sequence
from datetime import timedelta

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog, PartitionDescriptor
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.domain.catalog import (
    CatalogPartition,
    CatalogTable,
    NewTable,
    PartitionValues,
)
from crawlio.domain.identity import PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.catalog import NotOwned

from .application_fixtures import (
    BUCKET,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_WITH_QUANTITY,
    NOW,
    Lake,
    table_contract,
)

CONTRACT = table_contract()
TABLE_REF = TableRef(DATABASE, "inventory")
LATER = timedelta(minutes=10)


class CountingCatalog:
    def __init__(self, wrapped: InMemoryCatalog) -> None:
        self._wrapped = wrapped
        self.calls: list[str] = []
        self.requested_values: list[tuple[PartitionValues, ...]] = []
        self.created_partitions: list[tuple[CatalogPartition, ...]] = []

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self.calls.append("get_table")

        return self._wrapped.get_table(ref)

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        self.calls.append("create_table")
        self._wrapped.create_table(table, change_id=change_id)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self.calls.append("update_schema")
        self._wrapped.update_schema(table, schema, change_id=change_id)

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        self.calls.append("restore")
        self._wrapped.restore(table, snapshot, change_id=change_id)

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        self.calls.append("get_partitions")
        self.requested_values.append(tuple(values))

        return self._wrapped.get_partitions(table, values)

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        self.calls.append("list_partitions")

        return self._wrapped.list_partitions(table)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self.calls.append("create_partitions")
        self.created_partitions.append(tuple(partitions))
        self._wrapped.create_partitions(table, partitions)

    def delete_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> None:
        self.calls.append("delete_partitions")
        self._wrapped.delete_partitions(table, values)


def hourly(hour: str) -> PartitionValues:
    return ("2026", "10", "27", hour)


def hourly_location(hour: str) -> S3Location:
    return S3Location(
        BUCKET,
        f"lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour={hour}/",
    )


def hourly_partition(hour: str) -> CatalogPartition:
    return CatalogPartition(hourly(hour), hourly_location(hour))


def hourly_ref(hour: str) -> PartitionRef:
    return PartitionRef(TABLE_REF, CONTRACT.layout.names, hourly(hour))


def registered_state(hour: str) -> PartitionState:
    return PartitionState.registered(hourly_ref(hour), hourly_location(hour), NOW)


def saved_state(lake: Lake, hour: str) -> PartitionState | None:
    return lake.state.find_partition(TABLE_REF, hourly(hour))


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


@pytest.fixture
def catalog(lake: Lake) -> CountingCatalog:
    return CountingCatalog(lake.catalog)


@pytest.fixture
def registrar(lake: Lake, catalog: CountingCatalog) -> PartitionRegistrar:
    return PartitionRegistrar(OwnedCatalog(catalog, DEPLOYMENT), lake.state, lake.clock)


@pytest.fixture
def table(lake: Lake) -> CatalogTable:
    return lake.create_table(CONTRACT)


class TestPartitionRegistrarCreation:
    def test_creates_a_new_partition_and_returns_it(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        requested = hourly_partition("14")

        created = registrar.register(table, [requested])

        assert created == (requested,)
        assert lake.catalog_partition_values(CONTRACT) == {hourly("14")}

    def test_creates_the_partition_with_the_storage_descriptor_of_the_table(
        self, lake: Lake, registrar: PartitionRegistrar
    ) -> None:
        table = lake.create_table(CONTRACT, INVENTORY_WITH_QUANTITY)

        registrar.register(table, [hourly_partition("14")])

        assert lake.catalog.partition_descriptor(
            TABLE_REF, hourly("14")
        ) == PartitionDescriptor(
            INVENTORY_WITH_QUANTITY, table.storage_format, hourly_location("14")
        )

    def test_returns_only_the_missing_partitions_in_request_order(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("13"))

        created = registrar.register(
            table,
            [hourly_partition("15"), hourly_partition("13"), hourly_partition("14")],
        )

        assert created == (hourly_partition("15"), hourly_partition("14"))
        assert lake.catalog_partition_values(CONTRACT) == {
            hourly("13"),
            hourly("14"),
            hourly("15"),
        }

    def test_does_not_recreate_or_return_a_partition_that_already_exists(
        self,
        lake: Lake,
        catalog: CountingCatalog,
        registrar: PartitionRegistrar,
        table: CatalogTable,
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("14"))

        created = registrar.register(table, [hourly_partition("14")])

        assert created == ()
        assert catalog.created_partitions == []
        assert lake.catalog_partition_values(CONTRACT) == {hourly("14")}

    def test_collapses_duplicate_requests_and_keeps_the_first(
        self,
        lake: Lake,
        catalog: CountingCatalog,
        registrar: PartitionRegistrar,
        table: CatalogTable,
    ) -> None:
        first = hourly_partition("14")
        duplicate = CatalogPartition(hourly("14"), hourly_location("15"))

        created = registrar.register(table, [first, duplicate])

        assert created == (first,)
        assert catalog.requested_values == [(hourly("14"),)]
        assert catalog.created_partitions == [(first,)]
        assert lake.catalog.partition_descriptor(TABLE_REF, hourly("14")).location == (
            hourly_location("14")
        )
        assert saved_state(lake, "14") == registered_state("14")

    def test_creates_the_same_partition_only_once_across_repeated_calls(
        self, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        requested = [hourly_partition("14")]

        first_call = registrar.register(table, requested)
        second_call = registrar.register(table, requested)

        assert first_call == (hourly_partition("14"),)
        assert second_call == ()


class TestPartitionRegistrarCatalogCalls:
    def test_asks_once_for_all_partitions_and_creates_the_missing_ones_in_one_call(
        self,
        lake: Lake,
        catalog: CountingCatalog,
        registrar: PartitionRegistrar,
        table: CatalogTable,
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("13"))

        registrar.register(
            table,
            [hourly_partition("15"), hourly_partition("13"), hourly_partition("14")],
        )

        assert catalog.requested_values == [(hourly("15"), hourly("13"), hourly("14"))]
        assert catalog.created_partitions == [
            (hourly_partition("15"), hourly_partition("14"))
        ]
        assert catalog.calls == ["get_partitions", "create_partitions"]

    def test_makes_no_create_call_when_nothing_is_missing(
        self,
        lake: Lake,
        catalog: CountingCatalog,
        registrar: PartitionRegistrar,
        table: CatalogTable,
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("13"))
        lake.add_catalog_partition(CONTRACT, hourly("14"))

        registrar.register(table, [hourly_partition("13"), hourly_partition("14")])

        assert catalog.calls == ["get_partitions"]

    def test_makes_no_catalog_call_for_an_empty_request(
        self,
        catalog: CountingCatalog,
        registrar: PartitionRegistrar,
        table: CatalogTable,
    ) -> None:
        created = registrar.register(table, [])

        assert created == ()
        assert catalog.calls == []


class TestPartitionRegistrarState:
    def test_saves_registered_state_for_a_new_partition(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        registrar.register(table, [hourly_partition("14")])

        assert saved_state(lake, "14") == registered_state("14")

    def test_saves_registered_state_for_an_existing_partition_without_state(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("14"))

        created = registrar.register(table, [hourly_partition("14")])

        assert created == ()
        assert saved_state(lake, "14") == registered_state("14")

    def test_leaves_registered_state_untouched(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("14"))
        lake.state.save_partition(registered_state("14"))
        lake.clock.advance(LATER)

        registrar.register(table, [hourly_partition("14")])

        assert saved_state(lake, "14") == registered_state("14")

    def test_returns_an_empty_candidate_to_registered_and_clears_empty_since(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("14"))
        lake.state.save_partition(registered_state("14").mark_empty_candidate(NOW))
        lake.clock.advance(LATER)

        created = registrar.register(table, [hourly_partition("14")])

        assert created == ()
        assert saved_state(lake, "14") == PartitionState(
            hourly_ref("14"),
            PartitionStatus.REGISTERED,
            hourly_location("14"),
            None,
            NOW + LATER,
        )

    def test_recreates_a_missing_partition_of_an_empty_candidate_and_registers_it(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.state.save_partition(registered_state("14").mark_empty_candidate(NOW))
        lake.clock.advance(LATER)

        created = registrar.register(table, [hourly_partition("14")])

        assert created == (hourly_partition("14"),)
        assert lake.catalog_partition_values(CONTRACT) == {hourly("14")}
        assert saved_state(lake, "14") == PartitionState(
            hourly_ref("14"),
            PartitionStatus.REGISTERED,
            hourly_location("14"),
            None,
            NOW + LATER,
        )

    @pytest.mark.parametrize(
        "status", [PartitionStatus.QUARANTINED, PartitionStatus.REMOVED]
    )
    def test_registers_a_partition_whose_state_is_not_registered(
        self,
        lake: Lake,
        registrar: PartitionRegistrar,
        table: CatalogTable,
        status: PartitionStatus,
    ) -> None:
        lake.state.save_partition(
            PartitionState(hourly_ref("14"), status, hourly_location("14"), None, NOW)
        )
        lake.clock.advance(LATER)

        registrar.register(table, [hourly_partition("14")])

        assert saved_state(lake, "14") == PartitionState(
            hourly_ref("14"),
            PartitionStatus.REGISTERED,
            hourly_location("14"),
            None,
            NOW + LATER,
        )

    def test_does_not_resave_the_registered_state_of_a_partition_that_was_missing_from_the_catalog(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.state.save_partition(registered_state("14"))
        lake.clock.advance(LATER)

        created = registrar.register(table, [hourly_partition("14")])

        assert created == (hourly_partition("14"),)
        assert saved_state(lake, "14") == registered_state("14")

    def test_saves_state_for_every_requested_partition_that_needs_it(
        self, lake: Lake, registrar: PartitionRegistrar, table: CatalogTable
    ) -> None:
        lake.add_catalog_partition(CONTRACT, hourly("13"))
        lake.add_catalog_partition(CONTRACT, hourly("14"))
        lake.state.save_partition(registered_state("13"))
        lake.state.save_partition(registered_state("14").mark_empty_candidate(NOW))
        lake.clock.advance(LATER)

        registrar.register(
            table,
            [hourly_partition("13"), hourly_partition("14"), hourly_partition("15")],
        )

        later = NOW + LATER
        assert saved_state(lake, "13") == registered_state("13")
        assert saved_state(lake, "14") == registered_state("14").mark_registered(later)
        assert saved_state(lake, "15") == PartitionState.registered(
            hourly_ref("15"), hourly_location("15"), later
        )


class TestPartitionRegistrarOwnership:
    @pytest.mark.parametrize("owner", ["other-prod", f"{DEPLOYMENT}-eu", None])
    def test_raises_not_owned_and_creates_nothing_for_a_table_of_another_owner(
        self, lake: Lake, registrar: PartitionRegistrar, owner: str | None
    ) -> None:
        foreign_table = lake.create_table(CONTRACT, owner=owner)

        with pytest.raises(NotOwned):
            registrar.register(foreign_table, [hourly_partition("14")])

        assert lake.catalog_partition_values(CONTRACT) == set()
        assert saved_state(lake, "14") is None

    def test_raises_not_owned_when_only_some_partitions_are_missing(
        self, lake: Lake, registrar: PartitionRegistrar
    ) -> None:
        foreign_table = lake.create_table(CONTRACT, owner="other-prod")
        lake.add_catalog_partition(CONTRACT, hourly("13"))

        with pytest.raises(NotOwned):
            registrar.register(
                foreign_table, [hourly_partition("13"), hourly_partition("14")]
            )

        assert lake.catalog_partition_values(CONTRACT) == {hourly("13")}
        assert saved_state(lake, "14") is None

    def test_leaves_the_recorded_states_untouched_when_the_creation_is_rejected(
        self, lake: Lake, registrar: PartitionRegistrar
    ) -> None:
        foreign_table = lake.create_table(CONTRACT, owner="other-prod")
        lake.add_catalog_partition(CONTRACT, hourly("13"))
        lake.add_catalog_partition(CONTRACT, hourly("15"))
        empty_candidate = registered_state("13").mark_empty_candidate(NOW)
        lake.state.save_partition(empty_candidate)
        lake.clock.advance(LATER)

        with pytest.raises(NotOwned):
            registrar.register(
                foreign_table,
                [
                    hourly_partition("13"),
                    hourly_partition("14"),
                    hourly_partition("15"),
                ],
            )

        assert saved_state(lake, "13") == empty_candidate
        assert saved_state(lake, "14") is None
        assert saved_state(lake, "15") is None
