import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, CrashTiming, PortCall
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.partition_deletion import PartitionDeletion
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope
from crawlio.domain.object_events import ObjectEventKind
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    Claim,
    PartitionState,
    PartitionStatus,
    Receipt,
    ReceiptStatus,
)
from crawlio.ports.event_sink import PublishResult

from ..application.application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    table_contract,
)
from ..application.ingest_fixtures import (
    CONTRACT,
    MANUAL_CONTRACT,
    NOT_PARQUET,
    OTHER_VALUES,
    QUANTITY_FILE,
    STRICT_CONTRACT,
    VALUES,
    inventory_rows,
)
from .convergence import ANNOUNCEMENTS, EVENTS

BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)
OBSERVABLE_SCHEMAS = (INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY)


@dataclass(frozen=True, slots=True)
class StoredObject:
    values: tuple[str, ...]
    file_name: str
    data: bytes


@dataclass(frozen=True, slots=True)
class FlowEvent:
    kind: ObjectEventKind
    stored: StoredObject


@dataclass(frozen=True, slots=True)
class IngestFlow:
    name: str
    contract: TableContract
    table: Schema | None
    settled: tuple[StoredObject, ...]
    earlier: tuple[FlowEvent, ...]
    events: tuple[FlowEvent, ...]
    outcomes: tuple[IngestOutcome, ...]
    trace: tuple[PortCall, ...]


INVENTORY_FIRST = StoredObject(VALUES, "first.parquet", inventory_rows(3))
INVENTORY_SECOND = StoredObject(VALUES, "second.parquet", inventory_rows(2))
INVENTORY_OTHER_HOUR = StoredObject(OTHER_VALUES, "third.parquet", inventory_rows(4))
WITH_QUANTITY = StoredObject(VALUES, "wider.parquet", QUANTITY_FILE)
CORRUPT = StoredObject(VALUES, "corrupt.parquet", NOT_PARQUET)

REPLAYED_FROM_STAGED_ENVELOPES = {
    "register-new-partition": (
        "after receipts.stage #1",
        "before sink.publish #1",
        "after sink.publish #1",
        "before receipts.complete #1",
    ),
    "register-existing-partition": (
        "after receipts.stage #1",
        "before sink.publish #1",
        "after sink.publish #1",
        "before receipts.complete #1",
    ),
    "register-batch": (
        "after receipts.stage #1",
        "before receipts.stage #2",
        "after receipts.stage #2",
        "before sink.publish #1",
        "after sink.publish #1",
        "before receipts.complete #1",
        "after receipts.complete #1",
        "before receipts.complete #2",
    ),
    "register-batch-same-partition": (
        "after receipts.stage #1",
        "before receipts.stage #2",
        "after receipts.stage #2",
        "before sink.publish #1",
        "after sink.publish #1",
        "before receipts.complete #1",
        "after receipts.complete #1",
        "before receipts.complete #2",
    ),
    "bootstrap-first-object": (
        "after receipts.stage #1",
        "before sink.publish #1",
        "after sink.publish #1",
        "before state.changes #1",
        "after state.changes #1",
        "before state.record_change #1",
        "after state.record_change #1",
        "before receipts.complete #1",
    ),
    "evolve-adds-column": (
        "after receipts.stage #1",
        "before sink.publish #1",
        "after sink.publish #1",
        "before state.changes #1",
        "after state.changes #1",
        "before state.record_change #1",
        "after state.record_change #1",
        "before receipts.complete #1",
    ),
    "propose-change": (
        "after receipts.stage #1",
        "before sink.publish #1",
        "after sink.publish #1",
        "before receipts.complete #1",
    ),
}
STAGED_REPLAY_POINTS = {
    (flow, point)
    for flow, points in REPLAYED_FROM_STAGED_ENVELOPES.items()
    for point in points
}
SPLIT_PARTITION_EVENT_GAP = (
    "a replayed partial batch publishes the unstaged same-partition object "
    "as a second PartitionAvailable, announcing it under two ids"
)
SPLIT_PARTITION_INVARIANTS = (EVENTS, ANNOUNCEMENTS)
KNOWN_EVENT_GAPS: dict[tuple[str, str], str] = {
    ("register-batch-same-partition", point): SPLIT_PARTITION_EVENT_GAP
    for point in ("after receipts.stage #1", "before receipts.stage #2")
}

CREATED = ObjectEventKind.CREATED
REMOVED = ObjectEventKind.REMOVED
EXPIRED = ObjectEventKind.LIFECYCLE_EXPIRED

