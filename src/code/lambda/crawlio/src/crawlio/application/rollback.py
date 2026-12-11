import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from crawlio.application.change_snapshots import SnapshotPreserver
from crawlio.application.event_delivery import EventDelivery, Provenance
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.config.registry import ContractRegistry
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventOrigin, SchemaChangeCause, SchemaChanged
from crawlio.domain.identity import TableRef
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
    SnapshotRef,
)
from crawlio.ports.archive import Archive
from crawlio.ports.catalog import CatalogConflict, NotOwned
from crawlio.ports.clock import Clock
from crawlio.ports.state_store import StateStore

_LANDED_STATUSES = frozenset({ChangeStatus.APPLIED, ChangeStatus.APPLYING})
_INTERFERING_STATUSES = frozenset(
    {ChangeStatus.APPLYING, ChangeStatus.APPLIED, ChangeStatus.ROLLED_BACK}
)
_CATALOGED_PARTITION_STATUSES = (
    PartitionStatus.REGISTERED,
    PartitionStatus.EMPTY_CANDIDATE,
)


class RollbackError(ValueError):
    pass


def rollback_change_id(change: ChangeRecord) -> str:
    identity = ["rollback", change.table.qualified_name, change.id]
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def _by_values(state: PartitionState) -> tuple[str, ...]:
    return state.partition.values


def _harmless_rollback_ids(
    change: ChangeRecord, history: tuple[ChangeRecord, ...]
) -> frozenset[str]:
    finished = (
        rollback_change_id(other)
        for other in history
        if other.status is ChangeStatus.ROLLED_BACK
    )

    return frozenset((*finished, rollback_change_id(change)))


@dataclass(frozen=True, slots=True)
class RollbackPlan:
    change: ChangeRecord
    table: CatalogTable
    snapshot: str
    partitions: tuple[PartitionState, ...]

    def lines(self) -> tuple[str, ...]:
        return (
            f"change {self.change.id} ({self.change.status.value})",
            *(f"  {resolved.change.describe()}" for resolved in self.change.changes),
            f"current table version {self.table.version_id or '-'}",
            *self._partition_lines(),
        )

    def _partition_lines(self) -> tuple[str, ...]:
        if not self.partitions:
            return ("no partitions were created after the change",)

        return (
            "partitions created after the change (they stay as they are):",
            *(
                f"  {'/'.join(state.partition.values)} at {state.location.uri}"
                for state in self.partitions
            ),
        )


@dataclass(frozen=True, slots=True)
class _Request:
    contract: TableContract
    change: ChangeRecord
    snapshot: str


