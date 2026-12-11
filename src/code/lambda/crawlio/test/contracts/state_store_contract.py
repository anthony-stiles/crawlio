import base64
import hashlib
import sys
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from threading import Barrier, Event
from zoneinfo import ZoneInfo

import pytest
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, Provenance
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    DecimalType,
    HiveType,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    TableRef,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ArchivedSnapshot,
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
    RunKind,
    RunRecord,
    RunSummary,
    StateError,
)
from crawlio.ports.state_store import StateStore

BUCKET = "example-lake"
DATABASE = "example_db"
INVENTORY = TableRef(DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
PARTITION_KEYS = ("year", "month")
MOMENT = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
NEW_YORK_WINTER = timezone(timedelta(hours=-5))
NEW_YORK = ZoneInfo("America/New_York")
SAMPLE_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=01/part-0.parquet")
VERSION_ID = "3sL4kqtJlcpXroDTDmJ.Ee6g8Zq"
OTHER_VERSION_ID = "9xT2mWqPzLrNvB8cYdFhJ.Ka7Ue"


def sha256_digest_of(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


SHA256_DIGEST = sha256_digest_of(b"inventory part-0")
FULL_OBJECT_CHECKSUM = ObjectChecksum(SHA256_DIGEST, ChecksumType.FULL_OBJECT)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{SHA256_DIGEST}-3", ChecksumType.COMPOSITE)
SAMPLE_OBJECT = ObjectVersion(SAMPLE_KEY, 2048, "etag-1")
SEQUENCED_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY, 2048, "etag-1", "0055AED6DCD90281E5"
)
VERSIONED_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY, 2048, "etag-1", version_id=VERSION_ID
)
OTHER_VERSIONED_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY, 2048, "etag-1", version_id=OTHER_VERSION_ID
)
FULL_OBJECT_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY, 2048, "etag-1", checksum=FULL_OBJECT_CHECKSUM
)
COMPOSITE_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY, 2048, "etag-1", checksum=COMPOSITE_CHECKSUM
)
VERSIONED_CHECKSUMMED_SAMPLE_OBJECT = ObjectVersion(
    SAMPLE_KEY,
    2048,
    "etag-1",
    "0055AED6DCD90281E5",
    version_id=VERSION_ID,
    checksum=FULL_OBJECT_CHECKSUM,
)
SEQUENCER_SWAPS = [
    pytest.param(
        SAMPLE_OBJECT, SEQUENCED_SAMPLE_OBJECT, id="from-without-to-with-a-sequencer"
    ),
    pytest.param(
        SEQUENCED_SAMPLE_OBJECT, SAMPLE_OBJECT, id="from-with-to-without-a-sequencer"
    ),
]
SAMPLE_OBJECTS = [
    pytest.param(SAMPLE_OBJECT, id="without-optional-details"),
    pytest.param(SEQUENCED_SAMPLE_OBJECT, id="sequencer"),
    pytest.param(VERSIONED_SAMPLE_OBJECT, id="version-id"),
    pytest.param(FULL_OBJECT_SAMPLE_OBJECT, id="full-object-checksum"),
    pytest.param(COMPOSITE_SAMPLE_OBJECT, id="composite-checksum"),
    pytest.param(
        VERSIONED_CHECKSUMMED_SAMPLE_OBJECT, id="sequencer-version-id-and-checksum"
    ),
]
OBJECT_DETAIL_SWAPS = [
    pytest.param(
        SAMPLE_OBJECT, VERSIONED_SAMPLE_OBJECT, id="from-without-to-with-a-version-id"
    ),
    pytest.param(
        VERSIONED_SAMPLE_OBJECT, SAMPLE_OBJECT, id="from-with-to-without-a-version-id"
    ),
    pytest.param(
        VERSIONED_SAMPLE_OBJECT,
        OTHER_VERSIONED_SAMPLE_OBJECT,
        id="from-one-version-id-to-another",
    ),
    pytest.param(
        SAMPLE_OBJECT,
        FULL_OBJECT_SAMPLE_OBJECT,
        id="from-without-to-with-a-checksum",
    ),
    pytest.param(
        COMPOSITE_SAMPLE_OBJECT,
        SAMPLE_OBJECT,
        id="from-with-to-without-a-checksum",
    ),
    pytest.param(
        FULL_OBJECT_SAMPLE_OBJECT,
        COMPOSITE_SAMPLE_OBJECT,
        id="from-full-object-to-composite-checksum",
    ),
]
LISTING_STATUSES = [
    pytest.param(None, id="of-any-status"),
    pytest.param(ChangeStatus.PROPOSED, id="of-one-status"),
]
TRACKED_CHANGE_FIELDS = [
    pytest.param("7", "target-fingerprint-1", id="base-version-and-target-fingerprint"),
    pytest.param("7", None, id="base-version-only"),
    pytest.param(None, "target-fingerprint-1", id="target-fingerprint-only"),
    pytest.param(None, None, id="neither"),
]
LATER_OBJECT = ObjectVersion(
    ObjectKey(BUCKET, "lake/inventory/year=2026/month=01/part-1.parquet"),
    4096,
    "etag-2",
)
SCHEMA = Schema(
    (
        Column.of("id", "string"),
        Column.of("price", "decimal(10,2)"),
        Column.of("tags", "array<string>"),
        Column.of("dimensions", "struct<width:int,height:int>"),
    )
)
SCHEMA_WITH_QUANTITY = SCHEMA.with_columns((Column.of("quantity", "bigint"),))
COLUMN_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "discount", None, PrimitiveType("double")
)
TYPE_WIDENED = SchemaChange(
    ChangeKind.TYPE_WIDENED, "quantity", PrimitiveType("int"), PrimitiveType("bigint")
)
COLUMN_MISSING = SchemaChange(
    ChangeKind.COLUMN_MISSING, "legacy_code", PrimitiveType("string"), None
)
UNTYPED_CHANGE = SchemaChange(ChangeKind.FIELD_CASE_MISMATCH, "dimensions.Width")
READER_UNSAFE_REASON = "readerUnsafe:parquet:int->bigint"
UNUSUAL_REASON = 'readerUnsafe:"parquet" über int->bigint, naïve ✓ {x=1} [y]'
APPLIED_COLUMN_ADDED = ResolvedChange(
    COLUMN_ADDED, EvolutionAction.APPLY, EvolutionAction.APPLY
)
DOWNGRADED_TYPE_WIDENED = ResolvedChange(
    TYPE_WIDENED,
    EvolutionAction.APPLY,
    EvolutionAction.PROPOSE,
    READER_UNSAFE_REASON,
)
IGNORED_COLUMN_MISSING = ResolvedChange(
    COLUMN_MISSING, EvolutionAction.IGNORE, EvolutionAction.IGNORE
)
PROPOSED_UNTYPED_CHANGE = ResolvedChange(
    UNTYPED_CHANGE, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
)
QUARANTINED_UNTYPED_CHANGE = ResolvedChange(
    UNTYPED_CHANGE, EvolutionAction.APPLY, EvolutionAction.QUARANTINE, UNUSUAL_REASON
)
BOTTOM_OBSERVED_TYPES = {
    "void": NULL_TYPE,
    "array-of-void": ArrayType(NULL_TYPE),
    "map-to-void": MapType(PrimitiveType("string"), NULL_TYPE),
    "struct-with-void-field": StructType((StructField("notes", NULL_TYPE),)),
}
BOTTOM_CHANGE_ACTIONS = {
    ChangeStatus.QUARANTINED: EvolutionAction.QUARANTINE,
    ChangeStatus.PROPOSED: EvolutionAction.PROPOSE,
}
BOTTOM_OBSERVATIONS = [
    pytest.param(status, observed, id=f"{status.value}-{name}")
    for status in BOTTOM_CHANGE_ACTIONS
    for name, observed in BOTTOM_OBSERVED_TYPES.items()
]
ACTION_PAIRS = [
    pytest.param(requested, effective, id=f"{requested.value}-became-{effective.value}")
    for requested in EvolutionAction
    for effective in EvolutionAction
]
RESOLUTION_SWAPS = [
    pytest.param(
        APPLIED_COLUMN_ADDED,
        DOWNGRADED_TYPE_WIDENED,
        id="from-without-to-with-a-reason",
    ),
    pytest.param(
        DOWNGRADED_TYPE_WIDENED,
        APPLIED_COLUMN_ADDED,
        id="from-with-to-without-a-reason",
    ),
    pytest.param(
        QUARANTINED_UNTYPED_CHANGE,
        replace(
            QUARANTINED_UNTYPED_CHANGE,
            effective=EvolutionAction.PROPOSE,
            reason="readerUnsafe:parquet:replaced",
        ),
        id="from-one-reason-to-another",
    ),
]
INLINE_SNAPSHOT = InlineSnapshot.of('{"Name": "inventory", "Columns": []}')
ARCHIVED_SNAPSHOT = ArchivedSnapshot(
    "s3://example-lake/crawlio/archive/snapshots/example_db/inventory/change-1.json.gz"
)
OCTOBER: PartitionValues = ("2026", "10")
NOVEMBER: PartitionValues = ("2026", "11")
DECEMBER: PartitionValues = ("2026", "12")
UNKNOWN_PARTITION: PartitionValues = ("1999", "01")
EXECUTION_ARN_PREFIX = (
    "arn:aws:states:us-east-1:123456789012:execution:example-reconcile:"
)
RUN_ID = f"{EXECUTION_ARN_PREFIX}run-1"
OTHER_RUN_ID = f"{EXECUTION_ARN_PREFIX}run-2"
UNKNOWN_RUN_ID = f"{EXECUTION_ARN_PREFIX}run-unknown"
SHARED_CHANGE_ID = "change-1"
SHARED_PARTITION_ID = "/".join(OCTOBER)
RUN_OUTCOMES = {"registered": 3, "marked_empty": 1, "removed": 2}
RUN_ERROR = "States.TaskFailed"
RUN_CAUSE = "Lambda function timed out after 300 seconds"
RUN_SUMMARY = RunSummary(
    scope="recent", applied=True, status="succeeded", succeeded=6, failed=0
)
PROVENANCE = Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, "message-1")
OTHER_PROVENANCE = Provenance(TableMode.SHADOW, EventOrigin.RECONCILE, RUN_ID)
STAMPED_CHANGE_FIELDS = [
    pytest.param(PROVENANCE, "change-0", "base-fingerprint-1", id="all-present"),
    pytest.param(None, None, None, id="all-absent"),
    pytest.param(PROVENANCE, None, None, id="provenance-only"),
    pytest.param(None, "change-0", None, id="base-change-id-only"),
    pytest.param(None, None, "base-fingerprint-1", id="base-fingerprint-only"),
    pytest.param(PROVENANCE, "change-0", None, id="provenance-and-base-change-id"),
    pytest.param(
        PROVENANCE, None, "base-fingerprint-1", id="provenance-and-base-fingerprint"
    ),
    pytest.param(
        None, "change-0", "base-fingerprint-1", id="base-change-id-and-base-fingerprint"
    ),
]
PROVENANCE_VARIANTS = [
    *[
        pytest.param(
            Provenance(mode, origin, "message-1"), id=f"{mode.value}-{origin.value}"
        )
        for mode in TableMode
        for origin in EventOrigin
    ],
    pytest.param(
        Provenance(TableMode.ACTIVE, EventOrigin.OPERATOR, RUN_ID),
        id="execution-arn-correlation-id",
    ),
    pytest.param(
        Provenance(
            TableMode.ACTIVE, EventOrigin.NOTIFICATION, 'run-1 über "naïve" ✓ {x=1} [y]'
        ),
        id="correlation-id-with-quotes-and-non-ascii-text",
    ),
]
CONTENDING_STATUSES = (ChangeStatus.PROPOSED, ChangeStatus.APPLYING)
CONTENDED_CHANGE_IDS = [f"contended-change-{number}" for number in range(20)]
CONTENDED_ADD_OUTCOMES = [False, True]
PARALLEL_CHANGE_IDS = [f"parallel-change-{number}" for number in range(8)]
PARALLEL_RUN_IDS = [f"{EXECUTION_ARN_PREFIX}parallel-{number}" for number in range(8)]
CONTENDED_RUN_IDS = [
    f"{EXECUTION_ARN_PREFIX}contended-{number}" for number in range(20)
]
SEEDED_CHANGE_IDS = [f"seeded-change-{number}" for number in range(20)]
ADDED_CHANGE_IDS = [f"added-change-{number}" for number in range(100)]
BARRIER_TIMEOUT_SECONDS = 5
SWITCH_INTERVAL = 1e-6


