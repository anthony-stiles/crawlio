from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from crawlio.application.event_delivery import (
    DeliveryFailed,
    EventDelivery,
    Provenance,
)
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_deletion import PartitionDeletion, PendingRemoval
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.sink_router import SinkRouter
from crawlio.config.registry import ContractRegistry
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    DomainEvent,
    EnvelopeFactory,
    EventOrigin,
    LayoutViolation,
    ObjectRejected,
    PartitionAvailable,
    PartitionEmptyCandidate,
    RegisteredObject,
    SchemaChanged,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import PartitionState
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.ports.catalog import NotOwned
from crawlio.ports.clock import Clock
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.state_store import StateStore

REMOVAL_REASON = "empty_beyond_grace"
VIOLATION_REASON = "directory does not match the partition layout"


class RepairError(ValueError):
    pass


class RepairPublishFailed(DeliveryFailed):
    pass


class RepairOutcome(StrEnum):
    REGISTERED = "registered"
    MARKED_EMPTY = "marked_empty"
    REMOVED = "removed"
    REPORTED = "reported"
    SKIPPED = "skipped"
    QUARANTINED = "quarantined"
    REJECTED = "rejected"
    NOT_OWNED = "not_owned"
    CONFLICTED = "conflicted"
    DRY_RUN = "dry_run"


@dataclass(frozen=True, slots=True)
class _Repair:
    outcome: RepairOutcome
    events: tuple[DomainEvent, ...] = ()
    removal: PendingRemoval | None = None


_SKIPPED = _Repair(RepairOutcome.SKIPPED)
_NOT_OWNED = _Repair(RepairOutcome.NOT_OWNED)

OUTCOMES_WITHOUT_REGISTRATION = {
    CommitDecision.QUARANTINED: RepairOutcome.QUARANTINED,
    CommitDecision.TABLE_MISSING: RepairOutcome.QUARANTINED,
    CommitDecision.NOT_OWNED: RepairOutcome.NOT_OWNED,
    CommitDecision.CONFLICTED: RepairOutcome.CONFLICTED,
}


def _key_of(version: ObjectVersion) -> str:
    return version.key.key


def _partition_of(table: CatalogTable, item: ReconcileItem) -> PartitionRef:
    return PartitionRef(table.ref, table.partition_keys, item.values)


def _registered_objects(
    objects: Sequence[ObjectVersion], newest_count: RecordCount
) -> tuple[RegisteredObject, ...]:
    *others, newest = objects
    unknown = [RegisteredObject(version, RecordCount.unknown()) for version in others]

    return (*unknown, RegisteredObject(newest, newest_count))