FLOWS = (
    IngestFlow(
        name="register-new-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.REGISTERED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="register-existing-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(INVENTORY_FIRST,),
        earlier=(),
        events=(FlowEvent(CREATED, INVENTORY_SECOND),),
        outcomes=(IngestOutcome.REGISTERED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="register-batch",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(
            FlowEvent(CREATED, INVENTORY_FIRST),
            FlowEvent(CREATED, INVENTORY_OTHER_HOUR),
        ),
        outcomes=(IngestOutcome.REGISTERED, IngestOutcome.REGISTERED),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="register-batch-same-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(
            FlowEvent(CREATED, INVENTORY_FIRST),
            FlowEvent(CREATED, INVENTORY_SECOND),
        ),
        outcomes=(IngestOutcome.REGISTERED, IngestOutcome.REGISTERED),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="bootstrap-first-object",
        contract=BOOTSTRAP_CONTRACT,
        table=None,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.REGISTERED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_FIND_CHANGE,
            PortCall.STATE_ADD_CHANGE,
            PortCall.CATALOG_CREATE_TABLE,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_REMEMBER_SCHEMA,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.STATE_CHANGES,
            PortCall.STATE_RECORD_CHANGE,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="evolve-adds-column",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, WITH_QUANTITY),),
        outcomes=(IngestOutcome.REGISTERED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_FIND_CHANGE,
            PortCall.STATE_ADD_CHANGE,
            PortCall.CATALOG_UPDATE_SCHEMA,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_REMEMBER_SCHEMA,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.STATE_CHANGES,
            PortCall.STATE_RECORD_CHANGE,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="propose-change",
        contract=MANUAL_CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, WITH_QUANTITY),),
        outcomes=(IngestOutcome.REGISTERED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.STATE_ADD_CHANGE,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.CATALOG_CREATE_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="quarantine-change",
        contract=STRICT_CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, WITH_QUANTITY),),
        outcomes=(IngestOutcome.QUARANTINED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.STATE_CHANGES,
            PortCall.STATE_ADD_CHANGE,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="quarantine-missing-table",
        contract=CONTRACT,
        table=None,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.QUARANTINED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.CATALOG_GET_TABLE,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="reject-corrupt-object",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(),
        earlier=(),
        events=(FlowEvent(CREATED, CORRUPT),),
        outcomes=(IngestOutcome.REJECTED,),
        trace=(
            PortCall.RECEIPTS_CLAIM,
            PortCall.OBJECTS_OPEN,
            PortCall.RECEIPTS_STAGE,
            PortCall.SINK_PUBLISH,
            PortCall.RECEIPTS_COMPLETE,
        ),
    ),
    IngestFlow(
        name="remove-marks-partition-empty",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(INVENTORY_FIRST,),
        earlier=(),
        events=(FlowEvent(REMOVED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.MARKED_EMPTY,),
        trace=(
            PortCall.CATALOG_GET_TABLE,
            PortCall.OBJECTS_LIST_OBJECTS,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.SINK_PUBLISH,
        ),
    ),
    IngestFlow(
        name="expire-removes-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(INVENTORY_FIRST,),
        earlier=(),
        events=(FlowEvent(EXPIRED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.REMOVED,),
        trace=(
            PortCall.CATALOG_GET_TABLE,
            PortCall.OBJECTS_LIST_OBJECTS,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.CATALOG_DELETE_PARTITIONS,
            PortCall.SINK_PUBLISH,
            PortCall.STATE_SAVE_PARTITION,
        ),
    ),
    IngestFlow(
        name="expire-removes-empty-partition",
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=(INVENTORY_FIRST,),
        earlier=(FlowEvent(REMOVED, INVENTORY_FIRST),),
        events=(FlowEvent(EXPIRED, INVENTORY_FIRST),),
        outcomes=(IngestOutcome.REMOVED,),
        trace=(
            PortCall.CATALOG_GET_TABLE,
            PortCall.OBJECTS_LIST_OBJECTS,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_FIND_PARTITION,
            PortCall.CATALOG_GET_PARTITIONS,
            PortCall.STATE_SAVE_PARTITION,
            PortCall.CATALOG_DELETE_PARTITIONS,
            PortCall.SINK_PUBLISH,
            PortCall.STATE_SAVE_PARTITION,
        ),
    ),
)

BEFORE_TABLE_LOOKUP = CrashPoint(PortCall.CATALOG_GET_TABLE, CrashTiming.BEFORE)
AFTER_FIRST_PUBLISH = CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.AFTER)


@dataclass(frozen=True, slots=True)
class BrokenReplay:
    flow: str
    point: CrashPoint
    breaks: Callable[[pytest.MonkeyPatch], None]
    reported_as: str


def do_nothing(*_: object) -> None:
    return None