@dataclass(frozen=True, slots=True)
class RememberedSchema:
    schema: Schema
    first_seen: ObjectVersion
    at: datetime


@dataclass(frozen=True, slots=True)
class ContendedAdd:
    change: ChangeRecord
    was_added: bool


def minutes_after(minutes: int) -> datetime:
    return MOMENT + timedelta(minutes=minutes)


def in_new_york(moment: datetime) -> datetime:
    return moment.astimezone(NEW_YORK_WINTER)


def in_utc(change: ChangeRecord) -> ChangeRecord:
    return replace(change, created_at=change.created_at.astimezone(UTC))


def fall_back_local_time(minute: int, repeat: bool) -> datetime:
    return datetime(2026, 11, 1, 1, minute, tzinfo=NEW_YORK, fold=int(repeat))


def exact_fields(version: ObjectVersion) -> dict[str, object]:
    return {
        "key": version.key,
        "size": version.size,
        "etag": version.etag,
        "sequencer": version.sequencer,
        "version_id": version.version_id,
        "checksum": version.checksum,
        "generation": version.generation,
    }


def change_record(
    change_id: str = "change-1",
    ref: TableRef = INVENTORY,
    status: ChangeStatus = ChangeStatus.PROPOSED,
    created_at: datetime = MOMENT,
) -> ChangeRecord:
    return ChangeRecord(
        change_id,
        ref,
        status,
        (APPLIED_COLUMN_ADDED,),
        SCHEMA_WITH_QUANTITY.fingerprint(),
        SAMPLE_OBJECT,
        None,
        created_at,
    )


def change_observing(observed: HiveType, status: ChangeStatus) -> ChangeRecord:
    action = BOTTOM_CHANGE_ACTIONS[status]
    schema_change = SchemaChange(
        ChangeKind.TYPE_NARROWER_IN_FILE, "notes", PrimitiveType("string"), observed
    )

    return replace(
        change_record(status=status),
        changes=(ResolvedChange(schema_change, action, action),),
    )


def change_ids(changes: Iterable[ChangeRecord]) -> list[str]:
    return [change.id for change in changes]


def change_tracked_against(
    base_version_id: str | None,
    target_fingerprint: str | None,
    status: ChangeStatus = ChangeStatus.APPLYING,
) -> ChangeRecord:
    return replace(
        change_record(status=status),
        base_version_id=base_version_id,
        target_fingerprint=target_fingerprint,
    )


def change_stamped(
    provenance: Provenance | None,
    base_change_id: str | None,
    base_fingerprint: str | None,
    status: ChangeStatus = ChangeStatus.APPLYING,
    created_at: datetime = MOMENT,
    change_id: str = "change-1",
) -> ChangeRecord:
    return replace(
        change_record(change_id, status=status, created_at=created_at),
        provenance=provenance,
        base_change_id=base_change_id,
        base_fingerprint=base_fingerprint,
    )


def partition_ref(
    values: PartitionValues = OCTOBER, ref: TableRef = INVENTORY
) -> PartitionRef:
    return PartitionRef(ref, PARTITION_KEYS, values)


def partition_location(
    values: PartitionValues = OCTOBER, ref: TableRef = INVENTORY
) -> S3Location:
    year, month = values

    return S3Location(BUCKET, f"lake/{ref.name}/year={year}/month={month}/")


def registered_partition(
    values: PartitionValues = OCTOBER, ref: TableRef = INVENTORY
) -> PartitionState:
    return PartitionState.registered(
        partition_ref(values, ref), partition_location(values, ref), MOMENT
    )


def partition_in(
    status: PartitionStatus,
    values: PartitionValues = OCTOBER,
    ref: TableRef = INVENTORY,
) -> PartitionState:
    registered = registered_partition(values, ref)
    if status is PartitionStatus.EMPTY_CANDIDATE:
        return registered.mark_empty_candidate(minutes_after(5))
    if status is PartitionStatus.REMOVED:
        return registered.mark_removed(minutes_after(5))

    return replace(registered, status=status)


def one_partition_per_status() -> list[PartitionState]:
    return [
        partition_in(status, ("2026", f"{number:02d}"))
        for number, status in enumerate(PartitionStatus, start=1)
    ]


def saved_partitions(
    state_store: StateStore, status: PartitionStatus, ref: TableRef = INVENTORY
) -> set[PartitionState]:
    return set(state_store.partitions_with_status(ref, status))


def partition_of(
    state_store: StateStore, state: PartitionState
) -> PartitionState | None:
    return state_store.find_partition(state.partition.table, state.partition.values)


def run_record(
    run_id: str = RUN_ID,
    ref: TableRef = INVENTORY,
    summary: RunSummary = RUN_SUMMARY,
    started_at: datetime = MOMENT,
    finished_at: datetime | None = None,
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        kind=RunKind.RECONCILE,
        table=ref,
        started_at=started_at,
        finished_at=minutes_after(7) if finished_at is None else finished_at,
        summary=summary,
    )


def resolved_change(
    requested: EvolutionAction, effective: EvolutionAction
) -> ResolvedChange:
    reason = None if requested is effective else f"{requested} became {effective}"

    return ResolvedChange(COLUMN_ADDED, requested, effective, reason)


def run_together[Result](
    executor: Executor, operations: list[Callable[[], Result]]
) -> list[Result]:
    start = Barrier(len(operations), timeout=BARRIER_TIMEOUT_SECONDS)

    def run_once_every_operation_is_ready(operation: Callable[[], Result]) -> Result:
        start.wait()

        return operation()

    futures = [
        executor.submit(run_once_every_operation_is_ready, operation)
        for operation in operations
    ]

    return [future.result() for future in futures]


def add_together(
    state_store: StateStore, executor: Executor, contenders: list[ChangeRecord]
) -> list[ContendedAdd]:
    outcomes = run_together(
        executor, [partial(state_store.add_change, change) for change in contenders]
    )

    return [
        ContendedAdd(change, was_added)
        for change, was_added in zip(contenders, outcomes, strict=True)
    ]


def race_to_add(
    state_store: StateStore, executor: Executor, change_id: str
) -> list[ContendedAdd]:
    return add_together(
        state_store,
        executor,
        [change_record(change_id, status=status) for status in CONTENDING_STATUSES],
    )


def race_to_add_stamped(
    state_store: StateStore, executor: Executor, change_id: str
) -> list[ContendedAdd]:
    return add_together(
        state_store,
        executor,
        [
            change_stamped(
                PROVENANCE,
                "change-0",
                "base-fingerprint-1",
                ChangeStatus.PROPOSED,
                change_id=change_id,
            ),
            change_stamped(
                OTHER_PROVENANCE,
                "change-1",
                "base-fingerprint-2",
                ChangeStatus.APPLYING,
                change_id=change_id,
            ),
        ],
    )