class PartitionRepair:
    def __init__(
        self,
        registry: ContractRegistry,
        objects: ObjectStore,
        contents: PartitionContents,
        inspectors: InspectorFactory,
        committer: SchemaCommitter,
        registrar: PartitionRegistrar,
        catalog: OwnedCatalog,
        state: StateStore,
        router: SinkRouter,
        envelopes: EnvelopeFactory,
        clock: Clock,
    ) -> None:
        self._registry = registry
        self._objects = objects
        self._contents = contents
        self._inspectors = inspectors
        self._committer = committer
        self._registrar = registrar
        self._catalog = catalog
        self._state = state
        self._delivery = EventDelivery(router, envelopes)
        self._clock = clock
        self._deletion = PartitionDeletion(catalog, state, clock)

    def apply(self, item: ReconcileItem, correlation_id: str) -> RepairOutcome:
        contract = self._contract_of(item)
        if not item.apply:
            return RepairOutcome.DRY_RUN
        repair = self._repair(contract, item)
        self._publish(contract, repair.events, correlation_id)
        self._confirm_delivery(item.table, repair)

        return repair.outcome

    def _contract_of(self, item: ReconcileItem) -> TableContract:
        contract = self._registry.contract(item.table.database, item.table.name)
        if contract is None:
            raise RepairError(f"no contract for table {item.table.qualified_name}")

        return contract

    def _repair(self, contract: TableContract, item: ReconcileItem) -> _Repair:
        try:
            return self._repair_owned_table(contract, item)
        except NotOwned:
            return _NOT_OWNED

    def _repair_owned_table(
        self, contract: TableContract, item: ReconcileItem
    ) -> _Repair:
        table = self._catalog.get_table(item.table)
        if table is not None and not table.is_owned_by(contract.deployment):
            return _NOT_OWNED
        if item.action is ReconcileAction.REGISTER:
            return self._register(contract, item)
        if table is None:
            return _SKIPPED

        return self._repair_existing_table(contract, item, table)

    def _repair_existing_table(
        self, contract: TableContract, item: ReconcileItem, table: CatalogTable
    ) -> _Repair:
        match item.action:
            case ReconcileAction.MARK_EMPTY:
                return self._mark_empty(contract, item, table)
            case ReconcileAction.REMOVE:
                return self._remove(contract, item, table)
            case _:
                return self._report_violation(item)

    def _register(self, contract: TableContract, item: ReconcileItem) -> _Repair:
        objects = sorted(
            self._contents.data_objects(contract, item.location), key=_key_of
        )
        if not objects:
            return _SKIPPED
        try:
            inspection = self._inspect(contract, objects[-1])
        except InspectionError as error:
            return self._reject(item, objects[-1], error)

        return self._commit_and_register(contract, item, objects, inspection)

    def _inspect(
        self, contract: TableContract, version: ObjectVersion
    ) -> InspectionResult:
        inspector = self._inspectors.for_contract(contract)

        return inspector.inspect(self._objects.open(version))

    def _reject(
        self, item: ReconcileItem, version: ObjectVersion, error: InspectionError
    ) -> _Repair:
        rejected = ObjectRejected(item.table, version, str(error), self._clock.now())

        return _Repair(RepairOutcome.REJECTED, (rejected,))

    def _commit_and_register(
        self,
        contract: TableContract,
        item: ReconcileItem,
        objects: Sequence[ObjectVersion],
        inspection: InspectionResult,
    ) -> _Repair:
        commit = self._committer.commit(contract, inspection.schema, objects[-1])
        if not commit.decision.registers_data or commit.table is None:
            return self._without_registration(commit)
        announcements = self._register_partition(
            commit.table, item, _registered_objects(objects, inspection.record_count)
        )

        return _Repair(RepairOutcome.REGISTERED, (*commit.events, *announcements))

    @staticmethod
    def _without_registration(commit: SchemaCommit) -> _Repair:
        outcome = OUTCOMES_WITHOUT_REGISTRATION.get(
            commit.decision, RepairOutcome.SKIPPED
        )

        return _Repair(outcome, commit.events)

    def _register_partition(
        self,
        table: CatalogTable,
        item: ReconcileItem,
        objects: tuple[RegisteredObject, ...],
    ) -> tuple[PartitionAvailable, ...]:
        partition = CatalogPartition(item.values, item.location)
        self._registrar.register(table, [partition])

        return PartitionAvailable.announcements(
            _partition_of(table, item), item.location, objects, self._clock.now()
        )

    def _mark_empty(
        self, contract: TableContract, item: ReconcileItem, table: CatalogTable
    ) -> _Repair:
        if not self._is_cataloged_without_data(contract, item, table):
            return _SKIPPED
        now = self._clock.now()
        state = self._state_of(table, item, now).mark_empty_candidate(now)
        self._state.save_partition(state)
        empty_since = state.empty_since or now
        event = PartitionEmptyCandidate(
            _partition_of(table, item), item.location, empty_since, empty_since
        )

        return _Repair(RepairOutcome.MARKED_EMPTY, (event,))

    def _state_of(
        self, table: CatalogTable, item: ReconcileItem, now: datetime
    ) -> PartitionState:
        existing = self._state.find_partition(table.ref, item.values)
        if existing is not None:
            return existing

        return PartitionState.registered(_partition_of(table, item), item.location, now)

    def _remove(
        self, contract: TableContract, item: ReconcileItem, table: CatalogTable
    ) -> _Repair:
        expired = self._expired_candidate(item, contract.removal_grace)
        if expired is None or self._contents.has_data(contract, item.location):
            return _SKIPPED
        pending = self._deletion.remove(table, expired, REMOVAL_REASON)

        return _Repair(RepairOutcome.REMOVED, (pending.event,), pending)

    def _expired_candidate(
        self, item: ReconcileItem, grace: timedelta
    ) -> PartitionState | None:
        state = self._state.find_partition(item.table, item.values)
        if state is None or state.empty_since is None:
            return None
        if state.empty_since + grace > self._clock.now():
            return None

        return state

    def _is_cataloged_without_data(
        self, contract: TableContract, item: ReconcileItem, table: CatalogTable
    ) -> bool:
        if item.values not in self._catalog.get_partitions(table, [item.values]):
            return False

        return not self._contents.has_data(contract, item.location)

    def _report_violation(self, item: ReconcileItem) -> _Repair:
        directory = ObjectKey(item.location.bucket, item.location.prefix)
        violation = LayoutViolation(
            item.table, directory, VIOLATION_REASON, self._clock.now()
        )

        return _Repair(RepairOutcome.REPORTED, (violation,))

    def _publish(
        self,
        contract: TableContract,
        events: Sequence[DomainEvent],
        correlation_id: str,
    ) -> None:
        provenance = Provenance(contract.mode, EventOrigin.RECONCILE, correlation_id)
        try:
            self._delivery.deliver(events, provenance)
        except DeliveryFailed as failure:
            raise RepairPublishFailed(failure.failed_ids) from failure

    def _confirm_delivery(self, table: TableRef, repair: _Repair) -> None:
        schema_change_ids = [
            event.event_id
            for event in repair.events
            if isinstance(event, SchemaChanged)
        ]
        self._committer.confirm_delivered(table, schema_change_ids)
        if repair.removal is not None:
            self._deletion.confirm(repair.removal)
