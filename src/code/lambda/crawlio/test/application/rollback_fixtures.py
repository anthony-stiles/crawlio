import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.event_delivery import EventDelivery
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.rollback import RollbackPlan, RollbackService
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    Envelope,
    EventOrigin,
    SchemaChangeCause,
    SchemaChanged,
)
from crawlio.domain.evolution import (
    EvolutionAction,
    ResolutionMode,
    ResolvedChange,
    SchemaChange,
    SchemaComparator,
)
from crawlio.domain.identity import ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
)
from crawlio.ports.event_sink import PublishResult

from .application_fixtures import (
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    SHADOW_DATABASE,
    Lake,
    partition_key,
    table_contract,
    table_ref_of,
)

CONTRACT = table_contract()
RATES_CONTRACT = table_contract("rates")
SHADOW_CONTRACT = table_contract(database=SHADOW_DATABASE)
INVENTORY = table_ref_of(CONTRACT)
RATES = table_ref_of(RATES_CONTRACT)
ORIGINAL_ID = "change-1"
LATER_ID = "change-2"
OPERATOR_CORRELATION_ID = "operator-session-7"
ONE_HOUR = timedelta(hours=1)
FIVE_MINUTES = timedelta(minutes=5)
ONE_MICROSECOND = timedelta(microseconds=1)
COMPARATOR = SchemaComparator(ResolutionMode.BY_NAME)
INVENTORY_WITH_QUANTITY_AND_PRICE = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("price", "double"),)
)
ADDED_QUANTITY = COMPARATOR.compare(INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY).changes
SAMPLE_OBJECT = ObjectVersion(
    partition_key(CONTRACT, ("2026", "10", "28", "15"), "part-0.parquet"),
    2048,
    "etag-1",
)


class SimulatedCrash(Exception):
    pass


class Journal:
    def __init__(self) -> None:
        self.entries: list[str] = []

    def note(self, entry: str) -> None:
        self.entries.append(entry)

    def clear(self) -> None:
        self.entries.clear()


def _oldest_first(change: ChangeRecord) -> tuple[datetime, str]:
    return change.created_at, change.id


def do_nothing() -> None:
    return None


class Moment(Enum):
    AFTER_SCREENING = "after_screening"
    AFTER_CATALOG_READ = "after_catalog_read"
    BEFORE_RESTORE = "before_restore"


class Interlude:
    def __init__(self) -> None:
        self._action: Callable[[], None] = do_nothing
        self._moment: Moment | None = None
        self._is_ready = False

    def arm(
        self, action: Callable[[], None], moment: Moment = Moment.AFTER_SCREENING
    ) -> None:
        self._action = action
        self._moment = moment
        self._is_ready = moment is Moment.BEFORE_RESTORE

    def history_was_read(self) -> None:
        if self._moment is Moment.AFTER_SCREENING:
            self._is_ready = True

    def catalog_was_read(self) -> None:
        if self._moment is Moment.AFTER_CATALOG_READ:
            self._is_ready = True

    def next_operation(self) -> None:
        if self._moment is Moment.AFTER_SCREENING:
            self._fire_if_ready()

    def next_history_read(self) -> None:
        if self._moment is Moment.AFTER_CATALOG_READ:
            self._fire_if_ready()

    def restore_requested(self) -> None:
        if self._moment in (Moment.AFTER_SCREENING, Moment.BEFORE_RESTORE):
            self._fire_if_ready()

    def _fire_if_ready(self) -> None:
        if not self._is_ready:
            return
        action = self._action
        self._action = do_nothing
        self._moment = None
        self._is_ready = False
        action()


class ScriptedState(InMemoryStateStore):
    def __init__(self, journal: Journal, interlude: Interlude) -> None:
        super().__init__()
        self._journal = journal
        self._interlude = interlude
        self._rows: dict[tuple[TableRef, datetime, str], ChangeRecord] = {}
        self._crash_target: tuple[str, ChangeStatus] | None = None

    def seed(self, change: ChangeRecord) -> None:
        self._rows[(change.table, change.created_at, change.id)] = change

    def crash_before_recording(self, change_id: str, status: ChangeStatus) -> None:
        self._crash_target = (change_id, status)

    def record_change(self, change: ChangeRecord) -> None:
        self._interlude.next_operation()
        self._journal.note(f"record:{change.id}:{change.status.value}")
        self._crash_if_targeted(change)
        self.seed(change)

    def add_change(self, change: ChangeRecord) -> bool:
        self._interlude.next_operation()
        self._journal.note(f"add:{change.id}:{change.status.value}")
        self._crash_if_targeted(change)
        if self.find_change(change.table, change.id) is not None:
            return False
        self.seed(change)

        return True

    def find_change(self, ref: TableRef, change_id: str) -> ChangeRecord | None:
        self._interlude.next_history_read()
        self._interlude.history_was_read()

        return next((row for row in self._ordered(ref) if row.id == change_id), None)

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        self._interlude.next_history_read()
        self._interlude.history_was_read()

        return iter(
            [
                row
                for row in self._ordered(ref)
                if status is None or row.status is status
            ]
        )

    def _crash_if_targeted(self, change: ChangeRecord) -> None:
        if self._crash_target == (change.id, change.status):
            self._crash_target = None
            raise SimulatedCrash

    def _ordered(self, ref: TableRef) -> list[ChangeRecord]:
        rows = (row for (table, _, _), row in self._rows.items() if table == ref)

        return sorted(rows, key=_oldest_first)


