from collections.abc import Sequence
from datetime import datetime

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.identity import PartitionRef
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore


class PartitionRegistrar:
    def __init__(self, catalog: OwnedCatalog, state: StateStore, clock: Clock) -> None:
        self._catalog = catalog
        self._state = state
        self._clock = clock

    def register(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> tuple[CatalogPartition, ...]:
        requested = self._first_of_each(partitions)
        if not requested:
            return ()
        missing = self._missing_in_catalog(table, requested)
        self._create(table, missing)
        self._save_registered_states(table, requested)

        return missing

    @staticmethod
    def _first_of_each(
        partitions: Sequence[CatalogPartition],
    ) -> tuple[CatalogPartition, ...]:
        first_by_values: dict[PartitionValues, CatalogPartition] = {}
        for partition in partitions:
            first_by_values.setdefault(partition.values, partition)

        return tuple(first_by_values.values())

    def _missing_in_catalog(
        self, table: CatalogTable, requested: tuple[CatalogPartition, ...]
    ) -> tuple[CatalogPartition, ...]:
        existing = self._catalog.get_partitions(
            table, [partition.values for partition in requested]
        )

        return tuple(
            partition for partition in requested if partition.values not in existing
        )

    def _create(
        self, table: CatalogTable, missing: tuple[CatalogPartition, ...]
    ) -> None:
        if missing:
            self._catalog.create_partitions(table, missing)

    def _save_registered_states(
        self, table: CatalogTable, partitions: tuple[CatalogPartition, ...]
    ) -> None:
        now = self._clock.now()
        for partition in partitions:
            state = self._registered_state(table, partition, now)
            if state is not None:
                self._state.save_partition(state)

    def _registered_state(
        self, table: CatalogTable, partition: CatalogPartition, now: datetime
    ) -> PartitionState | None:
        existing = self._state.find_partition(table.ref, partition.values)
        if existing is None:
            reference = PartitionRef(table.ref, table.partition_keys, partition.values)

            return PartitionState.registered(reference, partition.location, now)
        if existing.status is PartitionStatus.REGISTERED:
            return None

        return existing.mark_registered(now)
