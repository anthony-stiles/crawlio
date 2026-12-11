from dataclasses import dataclass, replace

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import PartitionRemoved
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore


class DeletionError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class PendingRemoval:
    event: PartitionRemoved
    removed_state: PartitionState


class PartitionDeletion:
    def __init__(self, catalog: OwnedCatalog, state: StateStore, clock: Clock) -> None:
        self._catalog = catalog
        self._state = state
        self._clock = clock

    def remove(
        self, table: CatalogTable, state: PartitionState, reason: str
    ) -> PendingRemoval:
        self._require_not_removed(state)
        settled = self._delete_if_catalogued(table, state)
        event = PartitionRemoved(
            settled.partition,
            settled.location,
            reason=reason,
            occurred_at=settled.updated_at,
        )

        return PendingRemoval(event, settled.mark_removed(settled.updated_at))

    def confirm(self, pending: PendingRemoval) -> None:
        self._state.save_partition(pending.removed_state)

    @staticmethod
    def _require_not_removed(state: PartitionState) -> None:
        if state.status is PartitionStatus.REMOVED:
            raise DeletionError(
                f"partition {state.partition.values} of {state.partition.table} "
                f"is already removed"
            )

    def _delete_if_catalogued(
        self, table: CatalogTable, state: PartitionState
    ) -> PartitionState:
        values = state.partition.values
        if values not in self._catalog.get_partitions(table, [values]):
            return state
        marker = replace(state, updated_at=self._clock.now())
        self._state.save_partition(marker)
        self._catalog.delete_partitions(table, [values])

        return marker