def race_add_against_record(
    state_store: StateStore, executor: Executor, recorded: ChangeRecord
) -> None:
    operations: list[Callable[[], object]] = [
        partial(state_store.record_change, recorded),
        partial(state_store.add_change, recorded.with_status(ChangeStatus.PROPOSED)),
    ]

    run_together(executor, operations)


def race_to_record(
    state_store: StateStore, executor: Executor, run_id: str
) -> list[RunRecord]:
    contenders = [
        run_record(run_id, summary=replace(RUN_SUMMARY, succeeded=succeeded))
        for succeeded in (1, 2)
    ]

    run_together(executor, [partial(state_store.record_run, run) for run in contenders])

    return contenders


def add_all(
    state_store: StateStore,
    change_ids_to_add: list[str],
    listed_once: Event,
    all_added: Event,
) -> None:
    listed_once.wait(BARRIER_TIMEOUT_SECONDS)
    try:
        for change_id in change_ids_to_add:
            state_store.add_change(change_record(change_id))
    finally:
        all_added.set()


def list_until_all_added(
    state_store: StateStore, listed_once: Event, all_added: Event
) -> None:
    while not all_added.is_set():
        list(state_store.changes(INVENTORY))
        listed_once.set()


def outcomes_of(race: list[ContendedAdd]) -> list[bool]:
    return sorted(contender.was_added for contender in race)


def winning_change_of(race: list[ContendedAdd]) -> ChangeRecord:
    return next(contender.change for contender in race if contender.was_added)


ANOTHER_CREATION_TIMES = [
    pytest.param(minutes_after(-5), id="earlier"),
    pytest.param(minutes_after(5), id="later"),
]
CHANGE_VARIANTS = [
    pytest.param(change_record(), id="plain"),
    pytest.param(
        replace(
            change_record(),
            changes=(
                APPLIED_COLUMN_ADDED,
                DOWNGRADED_TYPE_WIDENED,
                IGNORED_COLUMN_MISSING,
            ),
        ),
        id="several-schema-changes",
    ),
    pytest.param(replace(change_record(), changes=()), id="no-schema-changes"),
    pytest.param(
        replace(change_record(), changes=(PROPOSED_UNTYPED_CHANGE,)),
        id="change-without-types",
    ),
    pytest.param(
        replace(change_record(), changes=(DOWNGRADED_TYPE_WIDENED,)),
        id="downgraded-change-with-a-reason",
    ),
    pytest.param(
        replace(change_record(), changes=(QUARANTINED_UNTYPED_CHANGE,)),
        id="reason-with-quotes-and-non-ascii-text",
    ),
    pytest.param(
        replace(
            change_record(),
            changes=(DOWNGRADED_TYPE_WIDENED, APPLIED_COLUMN_ADDED),
        ),
        id="order-of-resolved-changes",
    ),
    pytest.param(
        replace(change_record(), sample_object=SEQUENCED_SAMPLE_OBJECT),
        id="sample-object-with-sequencer",
    ),
    pytest.param(
        replace(change_record(), previous_snapshot=INLINE_SNAPSHOT),
        id="inline-previous-snapshot",
    ),
    pytest.param(
        replace(change_record(), previous_snapshot=ARCHIVED_SNAPSHOT),
        id="archived-previous-snapshot",
    ),
    pytest.param(
        replace(change_record(), created_at=in_new_york(MOMENT)),
        id="created-in-another-offset",
    ),
    pytest.param(
        replace(change_record(), created_at=MOMENT.replace(microsecond=123456)),
        id="created-with-microseconds",
    ),
]
PARTITION_VARIANTS = [
    pytest.param(partition_in(status), id=status.value) for status in PartitionStatus
] + [
    pytest.param(
        replace(
            partition_in(PartitionStatus.EMPTY_CANDIDATE),
            empty_since=in_new_york(minutes_after(5)),
            updated_at=in_new_york(minutes_after(6)),
        ),
        id="timestamps-in-another-offset",
    ),
    pytest.param(
        replace(
            registered_partition(),
            partition=PartitionRef(INVENTORY, ("city",), ("Zürich Nord",)),
        ),
        id="single-unusual-value",
    ),
    pytest.param(
        replace(
            registered_partition(),
            partition=PartitionRef(
                INVENTORY, ("year", "month", "day"), ("2026", "10", "01")
            ),
        ),
        id="three-values",
    ),
]
RUN_VARIANTS = [
    pytest.param(run_record(), id="no-outcomes"),
    pytest.param(
        run_record(summary=replace(RUN_SUMMARY, outcomes=RUN_OUTCOMES)), id="outcomes"
    ),
    pytest.param(
        run_record(
            summary=replace(
                RUN_SUMMARY,
                scope="all",
                status="failed",
                succeeded=0,
                failed=2,
                error=RUN_ERROR,
                cause=RUN_CAUSE,
            )
        ),
        id="failed-with-error",
    ),
    pytest.param(
        run_record(summary=replace(RUN_SUMMARY, applied=False)), id="not-applied"
    ),
    pytest.param(
        run_record(
            started_at=in_new_york(MOMENT), finished_at=in_new_york(minutes_after(7))
        ),
        id="non-utc-timestamps",
    ),
    pytest.param(
        run_record(summary=replace(RUN_SUMMARY, error=RUN_ERROR)),
        id="error-without-cause",
    ),
    pytest.param(
        run_record(summary=replace(RUN_SUMMARY, cause=RUN_CAUSE)),
        id="cause-without-error",
    ),
    pytest.param(
        run_record(
            started_at=MOMENT.replace(microsecond=123456),
            finished_at=minutes_after(7).replace(microsecond=654321),
        ),
        id="timestamps-with-microseconds",
    ),
]