class RollbackService:
    def __init__(
        self,
        registry: ContractRegistry,
        catalog: OwnedCatalog,
        state: StateStore,
        archive: Archive,
        delivery: EventDelivery,
        clock: Clock,
    ) -> None:
        self._registry = registry
        self._catalog = catalog
        self._state = state
        self._archive = archive
        self._snapshots = SnapshotPreserver(archive)
        self._delivery = delivery
        self._clock = clock

    def plan(self, table: TableRef, change_id: str) -> RollbackPlan:
        request = self._screened(self._require_contract(table), table, change_id)
        self._require_no_blocking_change(request.change)
        current = self._require_catalog_table(table)

        return self._plan_of(request, current)

    def apply(
        self, table: TableRef, change_id: str, correlation_id: str
    ) -> RollbackPlan:
        contract = self._require_contract(table)
        observed = self._catalog.get_table(table)
        request = self._screened(contract, table, change_id)
        staged = self._state.find_change(table, rollback_change_id(request.change))
        if staged is not None and staged.status is ChangeStatus.APPLYING:
            return self._resume(request, staged, correlation_id)
        if staged is not None and staged.status is ChangeStatus.APPLIED:
            return self._finish(request, observed)
        self._require_no_blocking_change(request.change)

        return self._apply_afresh(request, staged, observed, correlation_id)

    def _apply_afresh(
        self,
        request: _Request,
        superseded: ChangeRecord | None,
        observed: CatalogTable | None,
        correlation_id: str,
    ) -> RollbackPlan:
        current = self._require_owned_table(request, observed)
        staged = self._stage(request.change, current, superseded)

        return self._restore_and_complete(request, staged, current, correlation_id)

    def _resume(
        self, request: _Request, staged: ChangeRecord, correlation_id: str
    ) -> RollbackPlan:
        current = self._catalog.get_table(staged.table)
        if current is None:
            return self._abandon(
                request,
                staged,
                current,
                f"table {staged.table.qualified_name} is not in the catalog; "
                f"the interrupted rollback was abandoned",
            )
        if self._changed_since(staged):
            return self._abandon(
                request,
                staged,
                current,
                f"table {staged.table.qualified_name} changed before the rollback "
                f"landed; plan the rollback again",
            )
        self._require_no_blocking_change(request.change)
        if self._restore_landed(staged, current):
            return self._complete(request, staged, current, correlation_id)

        return self._restore_and_complete(request, staged, current, correlation_id)

    def _restore_and_complete(
        self,
        request: _Request,
        staged: ChangeRecord,
        current: CatalogTable,
        correlation_id: str,
    ) -> RollbackPlan:
        try:
            self._catalog.restore(current, request.snapshot, change_id=staged.id)
        except CatalogConflict:
            return self._abandon(
                request,
                staged,
                current,
                f"table {staged.table.qualified_name} was changed concurrently; "
                f"plan the rollback again",
            )

        return self._complete(request, staged, current, correlation_id)

    def _abandon(
        self,
        request: _Request,
        staged: ChangeRecord,
        observed: CatalogTable | None,
        reason: str,
    ) -> RollbackPlan:
        latest = self._state.find_change(staged.table, staged.id)
        if latest is not None and latest.status is ChangeStatus.APPLIED:
            return self._finish(request, observed)
        if latest != staged:
            raise RollbackError(
                f"a rollback of change {request.change.id!r} was taken over by "
                f"another attempt; rerun apply to resume it"
            )

        raise self._supersede(staged, reason)

    def _finish(self, request: _Request, observed: CatalogTable | None) -> RollbackPlan:
        current = self._require_present(request.change.table, observed)
        self._mark_rolled_back(request.change)

        return self._plan_of(request, current)

    def _complete(
        self,
        request: _Request,
        staged: ChangeRecord,
        before: CatalogTable,
        correlation_id: str,
    ) -> RollbackPlan:
        restored = self._require_catalog_table(request.change.table)
        self._deliver(request, staged, restored, correlation_id)
        self._state.record_change(staged.with_status(ChangeStatus.APPLIED))
        self._mark_rolled_back(request.change)

        return self._plan_of(request, before)

    def _screened(
        self, contract: TableContract, table: TableRef, change_id: str
    ) -> _Request:
        change = self._find_applied_change(table, change_id)
        self._require_not_a_rollback(change)
        snapshot = self._require_previous_snapshot(change)

        return _Request(contract, change, self._load(snapshot))

    def _plan_of(self, request: _Request, table: CatalogTable) -> RollbackPlan:
        return RollbackPlan(
            request.change,
            table,
            request.snapshot,
            self._created_partitions(request.change),
        )

    def _require_contract(self, table: TableRef) -> TableContract:
        contract = self._registry.contract(table.database, table.name)
        if contract is None:
            raise RollbackError(f"table {table.qualified_name} is not in the config")

        return contract

    def _find_applied_change(self, table: TableRef, change_id: str) -> ChangeRecord:
        change = self._state.find_change(table, change_id)
        if change is None:
            raise RollbackError(
                f"table {table.qualified_name} has no change {change_id!r}"
            )
        if change.status is not ChangeStatus.APPLIED:
            raise RollbackError(
                f"change {change_id!r} is {change.status.value}; "
                f"only applied changes can be rolled back"
            )

        return change

    def _require_previous_snapshot(self, change: ChangeRecord) -> SnapshotRef:
        if change.previous_snapshot is None:
            raise RollbackError(f"change {change.id!r} has no previous snapshot")

        return change.previous_snapshot

    def _require_not_a_rollback(self, change: ChangeRecord) -> None:
        for original in self._state.changes(change.table):
            if rollback_change_id(original) == change.id:
                raise RollbackError(
                    f"change {change.id!r} rolls back change {original.id!r} "
                    f"and cannot be rolled back"
                )

    def _require_no_blocking_change(self, change: ChangeRecord) -> None:
        history = tuple(self._state.changes(change.table))
        harmless_ids = _harmless_rollback_ids(change, history)
        blocking_ids = [
            other.id
            for other in history
            if other.status in _LANDED_STATUSES
            and other.created_at > change.created_at
            and other.id not in harmless_ids
        ]
        if blocking_ids:
            raise RollbackError(
                f"change {change.id!r} was followed by changes {blocking_ids}; "
                f"roll those back first"
            )

    def _changed_since(self, staged: ChangeRecord) -> bool:
        return any(
            other.status in _INTERFERING_STATUSES
            and other.created_at > staged.created_at
            for other in self._state.changes(staged.table)
        )

    def _require_catalog_table(self, table: TableRef) -> CatalogTable:
        return self._require_present(table, self._catalog.get_table(table))

    @staticmethod
    def _require_present(table: TableRef, current: CatalogTable | None) -> CatalogTable:
        if current is None:
            raise RollbackError(f"table {table.qualified_name} is not in the catalog")

        return current

    def _require_owned_table(
        self, request: _Request, observed: CatalogTable | None
    ) -> CatalogTable:
        current = self._require_present(request.change.table, observed)
        if not current.is_owned_by(request.contract.deployment):
            raise NotOwned(current.ref, current.owner, request.contract.deployment)

        return current

    def _created_partitions(self, change: ChangeRecord) -> tuple[PartitionState, ...]:
        cataloged = (
            state
            for status in _CATALOGED_PARTITION_STATUSES
            for state in self._state.partitions_with_status(change.table, status)
        )
        created = (
            state for state in cataloged if state.updated_at >= change.created_at
        )

        return tuple(sorted(created, key=_by_values))

    def _stage(
        self,
        change: ChangeRecord,
        current: CatalogTable,
        superseded: ChangeRecord | None,
    ) -> ChangeRecord:
        identity = rollback_change_id(change)
        staged = ChangeRecord(
            id=identity,
            table=change.table,
            status=ChangeStatus.APPLYING,
            changes=change.changes,
            observed_fingerprint=current.schema.fingerprint(),
            sample_object=change.sample_object,
            previous_snapshot=self._snapshots.preserve(current, identity),
            created_at=self._staging_time(superseded),
            base_version_id=current.version_id,
            target_fingerprint=None,
        )
        if superseded is None:
            self._claim(change, staged)
        else:
            self._state.record_change(staged)

        return staged

    def _claim(self, change: ChangeRecord, staged: ChangeRecord) -> None:
        if not self._state.add_change(staged):
            raise RollbackError(
                f"a rollback of change {change.id!r} is already in progress; "
                f"rerun apply to resume it"
            )

    def _staging_time(self, superseded: ChangeRecord | None) -> datetime:
        if superseded is None:
            return self._clock.now()

        return superseded.created_at

    @staticmethod
    def _restore_landed(staged: ChangeRecord, current: CatalogTable) -> bool:
        return (
            current.version_id is not None
            and current.version_id != staged.base_version_id
        )

    def _deliver(
        self,
        request: _Request,
        staged: ChangeRecord,
        restored: CatalogTable,
        correlation_id: str,
    ) -> None:
        event = SchemaChanged(
            table=staged.table,
            change_id=staged.id,
            changes=tuple(resolved.change for resolved in request.change.changes),
            previous_fingerprint=staged.observed_fingerprint,
            fingerprint=restored.schema.fingerprint(),
            occurred_at=staged.created_at,
            cause=SchemaChangeCause.ROLLBACK,
        )
        provenance = Provenance(
            request.contract.mode, EventOrigin.OPERATOR, correlation_id
        )
        self._delivery.deliver((event,), provenance)

    def _mark_rolled_back(self, change: ChangeRecord) -> None:
        self._state.record_change(change.with_status(ChangeStatus.ROLLED_BACK))

    def _supersede(self, staged: ChangeRecord, reason: str) -> RollbackError:
        self._state.record_change(staged.with_status(ChangeStatus.SUPERSEDED))

        return RollbackError(reason)

    def _load(self, snapshot: SnapshotRef) -> str:
        if isinstance(snapshot, InlineSnapshot):
            return snapshot.snapshot

        return self._archive.get(snapshot.uri).decode()