def drops_partition_creation(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(InMemoryCatalog, "create_partitions", do_nothing)


def drops_partition_states(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(InMemoryStateStore, "save_partition", do_nothing)


def drops_receipt_completion(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(InMemoryReceiptStore, "complete", do_nothing)


def completes_receipts_as_ignored(patch: pytest.MonkeyPatch) -> None:
    complete = InMemoryReceiptStore.complete

    def complete_as_ignored(
        store: InMemoryReceiptStore, claim: Claim, receipt: Receipt
    ) -> None:
        ignored = Receipt(receipt.version, ReceiptStatus.IGNORED, table=receipt.table)
        complete(store, claim, ignored)

    patch.setattr(InMemoryReceiptStore, "complete", complete_as_ignored)


def drops_published_events(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(RecordingSink, "publish", lambda *_: PublishResult())


def publishes_rewritten(
    patch: pytest.MonkeyPatch,
    rewrite: Callable[[Sequence[Envelope]], list[Envelope]],
) -> None:
    publish = RecordingSink.publish
    patch.setattr(
        RecordingSink,
        "publish",
        lambda sink, envelopes: publish(sink, rewrite(envelopes)),
    )


def publishes_a_stray_event(patch: pytest.MonkeyPatch) -> None:
    publishes_rewritten(
        patch, lambda envelopes: [*envelopes, replace(envelopes[0], id="stray-event")]
    )


def publishes_altered_details(patch: pytest.MonkeyPatch) -> None:
    publishes_rewritten(
        patch,
        lambda envelopes: [
            replace(envelope, detail={"altered": "yes"}) for envelope in envelopes
        ],
    )


def restamps_removals_on_replay(patch: pytest.MonkeyPatch) -> None:
    def delete_and_restamp(
        deletion: PartitionDeletion, table: CatalogTable, state: PartitionState
    ) -> PartitionState:
        marker = replace(state, updated_at=deletion._clock.now())
        deletion._state.save_partition(marker)
        deletion._catalog.delete_partitions(table, [state.partition.values])

        return marker

    patch.setattr(PartitionDeletion, "_delete_if_catalogued", delete_and_restamp)


def restamps_empty_candidates_on_replay(patch: pytest.MonkeyPatch) -> None:
    def mark_with_fresh_empty_since(
        state: PartitionState, at: datetime
    ) -> PartitionState:
        return replace(
            state, status=PartitionStatus.EMPTY_CANDIDATE, empty_since=at, updated_at=at
        )

    patch.setattr(PartitionState, "mark_empty_candidate", mark_with_fresh_empty_since)


def renames_changes_on_every_write(patch: pytest.MonkeyPatch) -> None:
    record = InMemoryStateStore.record_change
    add = InMemoryStateStore.add_change
    writes = itertools.count()

    def renamed(change: ChangeRecord) -> ChangeRecord:
        return replace(change, id=f"{change.id}-{next(writes)}")

    patch.setattr(
        InMemoryStateStore,
        "record_change",
        lambda store, change: record(store, renamed(change)),
    )
    patch.setattr(
        InMemoryStateStore,
        "add_change",
        lambda store, change: add(store, renamed(change)),
    )


def keeps_the_first_change_written(patch: pytest.MonkeyPatch) -> None:
    record = InMemoryStateStore.record_change

    def record_once(store: InMemoryStateStore, change: ChangeRecord) -> None:
        if store.find_change(change.table, change.id) is None:
            record(store, change)

    patch.setattr(InMemoryStateStore, "record_change", record_once)


def drops_remembered_schemas(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(InMemoryStateStore, "remember_schema", do_nothing)


BROKEN_REPLAYS = [
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        drops_partition_creation,
        r"catalog diverged for partitions of example_db\.inventory",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        drops_partition_states,
        r"catalog diverged for partition states of example_db\.inventory",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        drops_receipt_completion,
        "receipts diverged for s3://",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        completes_receipts_as_ignored,
        "receipts diverged for s3://",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        drops_published_events,
        "fault-free run published",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        publishes_a_stray_event,
        "crash run published",
    ),
    BrokenReplay(
        "register-new-partition",
        BEFORE_TABLE_LOOKUP,
        publishes_altered_details,
        "events diverged for envelope",
    ),
    BrokenReplay(
        "expire-removes-partition",
        AFTER_FIRST_PUBLISH,
        restamps_removals_on_replay,
        "PartitionRemoved for .* was published under 2 different ids",
    ),
    BrokenReplay(
        "remove-marks-partition-empty",
        AFTER_FIRST_PUBLISH,
        restamps_empty_candidates_on_replay,
        "PartitionEmptyCandidate for .* was published under 2 different ids",
    ),
    BrokenReplay(
        "propose-change",
        BEFORE_TABLE_LOOKUP,
        renames_changes_on_every_write,
        r"change records diverged for ids of example_db\.inventory",
    ),
    BrokenReplay(
        "evolve-adds-column",
        BEFORE_TABLE_LOOKUP,
        keeps_the_first_change_written,
        r"change records diverged for statuses of example_db\.inventory",
    ),
    BrokenReplay(
        "evolve-adds-column",
        BEFORE_TABLE_LOOKUP,
        drops_remembered_schemas,
        r"remembered schemas diverged for columns of example_db\.inventory",
    ),
]