class StateStoreContract:
    @pytest.fixture
    def state_store(self) -> StateStore:
        raise NotImplementedError

    @pytest.fixture
    def frequent_thread_switches(self) -> Iterator[None]:
        original_interval = sys.getswitchinterval()
        sys.setswitchinterval(SWITCH_INTERVAL)
        yield
        sys.setswitchinterval(original_interval)

    def remembered_schema_record(
        self, state_store: StateStore, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        raise NotImplementedError

    def test_a_schema_that_was_never_remembered_is_not_found(
        self, state_store: StateStore
    ) -> None:
        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )

        assert remembered is None

    def test_the_port_finds_no_schema_that_was_never_remembered(
        self, state_store: StateStore
    ) -> None:
        remembered = state_store.remembered_schema(INVENTORY, SCHEMA.fingerprint())

        assert remembered is None

    def test_the_port_finds_a_remembered_schema_by_its_fingerprint(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = state_store.remembered_schema(INVENTORY, SCHEMA.fingerprint())

        assert remembered == SCHEMA

    def test_the_port_finds_each_remembered_schema_by_its_own_fingerprint(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        state_store.remember_schema(
            INVENTORY, SCHEMA_WITH_QUANTITY, LATER_OBJECT, minutes_after(30)
        )

        original = state_store.remembered_schema(INVENTORY, SCHEMA.fingerprint())
        extended = state_store.remembered_schema(
            INVENTORY, SCHEMA_WITH_QUANTITY.fingerprint()
        )

        assert original == SCHEMA
        assert extended == SCHEMA_WITH_QUANTITY

    def test_the_port_keeps_finding_a_schema_that_was_remembered_again(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        state_store.remember_schema(INVENTORY, SCHEMA, LATER_OBJECT, minutes_after(30))

        remembered = state_store.remembered_schema(INVENTORY, SCHEMA.fingerprint())

        assert remembered == SCHEMA

    def test_the_port_finds_no_schema_under_another_fingerprint(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = state_store.remembered_schema(
            INVENTORY, SCHEMA_WITH_QUANTITY.fingerprint()
        )

        assert remembered is None

    def test_the_port_finds_no_schema_under_another_table(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = state_store.remembered_schema(RATES, SCHEMA.fingerprint())

        assert remembered is None

    def test_the_port_finds_the_same_schema_under_each_table_it_was_remembered_for(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)
        state_store.remember_schema(RATES, SCHEMA, LATER_OBJECT, minutes_after(30))

        inventory = state_store.remembered_schema(INVENTORY, SCHEMA.fingerprint())
        rates = state_store.remembered_schema(RATES, SCHEMA.fingerprint())

        assert inventory == SCHEMA
        assert rates == SCHEMA

    @pytest.mark.parametrize(
        "first_seen",
        [
            pytest.param(SAMPLE_OBJECT, id="without-sequencer"),
            pytest.param(SEQUENCED_SAMPLE_OBJECT, id="with-sequencer"),
        ],
    )
    def test_remembered_schema_is_stored_with_its_first_observation(
        self, state_store: StateStore, first_seen: ObjectVersion
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, first_seen, MOMENT)

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )

        assert remembered == RememberedSchema(SCHEMA, first_seen, MOMENT)
        assert remembered is not None
        assert remembered.first_seen.sequencer == first_seen.sequencer

    def test_remembered_schema_keeps_the_instant_of_a_non_utc_observation(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(
            INVENTORY, SCHEMA, SAMPLE_OBJECT, in_new_york(MOMENT)
        )

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )

        assert remembered == RememberedSchema(SCHEMA, SAMPLE_OBJECT, MOMENT)

    def test_remembering_a_schema_again_keeps_the_first_observation(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        state_store.remember_schema(INVENTORY, SCHEMA, LATER_OBJECT, minutes_after(30))

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )
        assert remembered == RememberedSchema(SCHEMA, SAMPLE_OBJECT, MOMENT)

    @pytest.mark.parametrize(("first", "again"), SEQUENCER_SWAPS)
    def test_remembering_a_schema_again_keeps_the_sequencer_of_the_first_observation(
        self, state_store: StateStore, first: ObjectVersion, again: ObjectVersion
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, first, MOMENT)

        state_store.remember_schema(INVENTORY, SCHEMA, again, minutes_after(30))

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )
        assert remembered is not None
        assert remembered.first_seen.sequencer == first.sequencer

    @pytest.mark.parametrize("first_seen", SAMPLE_OBJECTS)
    def test_remembered_schema_keeps_every_detail_of_its_first_observation(
        self, state_store: StateStore, first_seen: ObjectVersion
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, first_seen, MOMENT)

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )

        assert remembered is not None
        assert exact_fields(remembered.first_seen) == exact_fields(first_seen)

    @pytest.mark.parametrize(("first", "again"), OBJECT_DETAIL_SWAPS)
    def test_remembering_a_schema_again_keeps_every_detail_of_the_first_observation(
        self, state_store: StateStore, first: ObjectVersion, again: ObjectVersion
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, first, MOMENT)

        state_store.remember_schema(INVENTORY, SCHEMA, again, minutes_after(30))

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )
        assert remembered is not None
        assert exact_fields(remembered.first_seen) == exact_fields(first)

    def test_a_different_schema_is_remembered_separately(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        state_store.remember_schema(
            INVENTORY, SCHEMA_WITH_QUANTITY, LATER_OBJECT, minutes_after(30)
        )

        original = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )
        extended = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA_WITH_QUANTITY.fingerprint()
        )
        assert original == RememberedSchema(SCHEMA, SAMPLE_OBJECT, MOMENT)
        assert extended == RememberedSchema(
            SCHEMA_WITH_QUANTITY, LATER_OBJECT, minutes_after(30)
        )

    def test_a_remembered_schema_is_not_found_by_another_fingerprint(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA_WITH_QUANTITY.fingerprint()
        )

        assert remembered is None

    def test_a_remembered_schema_is_not_visible_to_another_table(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        remembered = self.remembered_schema_record(
            state_store, RATES, SCHEMA.fingerprint()
        )

        assert remembered is None

    def test_the_same_schema_is_remembered_independently_per_table(
        self, state_store: StateStore
    ) -> None:
        state_store.remember_schema(INVENTORY, SCHEMA, SAMPLE_OBJECT, MOMENT)

        state_store.remember_schema(RATES, SCHEMA, LATER_OBJECT, minutes_after(30))

        inventory = self.remembered_schema_record(
            state_store, INVENTORY, SCHEMA.fingerprint()
        )
        rates = self.remembered_schema_record(state_store, RATES, SCHEMA.fingerprint())
        assert inventory == RememberedSchema(SCHEMA, SAMPLE_OBJECT, MOMENT)
        assert rates == RememberedSchema(SCHEMA, LATER_OBJECT, minutes_after(30))

    def test_an_unknown_change_is_not_found(self, state_store: StateStore) -> None:
        assert state_store.find_change(INVENTORY, "change-1") is None

    @pytest.mark.parametrize("change", CHANGE_VARIANTS)
    def test_a_recorded_change_is_found_unchanged(
        self, state_store: StateStore, change: ChangeRecord
    ) -> None:
        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.sample_object.sequencer == change.sample_object.sequencer

    @pytest.mark.parametrize("sample", SAMPLE_OBJECTS)
    def test_a_recorded_change_keeps_every_detail_of_its_sample_object(
        self, state_store: StateStore, sample: ObjectVersion
    ) -> None:
        change = replace(change_record(), sample_object=sample)

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found is not None
        assert exact_fields(found.sample_object) == exact_fields(sample)

    @pytest.mark.parametrize("status", LISTING_STATUSES)
    @pytest.mark.parametrize("sample", SAMPLE_OBJECTS)
    def test_listed_changes_keep_every_detail_of_their_sample_object(
        self,
        state_store: StateStore,
        sample: ObjectVersion,
        status: ChangeStatus | None,
    ) -> None:
        change = replace(change_record(), sample_object=sample)
        state_store.record_change(change)

        listed = list(state_store.changes(INVENTORY, status))

        assert [exact_fields(found.sample_object) for found in listed] == [
            exact_fields(sample)
        ]

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_a_recorded_change_keeps_its_status(
        self, state_store: StateStore, status: ChangeStatus
    ) -> None:
        change = change_record(status=status)

        state_store.record_change(change)

        assert state_store.find_change(INVENTORY, change.id) == change

    @pytest.mark.parametrize(
        ("base_version_id", "target_fingerprint"), TRACKED_CHANGE_FIELDS
    )
    def test_a_recorded_change_keeps_its_base_version_and_target_fingerprint(
        self,
        state_store: StateStore,
        base_version_id: str | None,
        target_fingerprint: str | None,
    ) -> None:
        change = change_tracked_against(base_version_id, target_fingerprint)

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.base_version_id == base_version_id
        assert found.target_fingerprint == target_fingerprint

    @pytest.mark.parametrize("status", LISTING_STATUSES)
    @pytest.mark.parametrize(
        ("base_version_id", "target_fingerprint"), TRACKED_CHANGE_FIELDS
    )
    def test_listed_changes_keep_their_base_version_and_target_fingerprint(
        self,
        state_store: StateStore,
        base_version_id: str | None,
        target_fingerprint: str | None,
        status: ChangeStatus | None,
    ) -> None:
        change = change_tracked_against(
            base_version_id, target_fingerprint, ChangeStatus.PROPOSED
        )
        state_store.record_change(change)

        listed = list(state_store.changes(INVENTORY, status))

        assert listed == [change]
        assert listed[0].base_version_id == base_version_id
        assert listed[0].target_fingerprint == target_fingerprint

    def test_recording_a_change_again_keeps_its_base_version_and_target_fingerprint(
        self, state_store: StateStore
    ) -> None:
        applying = change_tracked_against("7", "target-fingerprint-1")
        applied = applying.with_status(ChangeStatus.APPLIED)
        state_store.record_change(applying)

        state_store.record_change(applied)

        found = state_store.find_change(INVENTORY, applying.id)
        assert found == applied
        assert found is not None
        assert found.base_version_id == "7"
        assert found.target_fingerprint == "target-fingerprint-1"

    def test_recording_a_change_again_replaces_its_base_version_and_target_fingerprint(
        self, state_store: StateStore
    ) -> None:
        tracked = change_tracked_against("7", "target-fingerprint-1")
        state_store.record_change(tracked)
        untracked = change_tracked_against(None, None)

        state_store.record_change(untracked)

        found = state_store.find_change(INVENTORY, tracked.id)
        assert found == untracked
        assert found is not None
        assert found.base_version_id is None
        assert found.target_fingerprint is None

    def test_a_superseded_change_is_found_and_listed_with_its_tracked_fields(
        self, state_store: StateStore
    ) -> None:
        applying = change_tracked_against("7", "target-fingerprint-1")
        superseded = applying.with_status(ChangeStatus.SUPERSEDED)
        state_store.record_change(applying)

        state_store.record_change(superseded)

        assert state_store.find_change(INVENTORY, applying.id) == superseded
        assert list(state_store.changes(INVENTORY, ChangeStatus.SUPERSEDED)) == [
            superseded
        ]
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLYING)) == []
        assert list(state_store.changes(INVENTORY)) == [superseded]

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), STAMPED_CHANGE_FIELDS
    )
    def test_a_recorded_change_keeps_its_provenance_and_base_stamp(
        self,
        state_store: StateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        change = change_stamped(provenance, base_change_id, base_fingerprint)

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.provenance == provenance
        assert found.base_change_id == base_change_id
        assert found.base_fingerprint == base_fingerprint

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), STAMPED_CHANGE_FIELDS
    )
    def test_an_added_change_keeps_its_provenance_and_base_stamp(
        self,
        state_store: StateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        change = change_stamped(provenance, base_change_id, base_fingerprint)

        state_store.add_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.provenance == provenance
        assert found.base_change_id == base_change_id
        assert found.base_fingerprint == base_fingerprint

    @pytest.mark.parametrize("status", LISTING_STATUSES)
    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), STAMPED_CHANGE_FIELDS
    )
    def test_listed_changes_keep_their_provenance_and_base_stamp(
        self,
        state_store: StateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
        status: ChangeStatus | None,
    ) -> None:
        change = change_stamped(
            provenance, base_change_id, base_fingerprint, ChangeStatus.PROPOSED
        )
        state_store.record_change(change)

        listed = list(state_store.changes(INVENTORY, status))

        assert listed == [change]
        assert listed[0].provenance == provenance
        assert listed[0].base_change_id == base_change_id
        assert listed[0].base_fingerprint == base_fingerprint

    @pytest.mark.parametrize("provenance", PROVENANCE_VARIANTS)
    def test_a_recorded_change_keeps_every_kind_of_provenance(
        self, state_store: StateStore, provenance: Provenance
    ) -> None:
        change = change_stamped(provenance, None, None)

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.provenance == provenance
        assert list(state_store.changes(INVENTORY)) == [change]

    @pytest.mark.parametrize("provenance", PROVENANCE_VARIANTS)
    def test_an_added_change_keeps_every_kind_of_provenance(
        self, state_store: StateStore, provenance: Provenance
    ) -> None:
        change = change_stamped(provenance, None, None)

        was_added = state_store.add_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert was_added is True
        assert found == change
        assert found is not None
        assert found.provenance == provenance
        assert list(state_store.changes(INVENTORY)) == [change]

    def test_a_change_added_then_moved_to_another_status_keeps_its_provenance_and_base_stamp(
        self, state_store: StateStore
    ) -> None:
        added = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", ChangeStatus.PROPOSED
        )
        moved = added.with_status(ChangeStatus.APPLIED)
        state_store.add_change(added)

        state_store.record_change(moved)

        found = state_store.find_change(INVENTORY, added.id)
        assert found == moved
        assert found is not None
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == [moved]
        assert list(state_store.changes(INVENTORY, ChangeStatus.PROPOSED)) == []

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_a_change_moved_to_another_status_keeps_its_provenance_and_base_stamp(
        self, state_store: StateStore, status: ChangeStatus
    ) -> None:
        applying = change_stamped(PROVENANCE, "change-0", "base-fingerprint-1")
        moved = applying.with_status(status)
        state_store.record_change(applying)

        state_store.record_change(moved)

        found = state_store.find_change(INVENTORY, applying.id)
        assert found == moved
        assert found is not None
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"
        assert list(state_store.changes(INVENTORY, status)) == [moved]

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"),
        [
            *STAMPED_CHANGE_FIELDS,
            pytest.param(
                OTHER_PROVENANCE, "change-1", "base-fingerprint-2", id="other-values"
            ),
        ],
    )
    def test_recording_a_change_again_replaces_its_provenance_and_base_stamp(
        self,
        state_store: StateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        stored = change_stamped(PROVENANCE, "change-0", "base-fingerprint-1")
        replacement = change_stamped(
            provenance, base_change_id, base_fingerprint, ChangeStatus.APPLIED
        )
        state_store.record_change(stored)

        state_store.record_change(replacement)

        found = state_store.find_change(INVENTORY, stored.id)
        assert found == replacement
        assert found is not None
        assert found.provenance == provenance
        assert found.base_change_id == base_change_id
        assert found.base_fingerprint == base_fingerprint

    def test_recording_a_change_again_adds_a_provenance_and_base_stamp_it_lacked(
        self, state_store: StateStore
    ) -> None:
        stored = change_stamped(None, None, None)
        replacement = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", ChangeStatus.APPLIED
        )
        state_store.record_change(stored)

        state_store.record_change(replacement)

        found = state_store.find_change(INVENTORY, stored.id)
        assert found == replacement
        assert found is not None
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"

    def test_a_second_add_of_the_same_id_keeps_the_first_provenance_and_base_stamp(
        self, state_store: StateStore
    ) -> None:
        first = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", ChangeStatus.PROPOSED
        )
        second = change_stamped(
            OTHER_PROVENANCE, "change-1", "base-fingerprint-2", ChangeStatus.APPLYING
        )
        state_store.add_change(first)

        was_added = state_store.add_change(second)

        found = state_store.find_change(INVENTORY, first.id)
        assert was_added is False
        assert found == first
        assert found is not None
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"
        assert list(state_store.changes(INVENTORY)) == [first]

    def test_a_change_created_in_another_offset_keeps_its_provenance_and_base_stamp(
        self, state_store: StateStore
    ) -> None:
        change = change_stamped(
            PROVENANCE,
            "change-0",
            "base-fingerprint-1",
            created_at=in_new_york(MOMENT),
        )

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found is not None
        assert in_utc(found) == in_utc(change)
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"
        assert [in_utc(listed) for listed in state_store.changes(INVENTORY)] == [
            in_utc(change)
        ]

    def test_changes_with_the_same_id_in_different_tables_keep_their_own_stamps(
        self, state_store: StateStore
    ) -> None:
        inventory_change = change_stamped(PROVENANCE, "change-0", "base-fingerprint-1")
        rates_change = replace(
            change_stamped(OTHER_PROVENANCE, "change-1", "base-fingerprint-2"),
            table=RATES,
        )
        state_store.record_change(inventory_change)
        state_store.record_change(rates_change)

        inventory_found = state_store.find_change(INVENTORY, inventory_change.id)
        rates_found = state_store.find_change(RATES, rates_change.id)

        assert inventory_found == inventory_change
        assert rates_found == rates_change
        assert inventory_found is not None
        assert rates_found is not None
        assert inventory_found.provenance == PROVENANCE
        assert rates_found.provenance == OTHER_PROVENANCE
        assert inventory_found.base_change_id == "change-0"
        assert rates_found.base_change_id == "change-1"
        assert inventory_found.base_fingerprint == "base-fingerprint-1"
        assert rates_found.base_fingerprint == "base-fingerprint-2"

    @pytest.mark.parametrize("kind", list(ChangeKind))
    def test_a_recorded_change_keeps_every_kind_of_schema_change(
        self, state_store: StateStore, kind: ChangeKind
    ) -> None:
        schema_change = SchemaChange(
            kind, "tags", DecimalType(10, 2), ArrayType(PrimitiveType("string"))
        )
        resolved = ResolvedChange(
            schema_change, EvolutionAction.APPLY, EvolutionAction.APPLY
        )
        change = replace(change_record(), changes=(resolved,))

        state_store.record_change(change)

        assert state_store.find_change(INVENTORY, change.id) == change

    @pytest.mark.parametrize(("status", "observed"), BOTTOM_OBSERVATIONS)
    def test_a_change_observing_the_bottom_type_round_trips(
        self, state_store: StateStore, status: ChangeStatus, observed: HiveType
    ) -> None:
        change = change_observing(observed, status)

        state_store.record_change(change)

        assert state_store.find_change(INVENTORY, change.id) == change
        assert list(state_store.changes(INVENTORY)) == [change]
        assert list(state_store.changes(INVENTORY, status)) == [change]

    @pytest.mark.parametrize(("requested", "effective"), ACTION_PAIRS)
    def test_a_recorded_change_keeps_every_requested_and_effective_action(
        self,
        state_store: StateStore,
        requested: EvolutionAction,
        effective: EvolutionAction,
    ) -> None:
        resolved = resolved_change(requested, effective)
        change = replace(change_record(), changes=(resolved,))

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found is not None
        assert found.changes == (resolved,)
        assert found.changes[0].requested is requested
        assert found.changes[0].effective is effective
        assert found.changes[0].reason == resolved.reason

    def test_a_recorded_change_keeps_what_was_requested_what_took_effect_and_why(
        self, state_store: StateStore
    ) -> None:
        change = replace(
            change_record(),
            changes=(APPLIED_COLUMN_ADDED, DOWNGRADED_TYPE_WIDENED),
        )

        state_store.record_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found is not None
        applied, downgraded = found.changes
        assert applied.change == COLUMN_ADDED
        assert applied.requested is EvolutionAction.APPLY
        assert applied.effective is EvolutionAction.APPLY
        assert applied.reason is None
        assert downgraded.change == TYPE_WIDENED
        assert downgraded.requested is EvolutionAction.APPLY
        assert downgraded.effective is EvolutionAction.PROPOSE
        assert downgraded.reason == READER_UNSAFE_REASON

    def test_listed_changes_keep_what_was_requested_what_took_effect_and_why(
        self, state_store: StateStore
    ) -> None:
        change = replace(
            change_record(),
            changes=(APPLIED_COLUMN_ADDED, DOWNGRADED_TYPE_WIDENED),
        )
        state_store.record_change(change)

        listed = list(state_store.changes(INVENTORY, ChangeStatus.PROPOSED))

        assert listed == [change]
        assert listed[0].changes[1].requested is EvolutionAction.APPLY
        assert listed[0].changes[1].effective is EvolutionAction.PROPOSE
        assert listed[0].changes[1].reason == READER_UNSAFE_REASON

    def test_a_recorded_change_is_not_found_under_another_id(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record("change-1"))

        assert state_store.find_change(INVENTORY, "change-2") is None

    def test_a_recorded_change_is_not_found_under_another_table(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record("change-1", INVENTORY))

        assert state_store.find_change(RATES, "change-1") is None

    def test_changes_with_the_same_id_in_different_tables_are_kept_apart(
        self, state_store: StateStore
    ) -> None:
        inventory_change = change_record("change-1", INVENTORY)
        rates_change = change_record("change-1", RATES, ChangeStatus.APPLIED)

        state_store.record_change(inventory_change)
        state_store.record_change(rates_change)

        assert state_store.find_change(INVENTORY, "change-1") == inventory_change
        assert state_store.find_change(RATES, "change-1") == rates_change

    def test_recording_a_change_again_replaces_it(
        self, state_store: StateStore
    ) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        applied = applying.with_status(ChangeStatus.APPLIED)
        state_store.record_change(applying)

        state_store.record_change(applied)

        assert state_store.find_change(INVENTORY, applying.id) == applied

    @pytest.mark.parametrize(("first", "again"), SEQUENCER_SWAPS)
    def test_recording_a_change_again_replaces_the_sequencer_of_its_sample_object(
        self, state_store: StateStore, first: ObjectVersion, again: ObjectVersion
    ) -> None:
        recorded = replace(change_record(), sample_object=first)
        state_store.record_change(recorded)

        state_store.record_change(replace(recorded, sample_object=again))

        found = state_store.find_change(INVENTORY, recorded.id)
        assert found is not None
        assert found.sample_object.sequencer == again.sequencer

    @pytest.mark.parametrize(("first", "again"), OBJECT_DETAIL_SWAPS)
    def test_recording_a_change_again_replaces_every_detail_of_its_sample_object(
        self, state_store: StateStore, first: ObjectVersion, again: ObjectVersion
    ) -> None:
        recorded = replace(change_record(), sample_object=first)
        state_store.record_change(recorded)

        state_store.record_change(replace(recorded, sample_object=again))

        found = state_store.find_change(INVENTORY, recorded.id)
        assert found is not None
        assert exact_fields(found.sample_object) == exact_fields(again)

    @pytest.mark.parametrize(("first", "again"), RESOLUTION_SWAPS)
    def test_recording_a_change_again_replaces_how_its_changes_were_resolved(
        self, state_store: StateStore, first: ResolvedChange, again: ResolvedChange
    ) -> None:
        recorded = replace(change_record(), changes=(first,))
        state_store.record_change(recorded)

        state_store.record_change(replace(recorded, changes=(again,)))

        found = state_store.find_change(INVENTORY, recorded.id)
        assert found is not None
        assert found.changes == (again,)
        assert found.changes[0].requested is again.requested
        assert found.changes[0].effective is again.effective
        assert found.changes[0].reason == again.reason

    @pytest.mark.parametrize("created_at", ANOTHER_CREATION_TIMES)
    def test_recording_a_change_again_with_another_creation_time_is_refused_and_keeps_the_stored_one(
        self, state_store: StateStore, created_at: datetime
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        state_store.record_change(stored)

        with pytest.raises(StateError):
            state_store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=created_at)
            )

        assert state_store.find_change(INVENTORY, stored.id) == stored

    def test_a_refused_record_with_another_creation_time_leaves_the_listing_unchanged(
        self, state_store: StateStore
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        state_store.record_change(stored)

        with pytest.raises(StateError):
            state_store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=minutes_after(5))
            )

        assert list(state_store.changes(INVENTORY)) == [stored]
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == []

    @pytest.mark.parametrize("created_at", ANOTHER_CREATION_TIMES)
    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"),
        [
            pytest.param(
                OTHER_PROVENANCE, "change-1", "base-fingerprint-2", id="other-stamp"
            ),
            pytest.param(None, None, None, id="no-stamp"),
        ],
    )
    def test_a_refused_record_with_another_creation_time_keeps_the_stored_provenance_and_base_stamp(
        self,
        state_store: StateStore,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
        created_at: datetime,
    ) -> None:
        stored = change_stamped(PROVENANCE, "change-0", "base-fingerprint-1")
        state_store.record_change(stored)

        with pytest.raises(StateError):
            state_store.record_change(
                change_stamped(
                    provenance,
                    base_change_id,
                    base_fingerprint,
                    ChangeStatus.APPLIED,
                    created_at,
                )
            )

        found = state_store.find_change(INVENTORY, stored.id)
        assert found == stored
        assert found is not None
        assert found.provenance == PROVENANCE
        assert found.base_change_id == "change-0"
        assert found.base_fingerprint == "base-fingerprint-1"
        assert list(state_store.changes(INVENTORY)) == [stored]
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == []

    def test_recording_a_change_again_with_its_creation_time_replaces_its_status_and_details(
        self, state_store: StateStore
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        replacement = replace(
            stored,
            status=ChangeStatus.APPLIED,
            changes=(DOWNGRADED_TYPE_WIDENED,),
            sample_object=LATER_OBJECT,
            base_version_id="7",
            target_fingerprint="target-fingerprint-1",
        )
        state_store.record_change(stored)

        state_store.record_change(replacement)

        assert state_store.find_change(INVENTORY, stored.id) == replacement

    def test_recording_a_change_again_with_its_creation_time_in_another_offset_replaces_it(
        self, state_store: StateStore
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        replacement = replace(
            stored, status=ChangeStatus.APPLIED, created_at=in_new_york(MOMENT)
        )
        state_store.record_change(stored)

        state_store.record_change(replacement)

        assert state_store.find_change(INVENTORY, stored.id) == replacement
        assert list(state_store.changes(INVENTORY)) == [replacement]

    def test_recording_a_change_stored_in_another_offset_with_its_creation_time_in_utc_replaces_it(
        self, state_store: StateStore
    ) -> None:
        stored = change_record(
            status=ChangeStatus.APPLYING, created_at=in_new_york(MOMENT)
        )
        replacement = replace(stored, status=ChangeStatus.APPLIED, created_at=MOMENT)
        state_store.record_change(stored)

        state_store.record_change(replacement)

        assert state_store.find_change(INVENTORY, stored.id) == replacement
        assert list(state_store.changes(INVENTORY)) == [replacement]

    def test_recording_a_change_again_with_the_other_instant_of_a_repeated_local_time_is_refused(
        self, state_store: StateStore
    ) -> None:
        first_pass = change_record(created_at=fall_back_local_time(30, repeat=False))
        second_pass = replace(
            first_pass,
            status=ChangeStatus.APPLIED,
            created_at=fall_back_local_time(30, repeat=True),
        )
        state_store.record_change(first_pass)

        with pytest.raises(StateError):
            state_store.record_change(second_pass)

        found = state_store.find_change(INVENTORY, first_pass.id)
        assert found is not None
        assert in_utc(found) == in_utc(first_pass)

    def test_adding_a_change_after_a_refused_record_returns_false_and_keeps_the_stored_one(
        self, state_store: StateStore
    ) -> None:
        added = change_record(status=ChangeStatus.PROPOSED)
        state_store.add_change(added)
        with pytest.raises(StateError):
            state_store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=minutes_after(5))
            )

        was_added = state_store.add_change(change_record(status=ChangeStatus.APPLYING))

        assert was_added is False
        assert state_store.find_change(INVENTORY, added.id) == added

    def test_a_refused_record_does_not_stop_a_later_record_with_the_creation_time(
        self, state_store: StateStore
    ) -> None:
        stored = change_record(status=ChangeStatus.APPLYING)
        applied = stored.with_status(ChangeStatus.APPLIED)
        state_store.record_change(stored)
        with pytest.raises(StateError):
            state_store.record_change(replace(applied, created_at=minutes_after(5)))

        state_store.record_change(applied)

        assert state_store.find_change(INVENTORY, stored.id) == applied

    def test_recording_the_same_id_in_another_table_with_another_creation_time_is_independent(
        self, state_store: StateStore
    ) -> None:
        inventory_change = change_record("change-1", INVENTORY)
        rates_change = change_record(
            "change-1", RATES, ChangeStatus.APPLIED, minutes_after(5)
        )
        state_store.record_change(inventory_change)

        state_store.record_change(rates_change)

        assert state_store.find_change(INVENTORY, "change-1") == inventory_change
        assert state_store.find_change(RATES, "change-1") == rates_change

    @pytest.mark.parametrize("created_at", ANOTHER_CREATION_TIMES)
    def test_recording_a_change_after_it_was_added_with_another_creation_time_is_refused(
        self, state_store: StateStore, created_at: datetime
    ) -> None:
        added = change_record(status=ChangeStatus.PROPOSED)
        state_store.add_change(added)

        with pytest.raises(StateError):
            state_store.record_change(
                change_record(status=ChangeStatus.APPLIED, created_at=created_at)
            )

        assert state_store.find_change(INVENTORY, added.id) == added

    def test_a_replaced_change_is_listed_once(self, state_store: StateStore) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        applied = applying.with_status(ChangeStatus.APPLIED)
        state_store.record_change(applying)

        state_store.record_change(applied)

        assert list(state_store.changes(INVENTORY)) == [applied]

    def test_a_replaced_change_is_listed_under_its_new_status_only(
        self, state_store: StateStore
    ) -> None:
        applying = change_record(status=ChangeStatus.APPLYING)
        applied = applying.with_status(ChangeStatus.APPLIED)
        state_store.record_change(applying)

        state_store.record_change(applied)

        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLYING)) == []
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == [applied]

    def test_adding_a_new_change_returns_true(self, state_store: StateStore) -> None:
        was_added = state_store.add_change(change_record())

        assert was_added is True

    @pytest.mark.parametrize("change", CHANGE_VARIANTS)
    def test_an_added_change_is_found_unchanged(
        self, state_store: StateStore, change: ChangeRecord
    ) -> None:
        state_store.add_change(change)

        found = state_store.find_change(INVENTORY, change.id)
        assert found == change
        assert found is not None
        assert found.sample_object.sequencer == change.sample_object.sequencer

    def test_a_second_add_of_the_same_id_returns_false_and_keeps_the_first(
        self, state_store: StateStore
    ) -> None:
        first = change_record(status=ChangeStatus.PROPOSED)
        second = change_record(status=ChangeStatus.APPLYING)
        state_store.add_change(first)

        was_added = state_store.add_change(second)

        assert was_added is False
        assert state_store.find_change(INVENTORY, first.id) == first

    def test_a_second_add_of_the_same_id_created_later_returns_false_and_keeps_the_first(
        self, state_store: StateStore
    ) -> None:
        first = change_record(status=ChangeStatus.PROPOSED)
        second = change_record(
            status=ChangeStatus.APPLYING, created_at=minutes_after(1)
        )
        state_store.add_change(first)

        was_added = state_store.add_change(second)

        assert was_added is False
        assert state_store.find_change(INVENTORY, first.id) == first

    def test_adding_a_change_that_was_recorded_returns_false_and_keeps_the_recorded_one(
        self, state_store: StateStore
    ) -> None:
        recorded = change_record(status=ChangeStatus.APPLYING)
        state_store.record_change(recorded)

        was_added = state_store.add_change(change_record(status=ChangeStatus.PROPOSED))

        assert was_added is False
        assert state_store.find_change(INVENTORY, recorded.id) == recorded

    def test_recording_a_change_that_was_added_replaces_it(
        self, state_store: StateStore
    ) -> None:
        added = change_record(status=ChangeStatus.PROPOSED)
        recorded = change_record(status=ChangeStatus.APPLYING)
        state_store.add_change(added)

        state_store.record_change(recorded)

        assert state_store.find_change(INVENTORY, added.id) == recorded

    def test_adding_the_same_id_in_another_table_returns_true_and_keeps_both(
        self, state_store: StateStore
    ) -> None:
        inventory_change = change_record("change-1", INVENTORY)
        rates_change = change_record("change-1", RATES, ChangeStatus.APPLYING)
        state_store.add_change(inventory_change)

        was_added = state_store.add_change(rates_change)

        assert was_added is True
        assert state_store.find_change(INVENTORY, "change-1") == inventory_change
        assert state_store.find_change(RATES, "change-1") == rates_change

    @pytest.mark.parametrize("status", LISTING_STATUSES)
    def test_an_added_change_is_listed(
        self, state_store: StateStore, status: ChangeStatus | None
    ) -> None:
        added = change_record()
        state_store.add_change(added)

        assert list(state_store.changes(INVENTORY, status)) == [added]

    def test_a_change_added_twice_is_listed_once(self, state_store: StateStore) -> None:
        first = change_record(status=ChangeStatus.PROPOSED)
        state_store.add_change(first)

        state_store.add_change(change_record(status=ChangeStatus.APPLYING))

        assert list(state_store.changes(INVENTORY)) == [first]

    def test_adding_the_same_change_twice_returns_true_then_false(
        self, state_store: StateStore
    ) -> None:
        change = change_record()

        outcomes = [state_store.add_change(change) for _ in range(2)]

        assert outcomes == [True, False]

    def test_a_change_whose_add_was_refused_is_not_listed_under_its_status(
        self, state_store: StateStore
    ) -> None:
        first = change_record(status=ChangeStatus.PROPOSED)
        state_store.add_change(first)

        state_store.add_change(change_record(status=ChangeStatus.APPLYING))

        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLYING)) == []
        assert list(state_store.changes(INVENTORY, ChangeStatus.PROPOSED)) == [first]

    def test_a_change_added_then_recorded_is_listed_under_its_new_status_only(
        self, state_store: StateStore
    ) -> None:
        added = change_record(status=ChangeStatus.PROPOSED)
        recorded = added.with_status(ChangeStatus.APPLIED)
        state_store.add_change(added)

        state_store.record_change(recorded)

        assert list(state_store.changes(INVENTORY, ChangeStatus.PROPOSED)) == []
        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == [recorded]

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_of_two_concurrent_adds_of_the_same_id_exactly_one_wins_and_is_stored(
        self, state_store: StateStore
    ) -> None:
        with ThreadPoolExecutor(max_workers=len(CONTENDING_STATUSES)) as executor:
            races = [
                race_to_add(state_store, executor, change_id)
                for change_id in CONTENDED_CHANGE_IDS
            ]

        assert [outcomes_of(race) for race in races] == [CONTENDED_ADD_OUTCOMES] * len(
            CONTENDED_CHANGE_IDS
        )
        assert [
            state_store.find_change(INVENTORY, change_id)
            for change_id in CONTENDED_CHANGE_IDS
        ] == [winning_change_of(race) for race in races]

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_of_two_concurrent_adds_of_the_same_id_the_winner_keeps_its_whole_stamp(
        self, state_store: StateStore
    ) -> None:
        with ThreadPoolExecutor(max_workers=2) as executor:
            races = [
                race_to_add_stamped(state_store, executor, change_id)
                for change_id in CONTENDED_CHANGE_IDS
            ]

        assert [outcomes_of(race) for race in races] == [CONTENDED_ADD_OUTCOMES] * len(
            CONTENDED_CHANGE_IDS
        )
        assert [
            state_store.find_change(INVENTORY, change_id)
            for change_id in CONTENDED_CHANGE_IDS
        ] == [winning_change_of(race) for race in races]

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_of_a_concurrent_add_and_record_of_the_same_id_the_recorded_one_is_stored(
        self, state_store: StateStore
    ) -> None:
        recorded = [
            change_record(change_id, status=ChangeStatus.APPLYING)
            for change_id in CONTENDED_CHANGE_IDS
        ]

        with ThreadPoolExecutor(max_workers=2) as executor:
            for change in recorded:
                race_add_against_record(state_store, executor, change)

        assert [
            state_store.find_change(INVENTORY, change.id) for change in recorded
        ] == recorded

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_concurrent_adds_of_different_ids_are_all_added(
        self, state_store: StateStore
    ) -> None:
        changes = [change_record(change_id) for change_id in PARALLEL_CHANGE_IDS]

        with ThreadPoolExecutor(max_workers=len(changes)) as executor:
            outcomes = run_together(
                executor,
                [partial(state_store.add_change, change) for change in changes],
            )

        assert outcomes == [True] * len(changes)
        assert change_ids(state_store.changes(INVENTORY)) == sorted(PARALLEL_CHANGE_IDS)

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_listing_changes_while_another_thread_adds_changes_does_not_fail(
        self, state_store: StateStore
    ) -> None:
        for change_id in SEEDED_CHANGE_IDS:
            state_store.record_change(change_record(change_id))
        listed_once = Event()
        all_added = Event()

        with ThreadPoolExecutor(max_workers=2) as executor:
            run_together(
                executor,
                [
                    partial(
                        add_all, state_store, ADDED_CHANGE_IDS, listed_once, all_added
                    ),
                    partial(list_until_all_added, state_store, listed_once, all_added),
                ],
            )

        assert change_ids(state_store.changes(INVENTORY)) == sorted(
            [*SEEDED_CHANGE_IDS, *ADDED_CHANGE_IDS]
        )

    def test_changes_returns_an_iterator(self, state_store: StateStore) -> None:
        listing = state_store.changes(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_changes_of_a_table_without_changes_yield_nothing(
        self, state_store: StateStore
    ) -> None:
        assert list(state_store.changes(INVENTORY)) == []

    def test_changes_yield_every_change_of_the_table_in_any_status(
        self, state_store: StateStore
    ) -> None:
        recorded = [
            change_record(
                f"change-{number}", status=status, created_at=minutes_after(number)
            )
            for number, status in enumerate(ChangeStatus)
        ]
        for change in recorded:
            state_store.record_change(change)

        assert list(state_store.changes(INVENTORY)) == recorded

    def test_changes_do_not_yield_the_changes_of_another_table(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record("inventory-change", INVENTORY))
        state_store.record_change(change_record("rates-change", RATES))

        assert change_ids(state_store.changes(INVENTORY)) == ["inventory-change"]
        assert change_ids(state_store.changes(RATES)) == ["rates-change"]

    def test_changes_yield_the_oldest_first(self, state_store: StateStore) -> None:
        for number in (3, 1, 2):
            state_store.record_change(
                change_record(f"change-{number}", created_at=minutes_after(number))
            )

        assert change_ids(state_store.changes(INVENTORY)) == [
            "change-1",
            "change-2",
            "change-3",
        ]

    def test_changes_created_at_the_same_instant_yield_in_id_order(
        self, state_store: StateStore
    ) -> None:
        for change_id in ("change-b", "change-c", "change-a"):
            state_store.record_change(change_record(change_id, created_at=MOMENT))

        assert change_ids(state_store.changes(INVENTORY)) == [
            "change-a",
            "change-b",
            "change-c",
        ]

    def test_changes_are_ordered_by_instant_whatever_the_offset(
        self, state_store: StateStore
    ) -> None:
        later_in_another_offset = in_new_york(minutes_after(60))
        state_store.record_change(
            change_record("change-2", created_at=later_in_another_offset)
        )
        state_store.record_change(change_record("change-1", created_at=MOMENT))

        assert change_ids(state_store.changes(INVENTORY)) == ["change-1", "change-2"]

    def test_changes_created_while_the_local_clock_repeats_are_ordered_by_instant(
        self, state_store: StateStore
    ) -> None:
        first_pass = fall_back_local_time(30, repeat=False)
        second_pass = fall_back_local_time(30, repeat=True)
        state_store.record_change(change_record("change-b", created_at=first_pass))
        state_store.record_change(change_record("change-a", created_at=second_pass))

        assert change_ids(state_store.changes(INVENTORY)) == ["change-b", "change-a"]

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_changes_filtered_by_status_yield_only_that_status(
        self, state_store: StateStore, status: ChangeStatus
    ) -> None:
        for number, recorded_status in enumerate(ChangeStatus):
            state_store.record_change(
                change_record(
                    f"change-{recorded_status.value}",
                    status=recorded_status,
                    created_at=minutes_after(number),
                )
            )

        listed = change_ids(state_store.changes(INVENTORY, status))

        assert listed == [f"change-{status.value}"]

    def test_changes_filtered_by_status_yield_the_oldest_first(
        self, state_store: StateStore
    ) -> None:
        applied = ChangeStatus.APPLIED
        state_store.record_change(
            change_record("newest", status=applied, created_at=minutes_after(30))
        )
        state_store.record_change(
            change_record("other-status", created_at=minutes_after(20))
        )
        state_store.record_change(
            change_record("oldest", status=applied, created_at=minutes_after(10))
        )

        assert change_ids(state_store.changes(INVENTORY, applied)) == [
            "oldest",
            "newest",
        ]

    def test_changes_filtered_by_a_status_nothing_has_yield_nothing(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record(status=ChangeStatus.PROPOSED))

        assert list(state_store.changes(INVENTORY, ChangeStatus.APPLIED)) == []

    def test_changes_filtered_by_status_do_not_yield_another_tables_changes(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record("inventory-change", INVENTORY))
        state_store.record_change(change_record("rates-change", RATES))

        listed = state_store.changes(RATES, ChangeStatus.PROPOSED)

        assert change_ids(listed) == ["rates-change"]

    def test_changes_filtered_by_status_return_an_iterator(
        self, state_store: StateStore
    ) -> None:
        listing = state_store.changes(INVENTORY, ChangeStatus.APPLIED)

        assert isinstance(listing, Iterator)

    def test_an_unknown_partition_is_not_found(self, state_store: StateStore) -> None:
        assert state_store.find_partition(INVENTORY, UNKNOWN_PARTITION) is None

    @pytest.mark.parametrize("state", PARTITION_VARIANTS)
    def test_a_saved_partition_is_found_unchanged(
        self, state_store: StateStore, state: PartitionState
    ) -> None:
        state_store.save_partition(state)

        assert partition_of(state_store, state) == state

    def test_a_saved_partition_is_not_found_under_other_values(
        self, state_store: StateStore
    ) -> None:
        state_store.save_partition(registered_partition(OCTOBER))

        assert state_store.find_partition(INVENTORY, NOVEMBER) is None

    def test_a_saved_partition_is_not_found_under_another_table(
        self, state_store: StateStore
    ) -> None:
        state_store.save_partition(registered_partition(OCTOBER, INVENTORY))

        assert state_store.find_partition(RATES, OCTOBER) is None

    def test_partitions_with_different_values_are_kept_apart(
        self, state_store: StateStore
    ) -> None:
        october = registered_partition(OCTOBER)
        november = partition_in(PartitionStatus.QUARANTINED, NOVEMBER)

        state_store.save_partition(october)
        state_store.save_partition(november)

        assert partition_of(state_store, october) == october
        assert partition_of(state_store, november) == november

    def test_partitions_with_the_same_values_in_different_tables_are_kept_apart(
        self, state_store: StateStore
    ) -> None:
        inventory = registered_partition(OCTOBER, INVENTORY)
        rates = partition_in(PartitionStatus.REMOVED, OCTOBER, RATES)

        state_store.save_partition(inventory)
        state_store.save_partition(rates)

        assert partition_of(state_store, inventory) == inventory
        assert partition_of(state_store, rates) == rates

    def test_saving_a_partition_again_replaces_it(
        self, state_store: StateStore
    ) -> None:
        registered = registered_partition()
        empty_candidate = registered.mark_empty_candidate(minutes_after(10))
        state_store.save_partition(registered)
        state_store.save_partition(empty_candidate)

        removed = empty_candidate.mark_removed(minutes_after(20))
        state_store.save_partition(removed)

        assert partition_of(state_store, removed) == removed

    def test_saving_a_partition_again_forgets_the_earlier_empty_since(
        self, state_store: StateStore
    ) -> None:
        empty_candidate = registered_partition().mark_empty_candidate(minutes_after(10))
        state_store.save_partition(empty_candidate)
        registered_again = empty_candidate.mark_registered(minutes_after(20))

        state_store.save_partition(registered_again)

        found = partition_of(state_store, registered_again)
        assert found is not None
        assert found.empty_since is None

    def test_partitions_with_status_returns_an_iterator(
        self, state_store: StateStore
    ) -> None:
        listing = state_store.partitions_with_status(
            INVENTORY, PartitionStatus.REGISTERED
        )

        assert isinstance(listing, Iterator)

    @pytest.mark.parametrize("status", list(PartitionStatus))
    def test_partitions_with_status_yield_nothing_when_none_is_saved(
        self, state_store: StateStore, status: PartitionStatus
    ) -> None:
        assert saved_partitions(state_store, status) == set()

    @pytest.mark.parametrize("status", list(PartitionStatus))
    def test_partitions_with_status_yield_only_that_status(
        self, state_store: StateStore, status: PartitionStatus
    ) -> None:
        states = one_partition_per_status()
        for state in states:
            state_store.save_partition(state)

        listed = saved_partitions(state_store, status)

        assert listed == {state for state in states if state.status is status}

    def test_partitions_with_status_yield_every_partition_in_that_status(
        self, state_store: StateStore
    ) -> None:
        states = {
            registered_partition(values) for values in (OCTOBER, NOVEMBER, DECEMBER)
        }
        for state in states:
            state_store.save_partition(state)

        listed = saved_partitions(state_store, PartitionStatus.REGISTERED)

        assert listed == states

    def test_partitions_with_status_do_not_yield_another_tables_partitions(
        self, state_store: StateStore
    ) -> None:
        inventory = registered_partition(OCTOBER, INVENTORY)
        rates = registered_partition(OCTOBER, RATES)
        state_store.save_partition(inventory)
        state_store.save_partition(rates)

        listed = saved_partitions(state_store, PartitionStatus.REGISTERED, RATES)

        assert listed == {rates}

    def test_a_partition_that_changed_status_is_not_yielded_under_the_old_status(
        self, state_store: StateStore
    ) -> None:
        registered = registered_partition()
        state_store.save_partition(registered)
        empty_candidate = registered.mark_empty_candidate(minutes_after(10))

        state_store.save_partition(empty_candidate)

        assert saved_partitions(state_store, PartitionStatus.REGISTERED) == set()

    def test_a_partition_that_changed_status_is_yielded_under_the_new_status(
        self, state_store: StateStore
    ) -> None:
        registered = registered_partition()
        state_store.save_partition(registered)
        empty_candidate = registered.mark_empty_candidate(minutes_after(10))

        state_store.save_partition(empty_candidate)

        listed = saved_partitions(state_store, PartitionStatus.EMPTY_CANDIDATE)
        assert listed == {empty_candidate}

    def test_an_unknown_run_is_not_found(self, state_store: StateStore) -> None:
        assert state_store.find_run(UNKNOWN_RUN_ID) is None

    @pytest.mark.parametrize("run", RUN_VARIANTS)
    def test_a_recorded_run_is_found_unchanged(
        self, state_store: StateStore, run: RunRecord
    ) -> None:
        state_store.record_run(run)

        assert state_store.find_run(run.run_id) == run

    def test_a_recorded_run_is_not_found_under_another_run_id(
        self, state_store: StateStore
    ) -> None:
        state_store.record_run(run_record(RUN_ID))

        assert state_store.find_run(OTHER_RUN_ID) is None

    def test_runs_with_different_ids_are_kept_apart(
        self, state_store: StateStore
    ) -> None:
        first = run_record(RUN_ID, INVENTORY)
        second = run_record(
            OTHER_RUN_ID,
            RATES,
            replace(RUN_SUMMARY, scope="all", outcomes=RUN_OUTCOMES),
            minutes_after(30),
            minutes_after(45),
        )

        state_store.record_run(first)
        state_store.record_run(second)

        assert state_store.find_run(RUN_ID) == first
        assert state_store.find_run(OTHER_RUN_ID) == second

    def test_recording_a_run_again_replaces_it(self, state_store: StateStore) -> None:
        failed = replace(
            RUN_SUMMARY, status="failed", succeeded=0, failed=2, error=RUN_ERROR
        )
        state_store.record_run(run_record(summary=failed))
        redriven = run_record(
            summary=replace(RUN_SUMMARY, succeeded=8),
            started_at=minutes_after(30),
            finished_at=minutes_after(40),
        )

        state_store.record_run(redriven)

        assert state_store.find_run(RUN_ID) == redriven

    def test_recording_a_run_again_forgets_the_earlier_outcomes_error_and_cause(
        self, state_store: StateStore
    ) -> None:
        detailed = replace(
            RUN_SUMMARY, outcomes=RUN_OUTCOMES, error=RUN_ERROR, cause=RUN_CAUSE
        )
        state_store.record_run(run_record(summary=detailed))

        state_store.record_run(run_record(summary=RUN_SUMMARY))

        found = state_store.find_run(RUN_ID)
        assert found is not None
        assert dict(found.summary.outcomes) == {}
        assert found.summary.error is None
        assert found.summary.cause is None

    def test_a_recorded_run_is_not_found_as_a_change_with_the_same_id(
        self, state_store: StateStore
    ) -> None:
        state_store.record_run(run_record(SHARED_CHANGE_ID))

        assert state_store.find_change(INVENTORY, SHARED_CHANGE_ID) is None

    def test_a_recorded_run_is_not_listed_among_the_changes_of_its_table(
        self, state_store: StateStore
    ) -> None:
        state_store.record_run(run_record(SHARED_CHANGE_ID))

        assert list(state_store.changes(INVENTORY)) == []

    def test_a_recorded_change_is_not_found_as_a_run_with_the_same_id(
        self, state_store: StateStore
    ) -> None:
        state_store.record_change(change_record(SHARED_CHANGE_ID))

        assert state_store.find_run(SHARED_CHANGE_ID) is None

    def test_a_run_and_a_change_with_the_same_id_are_kept_apart(
        self, state_store: StateStore
    ) -> None:
        change = change_record(SHARED_CHANGE_ID)
        run = run_record(SHARED_CHANGE_ID)

        state_store.record_change(change)
        state_store.record_run(run)

        assert state_store.find_change(INVENTORY, SHARED_CHANGE_ID) == change
        assert state_store.find_run(SHARED_CHANGE_ID) == run

    def test_a_recorded_run_is_not_found_as_a_partition(
        self, state_store: StateStore
    ) -> None:
        state_store.record_run(run_record(SHARED_PARTITION_ID))

        assert state_store.find_partition(INVENTORY, OCTOBER) is None

    @pytest.mark.parametrize("status", list(PartitionStatus))
    def test_a_recorded_run_is_not_listed_among_the_partitions_of_its_table(
        self, state_store: StateStore, status: PartitionStatus
    ) -> None:
        state_store.record_run(run_record(SHARED_PARTITION_ID))

        assert saved_partitions(state_store, status) == set()

    def test_a_saved_partition_is_not_found_as_a_run_with_the_same_values(
        self, state_store: StateStore
    ) -> None:
        state_store.save_partition(registered_partition(OCTOBER))

        assert state_store.find_run(SHARED_PARTITION_ID) is None

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_concurrent_recordings_of_different_runs_are_all_stored(
        self, state_store: StateStore
    ) -> None:
        runs = [run_record(run_id) for run_id in PARALLEL_RUN_IDS]

        with ThreadPoolExecutor(max_workers=len(runs)) as executor:
            run_together(
                executor, [partial(state_store.record_run, run) for run in runs]
            )

        assert [state_store.find_run(run.run_id) for run in runs] == runs

    @pytest.mark.usefixtures("frequent_thread_switches")
    def test_of_two_concurrent_recordings_of_the_same_run_one_is_stored_whole(
        self, state_store: StateStore
    ) -> None:
        with ThreadPoolExecutor(max_workers=2) as executor:
            races = [
                race_to_record(state_store, executor, run_id)
                for run_id in CONTENDED_RUN_IDS
            ]

        stored = [state_store.find_run(run_id) for run_id in CONTENDED_RUN_IDS]
        assert all(found in race for found, race in zip(stored, races, strict=True))
