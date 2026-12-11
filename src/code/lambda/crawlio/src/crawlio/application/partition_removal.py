from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_deletion import PartitionDeletion, PendingRemoval
from crawlio.config.registry import ContractRegistry, LocatedObject
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import DomainEvent, PartitionEmptyCandidate
from crawlio.domain.identity import PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.object_events import ObjectEvent, ObjectEventKind
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore

LIFECYCLE_EXPIRED_REASON = "lifecycle_expired"


class RemovalError(ValueError):
    pass


class RemovalOutcome(StrEnum):
    IGNORED = "ignored"
    NOT_OWNED = "not_owned"
    MARKED_EMPTY = "marked_empty"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class Removal:
    outcome: RemovalOutcome
    contract: TableContract | None = None
    events: tuple[DomainEvent, ...] = ()
    pending: PendingRemoval | None = None


@dataclass(frozen=True, slots=True)
class _RemovedPartition:
    contract: TableContract
    table: CatalogTable
    values: PartitionValues

    @property
    def reference(self) -> PartitionRef:
        return PartitionRef(self.table.ref, self.table.partition_keys, self.values)

    @property
    def directory(self) -> S3Location:
        return PartitionContents.directory_of(self.contract, self.values)

    def result(
        self,
        outcome: RemovalOutcome,
        events: tuple[DomainEvent, ...] = (),
        pending: PendingRemoval | None = None,
    ) -> Removal:
        return Removal(outcome, self.contract, events, pending)


class PartitionRemoval:
    def __init__(
        self,
        registry: ContractRegistry,
        catalog: OwnedCatalog,
        contents: PartitionContents,
        state: StateStore,
        clock: Clock,
    ) -> None:
        self._registry = registry
        self._catalog = catalog
        self._contents = contents
        self._state = state
        self._clock = clock
        self._deletion = PartitionDeletion(catalog, state, clock)

    def handle(self, event: ObjectEvent) -> Removal:
        self._require_removal(event)
        resolution = self._registry.resolve(event.key.bucket, event.key.key)
        if not isinstance(resolution, LocatedObject):
            return Removal(RemovalOutcome.IGNORED)

        return self._handle_located(event.kind, resolution)

    def confirm(self, removal: Removal) -> None:
        if removal.pending is not None:
            self._deletion.confirm(removal.pending)

    @staticmethod
    def _require_removal(event: ObjectEvent) -> None:
        if event.kind is ObjectEventKind.CREATED:
            raise RemovalError(
                f"expected a removal but got a {event.kind.value} event "
                f"for {event.key.uri}"
            )

    def _handle_located(self, kind: ObjectEventKind, located: LocatedObject) -> Removal:
        contract = located.contract
        if not contract.layout.keys:
            return Removal(RemovalOutcome.IGNORED, contract)
        table = self._catalog.get_table(TableRef(contract.database, contract.name))
        if table is None:
            return Removal(RemovalOutcome.IGNORED, contract)
        if not table.is_owned_by(contract.deployment):
            return Removal(RemovalOutcome.NOT_OWNED, contract)

        partition = _RemovedPartition(contract, table, located.partition.values)

        return self._handle_owned(kind, partition)

    def _handle_owned(
        self, kind: ObjectEventKind, partition: _RemovedPartition
    ) -> Removal:
        if self._contents.has_data(partition.contract, partition.directory):
            return partition.result(RemovalOutcome.IGNORED)
        if kind is ObjectEventKind.REMOVED:
            return self._mark_empty(partition)

        return self._expire(partition)

    def _mark_empty(self, partition: _RemovedPartition) -> Removal:
        if not self._exists_in_catalog(partition):
            return partition.result(RemovalOutcome.IGNORED)
        now = self._clock.now()
        state = self._state_of(partition, now).mark_empty_candidate(now)
        self._state.save_partition(state)
        empty_since = state.empty_since or now
        event = PartitionEmptyCandidate(
            partition.reference,
            partition.directory,
            empty_since=empty_since,
            occurred_at=empty_since,
        )

        return partition.result(RemovalOutcome.MARKED_EMPTY, (event,))

    def _expire(self, partition: _RemovedPartition) -> Removal:
        if self._exists_in_catalog(partition):
            return self._remove(partition, self._state_of(partition, self._clock.now()))

        return self._remove_earlier_deleted(partition)

    def _remove_earlier_deleted(self, partition: _RemovedPartition) -> Removal:
        state = self._state.find_partition(partition.table.ref, partition.values)
        if state is None or state.status is PartitionStatus.REMOVED:
            return partition.result(RemovalOutcome.IGNORED)

        return self._remove(partition, state)

    def _remove(self, partition: _RemovedPartition, state: PartitionState) -> Removal:
        pending = self._deletion.remove(
            partition.table, state, LIFECYCLE_EXPIRED_REASON
        )

        return partition.result(RemovalOutcome.REMOVED, (pending.event,), pending)

    def _exists_in_catalog(self, partition: _RemovedPartition) -> bool:
        existing = self._catalog.get_partitions(partition.table, [partition.values])

        return partition.values in existing

    def _state_of(self, partition: _RemovedPartition, now: datetime) -> PartitionState:
        existing = self._state.find_partition(partition.table.ref, partition.values)
        if existing is None or existing.status is PartitionStatus.REMOVED:
            return PartitionState.registered(
                partition.reference, partition.directory, now
            )

        return existing