class ScriptedCatalog(InMemoryCatalog):
    def __init__(self, journal: Journal, interlude: Interlude) -> None:
        super().__init__()
        self._journal = journal
        self._interlude = interlude
        self.restore_calls = 0
        self.crash_before_restore = False
        self.crash_after_restore = False
        self.is_vanished = False
        self.hides_versions = False
        self.after_restore: Callable[[], None] = do_nothing

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self._interlude.next_operation()
        table = super().get_table(ref)
        self._interlude.catalog_was_read()
        if table is None or self.is_vanished:
            return None
        if self.hides_versions:
            return replace(table, version_id=None)

        return table

    def restore(
        self, table: CatalogTable, snapshot: str, *, change_id: str | None = None
    ) -> None:
        self._interlude.restore_requested()
        self.restore_calls += 1
        self._journal.note("restore")
        if self.crash_before_restore:
            self.crash_before_restore = False
            raise SimulatedCrash
        super().restore(self._stored(table), snapshot, change_id=change_id)
        self.after_restore()
        if self.crash_after_restore:
            self.crash_after_restore = False
            raise SimulatedCrash

    def _stored(self, table: CatalogTable) -> CatalogTable:
        if not self.hides_versions:
            return table
        stored = super().get_table(table.ref)

        return table if stored is None else stored


class ScriptedSink(RecordingSink):
    def __init__(self, journal: Journal) -> None:
        super().__init__()
        self._journal = journal
        self.failures_remaining = 0
        self.attempts: list[tuple[str, ...]] = []

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        ids = tuple(envelope.id for envelope in envelopes)
        self.attempts.append(ids)
        for envelope_id in ids:
            self._journal.note(f"publish:{envelope_id}")
        if self.failures_remaining:
            self.failures_remaining -= 1

            return PublishResult(frozenset(ids))

        return super().publish(envelopes)


def rollback_id_of(change: ChangeRecord) -> str:
    identity = ["rollback", change.table.qualified_name, change.id]
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


def applied(changes: Sequence[SchemaChange]) -> tuple[ResolvedChange, ...]:
    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in changes
    )


def rollback_record_for(
    change: ChangeRecord,
    before: CatalogTable,
    status: ChangeStatus,
    created_at: datetime,
) -> ChangeRecord:
    return ChangeRecord(
        id=rollback_id_of(change),
        table=change.table,
        status=status,
        changes=change.changes,
        observed_fingerprint=before.schema.fingerprint(),
        sample_object=change.sample_object,
        previous_snapshot=InlineSnapshot.of(before.snapshot),
        created_at=created_at,
        base_version_id=before.version_id,
        target_fingerprint=None,
    )


def rollback_event_for(
    change: ChangeRecord,
    before: CatalogTable,
    restored: CatalogTable,
    occurred_at: datetime,
) -> SchemaChanged:
    return SchemaChanged(
        table=change.table,
        change_id=rollback_id_of(change),
        changes=tuple(resolved.change for resolved in change.changes),
        previous_fingerprint=before.schema.fingerprint(),
        fingerprint=restored.schema.fingerprint(),
        occurred_at=occurred_at,
        cause=SchemaChangeCause.ROLLBACK,
    )


def partition_location(contract: TableContract, values: tuple[str, ...]) -> S3Location:
    relative = contract.layout.render(values)

    return S3Location(contract.location.bucket, contract.location.key_for(relative))


def partition_state(
    contract: TableContract,
    values: tuple[str, ...],
    status: PartitionStatus,
    updated_at: datetime,
    location: S3Location | None = None,
) -> PartitionState:
    empty_since = updated_at if status is PartitionStatus.EMPTY_CANDIDATE else None

    return PartitionState(
        PartitionRef(table_ref_of(contract), contract.layout.names, values),
        status,
        partition_location(contract, values) if location is None else location,
        empty_since,
        updated_at,
    )


def build_service(lake: Lake, contracts: Sequence[TableContract]) -> RollbackService:
    router = SinkRouter([SinkRoute(lake.sink)])

    return RollbackService(
        lake.registry(*contracts),
        lake.owned,
        lake.state,
        lake.archive,
        EventDelivery(router, lake.envelopes),
        lake.clock,
    )


@dataclass(frozen=True, slots=True)
class Observed:
    table: CatalogTable | None
    rows: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]


class RollbackScene:
    def __init__(
        self,
        contract: TableContract = CONTRACT,
        configured: Sequence[TableContract] | None = None,
        parameters: Mapping[str, str] | None = None,
    ) -> None:
        self.contract = contract
        self.ref = table_ref_of(contract)
        self.configured = (contract,) if configured is None else tuple(configured)
        self.journal = Journal()
        self.interlude = Interlude()
        self.state = ScriptedState(self.journal, self.interlude)
        self.catalog = ScriptedCatalog(self.journal, self.interlude)
        self.sink = ScriptedSink(self.journal)
        self.lake = Lake.create()
        self.lake.state = self.state
        self.lake.catalog = self.catalog
        self.lake.owned = OwnedCatalog(self.catalog, DEPLOYMENT)
        self.lake.sink = self.sink
        self.clock = self.lake.clock
        self.lake.create_table(contract, parameters=parameters)

    def service(self) -> RollbackService:
        return build_service(self.lake, self.configured)

    def plan(self, change_id: str) -> RollbackPlan:
        return self.service().plan(self.ref, change_id)

    def apply(
        self, change_id: str, correlation_id: str = OPERATOR_CORRELATION_ID
    ) -> RollbackPlan:
        return self.service().apply(self.ref, change_id, correlation_id)

    def interrupted_apply(self, change_id: str) -> None:
        with pytest.raises(SimulatedCrash):
            self.apply(change_id)

    def current(self) -> CatalogTable:
        table = self.lake.table(self.contract)
        assert table is not None

        return table

    def evolve(
        self,
        change_id: str = ORIGINAL_ID,
        target: Schema = INVENTORY_WITH_QUANTITY,
        status: ChangeStatus = ChangeStatus.APPLIED,
    ) -> ChangeRecord:
        before = self.current()
        self.catalog.update_schema(before, target)
        record = ChangeRecord(
            id=change_id,
            table=self.ref,
            status=status,
            changes=applied(COMPARATOR.compare(before.schema, target).changes),
            observed_fingerprint=target.fingerprint(),
            sample_object=SAMPLE_OBJECT,
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=self.clock.now(),
            base_version_id=before.version_id,
            target_fingerprint=target.fingerprint(),
        )
        self.state.seed(record)

        return record

    def seed_change(
        self,
        change_id: str,
        status: ChangeStatus,
        at: datetime | None = None,
        table: TableRef | None = None,
    ) -> ChangeRecord:
        record = ChangeRecord(
            id=change_id,
            table=self.ref if table is None else table,
            status=status,
            changes=applied(ADDED_QUANTITY),
            observed_fingerprint=INVENTORY_WITH_QUANTITY_AND_PRICE.fingerprint(),
            sample_object=SAMPLE_OBJECT,
            previous_snapshot=InlineSnapshot.of(self.current().snapshot),
            created_at=self.clock.now() if at is None else at,
        )
        self.state.seed(record)

        return record

    def find(self, change_id: str) -> ChangeRecord | None:
        return self.state.find_change(self.ref, change_id)

    def status_of(self, change_id: str) -> ChangeStatus:
        record = self.find(change_id)
        assert record is not None, f"no change {change_id}"

        return record.status

    def add_partition(
        self,
        values: tuple[str, ...],
        status: PartitionStatus = PartitionStatus.REGISTERED,
        at: datetime | None = None,
        location: S3Location | None = None,
        contract: TableContract | None = None,
    ) -> PartitionState:
        state = partition_state(
            self.contract if contract is None else contract,
            values,
            status,
            self.clock.now() if at is None else at,
            location,
        )
        self.state.save_partition(state)

        return state

    def partition_states(self) -> list[PartitionState]:
        return [
            state
            for status in PartitionStatus
            for state in self.state.partitions_with_status(self.ref, status)
        ]

    def rollback_of(self, change: ChangeRecord) -> ChangeRecord | None:
        return self.find(rollback_id_of(change))

    def row_ids(self) -> list[str]:
        return sorted(row.id for row in self.state.changes(self.ref))

    def event_id_of(self, change: ChangeRecord) -> str:
        current = self.current()
        event = rollback_event_for(change, current, current, self.clock.now())

        return event.event_id

    def envelope_of(
        self, event: SchemaChanged, correlation_id: str = OPERATOR_CORRELATION_ID
    ) -> Envelope:
        return self.lake.envelopes.wrap(
            event, self.contract.mode, EventOrigin.OPERATOR, correlation_id
        )

    def observe(self) -> Observed:
        return Observed(
            self.lake.table(self.contract),
            tuple(self.state.changes(self.ref)),
            self.sink.published,
        )

    def assert_rolled_back_once(self, change: ChangeRecord) -> None:
        rollback_id = rollback_id_of(change)
        assert self.current().schema == INVENTORY_SCHEMA
        assert self.status_of(change.id) is ChangeStatus.ROLLED_BACK
        assert self.status_of(rollback_id) is ChangeStatus.APPLIED
        assert self.row_ids() == sorted([change.id, rollback_id])
        published_ids = {envelope.id for envelope in self.sink.published}
        assert published_ids == {self.event_id_of(change)}
