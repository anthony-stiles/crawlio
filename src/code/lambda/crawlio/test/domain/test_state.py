import base64
import gzip
import hashlib
import time
from collections.abc import Callable, Mapping, MutableMapping
from contextlib import suppress
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import StrEnum
from itertools import product
from zoneinfo import ZoneInfo

import pytest
from crawlio.domain.catalog import CorruptSnapshot
from crawlio.domain.contract import TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import Envelope, EventOrigin, EventType, Provenance
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import (
    SEQUENCER_WIDTH,
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    PartitionRef,
    Sequencer,
    TableRef,
    WriteEvidence,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.state import (
    ArchivedSnapshot,
    ChangeRecord,
    ChangeStatus,
    Claim,
    ClaimStatus,
    InlineSnapshot,
    ObjectReceipts,
    PartitionState,
    PartitionStatus,
    Receipt,
    ReceiptStatus,
    RunKind,
    RunRecord,
    RunSummary,
    SnapshotRef,
    StateError,
)
from hypothesis import given
from hypothesis import strategies as st

BUCKET = "example-lake"
INVENTORY = TableRef("example_db", "inventory")
RATES = TableRef("example_db", "rates")
OBJECT_VERSION = ObjectVersion(
    ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-0.parquet"),
    1024,
    "abc123",
)
PARTITION = PartitionRef(INVENTORY, ("year", "month"), ("2026", "10"))
PARTITION_LOCATION = S3Location(BUCKET, "lake/inventory/year=2026/month=10/")
COLUMN_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "discount", None, PrimitiveType("double")
)
TYPE_WIDENED = SchemaChange(
    ChangeKind.TYPE_WIDENED, "quantity", PrimitiveType("int"), PrimitiveType("bigint")
)
READER_UNSAFE_REASON = "readerUnsafe:parquet:int->bigint"
APPLIED_COLUMN_ADDED = ResolvedChange(
    COLUMN_ADDED, EvolutionAction.APPLY, EvolutionAction.APPLY
)
DOWNGRADED_TYPE_WIDENED = ResolvedChange(
    TYPE_WIDENED,
    EvolutionAction.APPLY,
    EvolutionAction.PROPOSE,
    READER_UNSAFE_REASON,
)
RESOLVED_CHANGES = (APPLIED_COLUMN_ADDED, DOWNGRADED_TYPE_WIDENED)
SNAPSHOT_TEXT = '{"Name": "inventory", "TableType": "EXTERNAL_TABLE"}'
COMPRESSED_SNAPSHOT = gzip.compress(SNAPSHOT_TEXT.encode("utf-8"))
CORRUPT_COMPRESSED_SNAPSHOTS = [
    pytest.param(b"not gzip", id="not-gzip"),
    pytest.param(
        COMPRESSED_SNAPSHOT[: len(COMPRESSED_SNAPSHOT) // 2], id="truncated-gzip"
    ),
    pytest.param(gzip.compress(b"\xff\xfe\xfd"), id="gzip-of-non-utf8-bytes"),
    pytest.param(COMPRESSED_SNAPSHOT + b"garbage", id="gzip-followed-by-garbage"),
    pytest.param(
        COMPRESSED_SNAPSHOT + COMPRESSED_SNAPSHOT[:5],
        id="gzip-followed-by-a-cut-off-member",
    ),
    pytest.param(COMPRESSED_SNAPSHOT[:-8] + bytes(8), id="gzip-with-a-wrong-trailer"),
]
CONFIDENTIAL_TEXT = "tenant-password-hunter2"
CORRUPT_COMPRESSED_CONFIDENTIAL_TEXTS = [
    pytest.param(CONFIDENTIAL_TEXT.encode("utf-8"), id="not-gzip"),
    pytest.param(
        gzip.compress(CONFIDENTIAL_TEXT.encode("utf-8"), compresslevel=0)[:-8],
        id="truncated-gzip",
    ),
    pytest.param(
        gzip.compress(CONFIDENTIAL_TEXT.encode("utf-8") + b"\xff", compresslevel=0),
        id="gzip-of-non-utf8-bytes",
    ),
]
GZIP_HEADER = COMPRESSED_SNAPSHOT[:10]
ARCHIVE_URI = "s3://example-lake/archive/inventory/change-1.json.gz"
BLANK_TEXTS = ["", " ", "\t\n"]
UNICODE_BLANK_TEXTS = ["\u00a0", "\u2003", "\u3000", " \u00a0\t\n"]
EVERY_BLANK_TEXT = [*BLANK_TEXTS, *UNICODE_BLANK_TEXTS]
PROVENANCE = Provenance(TableMode.SHADOW, EventOrigin.RECONCILE, "run-1")
STAMP_PRESENCES = [
    pytest.param(
        PROVENANCE if has_provenance else None,
        "change-0" if has_base_change_id else None,
        "base-fingerprint-1" if has_base_fingerprint else None,
        id=(
            f"provenance-{has_provenance}-base-change-id-{has_base_change_id}"
            f"-base-fingerprint-{has_base_fingerprint}"
        ),
    )
    for has_provenance, has_base_change_id, has_base_fingerprint in product(
        [False, True], repeat=3
    )
]
DIFFERING_STAMPS = [
    pytest.param(
        Provenance(TableMode.ACTIVE, EventOrigin.RECONCILE, "run-1"),
        "change-0",
        "base-fingerprint-1",
        id="provenance-mode",
    ),
    pytest.param(
        Provenance(TableMode.SHADOW, EventOrigin.OPERATOR, "run-1"),
        "change-0",
        "base-fingerprint-1",
        id="provenance-origin",
    ),
    pytest.param(
        Provenance(TableMode.SHADOW, EventOrigin.RECONCILE, "run-2"),
        "change-0",
        "base-fingerprint-1",
        id="provenance-correlation-id",
    ),
    pytest.param(None, "change-0", "base-fingerprint-1", id="missing-provenance"),
    pytest.param(PROVENANCE, "change-1", "base-fingerprint-1", id="base-change-id"),
    pytest.param(
        PROVENANCE, "Change-0", "base-fingerprint-1", id="base-change-id-case"
    ),
    pytest.param(PROVENANCE, None, "base-fingerprint-1", id="missing-base-change-id"),
    pytest.param(PROVENANCE, "change-0", "base-fingerprint-2", id="base-fingerprint"),
    pytest.param(PROVENANCE, "change-0", None, id="missing-base-fingerprint"),
]
FIRST_AT = datetime(2026, 10, 27, 19, 5, tzinfo=UTC)
SECOND_AT = FIRST_AT + timedelta(minutes=30)
THIRD_AT = FIRST_AT + timedelta(minutes=60)
FOURTH_AT = FIRST_AT + timedelta(minutes=90)
NEW_YORK_WINTER = timezone(timedelta(hours=-5))
UTC_PLUS_FIVE = timezone(timedelta(hours=5))
NEW_YORK = ZoneInfo("America/New_York")
RUN_ID = "arn:aws:states:us-east-1:123456789012:execution:example-reconcile:run-1"
OTHER_RUN_ID = "arn:aws:states:us-east-1:123456789012:execution:example-reconcile:run-2"
OUTCOMES = {"registered": 3, "marked_empty": 1, "removed": 2}
ERROR = "States.TaskFailed"
CAUSE = "Lambda function timed out after 300 seconds"

Transition = Callable[[PartitionState, datetime], PartitionState]


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def with_byte_flipped(position: int, mask: int) -> bytes:
    damaged = bytearray(COMPRESSED_SNAPSHOT)
    damaged[position] ^= mask

    return bytes(damaged)


ARBITRARY_COMPRESSED_BYTES = st.one_of(
    st.binary(),
    st.binary().map(lambda body: GZIP_HEADER + body),
    st.builds(
        with_byte_flipped,
        st.integers(min_value=0, max_value=len(COMPRESSED_SNAPSHOT) - 1),
        st.integers(min_value=1, max_value=255),
    ),
)


class ZoneWithoutOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


def envelope(event_id: str = "event-1") -> Envelope:
    return Envelope(
        id=event_id,
        type=EventType.PARTITION_AVAILABLE,
        occurred_at=FIRST_AT,
        deployment="example-prod",
        database="example_db",
        table="inventory",
        crawlio_version="0.1.0",
        mode=TableMode.ACTIVE,
        origin=EventOrigin.NOTIFICATION,
        correlation_id="message-1",
        detail={},
    )


def change_record(
    change_id: str = "change-1",
    status: ChangeStatus = ChangeStatus.PROPOSED,
    observed_fingerprint: str = "fingerprint-1",
    previous_snapshot: SnapshotRef | None = None,
    created_at: datetime = FIRST_AT,
    changes: tuple[ResolvedChange, ...] = RESOLVED_CHANGES,
) -> ChangeRecord:
    return ChangeRecord(
        id=change_id,
        table=INVENTORY,
        status=status,
        changes=changes,
        observed_fingerprint=observed_fingerprint,
        sample_object=OBJECT_VERSION,
        previous_snapshot=previous_snapshot,
        created_at=created_at,
    )


def change_record_against(
    base_version_id: str | None,
    target_fingerprint: str | None,
    status: ChangeStatus = ChangeStatus.APPLYING,
) -> ChangeRecord:
    return ChangeRecord(
        id="change-1",
        table=INVENTORY,
        status=status,
        changes=RESOLVED_CHANGES,
        observed_fingerprint="fingerprint-1",
        sample_object=OBJECT_VERSION,
        previous_snapshot=None,
        created_at=FIRST_AT,
        base_version_id=base_version_id,
        target_fingerprint=target_fingerprint,
    )


def change_record_stamped(
    provenance: Provenance | None,
    base_change_id: str | None,
    base_fingerprint: str | None,
    status: ChangeStatus = ChangeStatus.APPLYING,
) -> ChangeRecord:
    return ChangeRecord(
        id="change-1",
        table=INVENTORY,
        status=status,
        changes=RESOLVED_CHANGES,
        observed_fingerprint="fingerprint-1",
        sample_object=OBJECT_VERSION,
        previous_snapshot=None,
        created_at=FIRST_AT,
        provenance=provenance,
        base_change_id=base_change_id,
        base_fingerprint=base_fingerprint,
    )


def partition_state(
    status: PartitionStatus = PartitionStatus.REGISTERED,
    empty_since: datetime | None = None,
    updated_at: datetime = FIRST_AT,
) -> PartitionState:
    return PartitionState(
        partition=PARTITION,
        status=status,
        location=PARTITION_LOCATION,
        empty_since=empty_since,
        updated_at=updated_at,
    )


def partition_state_in(status: PartitionStatus) -> PartitionState:
    is_empty_candidate = status is PartitionStatus.EMPTY_CANDIDATE

    return partition_state(status, FIRST_AT if is_empty_candidate else None)


def run_summary(
    scope: str = "recent",
    applied: bool = True,
    status: str = "succeeded",
    succeeded: int = 6,
    failed: int = 0,
    outcomes: Mapping[str, int] | None = None,
    error: str | None = None,
    cause: str | None = None,
) -> RunSummary:
    return RunSummary(
        scope=scope,
        applied=applied,
        status=status,
        succeeded=succeeded,
        failed=failed,
        outcomes={} if outcomes is None else outcomes,
        error=error,
        cause=cause,
    )


SUMMARY = run_summary(outcomes=OUTCOMES)


def run_record(
    run_id: str = RUN_ID,
    table: TableRef = INVENTORY,
    started_at: datetime = FIRST_AT,
    finished_at: datetime = THIRD_AT,
    summary: RunSummary = SUMMARY,
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        kind=RunKind.RECONCILE,
        table=table,
        started_at=started_at,
        finished_at=finished_at,
        summary=summary,
    )


def fall_back_local_time(minute: int, is_repeat: bool) -> datetime:
    return datetime(2025, 11, 2, 1, minute, tzinfo=NEW_YORK, fold=int(is_repeat))


OUTCOME_NAMES = st.text(min_size=1).filter(lambda name: bool(name.strip()))
RUN_DURATIONS = st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=30))
NEGATIVE_RUN_DURATIONS = st.timedeltas(
    min_value=timedelta(days=-30), max_value=timedelta(microseconds=-1)
)
RUN_ZONES = st.sampled_from([UTC, NEW_YORK_WINTER, UTC_PLUS_FIVE])


NAIVE_TIMESTAMPS = [
    pytest.param(datetime(2026, 10, 27, 19, 5), id="no-zone"),
    pytest.param(
        datetime(2026, 10, 27, 19, 5, tzinfo=ZoneWithoutOffset()),
        id="zone-without-offset",
    ),
]
WIRE_VALUES = [
    pytest.param(
        ChangeStatus,
        {
            "APPLYING": "applying",
            "PROPOSED": "proposed",
            "QUARANTINED": "quarantined",
            "APPLIED": "applied",
            "APPROVED": "approved",
            "REJECTED": "rejected",
            "ROLLED_BACK": "rolled_back",
            "SUPERSEDED": "superseded",
        },
        id="change-status",
    ),
    pytest.param(
        PartitionStatus,
        {
            "REGISTERED": "registered",
            "QUARANTINED": "quarantined",
            "EMPTY_CANDIDATE": "empty_candidate",
            "REMOVED": "removed",
        },
        id="partition-status",
    ),
    pytest.param(
        ReceiptStatus,
        {
            "PROCESSING": "processing",
            "PUBLISHING": "publishing",
            "COMMITTED": "committed",
            "QUARANTINED": "quarantined",
            "REJECTED": "rejected",
            "IGNORED": "ignored",
            "SUPERSEDED": "superseded",
            "REMOVED": "removed",
        },
        id="receipt-status",
    ),
    pytest.param(
        ClaimStatus,
        {"ACQUIRED": "acquired", "BUSY": "busy", "FINALIZED": "finalized"},
        id="claim-status",
    ),
    pytest.param(RunKind, {"RECONCILE": "reconcile"}, id="run-kind"),
]
PREVIOUS_SNAPSHOTS = [
    pytest.param(None, id="none"),
    pytest.param(InlineSnapshot.of(SNAPSHOT_TEXT), id="inline"),
    pytest.param(ArchivedSnapshot(ARCHIVE_URI), id="archived"),
]
STATUSES_WITHOUT_EMPTY_PERIOD = [
    PartitionStatus.REGISTERED,
    PartitionStatus.QUARANTINED,
    PartitionStatus.REMOVED,
]
TRANSITIONS = [
    pytest.param(PartitionState.mark_empty_candidate, id="mark-empty-candidate"),
    pytest.param(PartitionState.mark_registered, id="mark-registered"),
    pytest.param(PartitionState.mark_removed, id="mark-removed"),
]
TRANSITIONS_TO_STATUS = [
    pytest.param(
        PartitionState.mark_empty_candidate,
        PartitionStatus.EMPTY_CANDIDATE,
        id="mark-empty-candidate",
    ),
    pytest.param(
        PartitionState.mark_registered, PartitionStatus.REGISTERED, id="mark-registered"
    ),
    pytest.param(
        PartitionState.mark_removed, PartitionStatus.REMOVED, id="mark-removed"
    ),
]
FINAL_RECEIPT_STATUSES = [
    ReceiptStatus.COMMITTED,
    ReceiptStatus.QUARANTINED,
    ReceiptStatus.REJECTED,
    ReceiptStatus.IGNORED,
    ReceiptStatus.SUPERSEDED,
    ReceiptStatus.REMOVED,
]
IN_FLIGHT_RECEIPT_STATUSES = [ReceiptStatus.PROCESSING, ReceiptStatus.PUBLISHING]
UNACQUIRED_CLAIM_STATUSES = [ClaimStatus.BUSY, ClaimStatus.FINALIZED]
OBJECT_KEY = OBJECT_VERSION.key
OBJECT_KEY_IN_OTHER_BUCKET = ObjectKey("other-lake", OBJECT_KEY.key)
OTHER_OBJECT_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-1.parquet")
FIRST_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-a")
SECOND_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-b")
THIRD_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-c")
FOURTH_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-d")
VERSIONED_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-a", version_id="version-1")
OTHER_VERSIONED_GENERATION = ObjectVersion(
    OBJECT_KEY, 1024, "etag-a", version_id="version-2"
)
GENERATIONS_IN_ORDER = (
    FIRST_GENERATION,
    SECOND_GENERATION,
    THIRD_GENERATION,
    FOURTH_GENERATION,
    VERSIONED_GENERATION,
)
FIRST_GENERATION_REWRITTEN = ObjectVersion(OBJECT_KEY, 2048, "etag-a")
FIRST_GENERATION_OF_OTHER_KEY = ObjectVersion(OTHER_OBJECT_KEY, 1024, "etag-a")
VERSIONS_OF_THE_FIRST_GENERATION = [
    pytest.param(FIRST_GENERATION, id="the-same-version"),
    pytest.param(
        FIRST_GENERATION_REWRITTEN, id="the-same-generation-with-another-size"
    ),
]
VERSIONS_UNLIKE_THE_FIRST_GENERATION = [
    pytest.param(SECOND_GENERATION, id="another-etag"),
    pytest.param(VERSIONED_GENERATION, id="the-same-etag-with-a-version-id"),
    pytest.param(FIRST_GENERATION_OF_OTHER_KEY, id="the-same-etag-of-another-key"),
]
OTHER_KEY_GENERATION = ObjectVersion(OTHER_OBJECT_KEY, 1024, "etag-b")
OTHER_BUCKET_GENERATION = ObjectVersion(OBJECT_KEY_IN_OTHER_BUCKET, 1024, "etag-b")


def final_receipt_of(
    version: ObjectVersion, status: ReceiptStatus = ReceiptStatus.COMMITTED
) -> Receipt:
    return Receipt(version, status)


MIXED_OBJECT_KEYS = [
    pytest.param(
        (final_receipt_of(FIRST_GENERATION), final_receipt_of(OTHER_KEY_GENERATION)),
        (),
        id="two-keys-among-final-receipts",
    ),
    pytest.param(
        (),
        (FIRST_GENERATION, OTHER_KEY_GENERATION),
        id="two-keys-among-in-flight-versions",
    ),
    pytest.param(
        (final_receipt_of(FIRST_GENERATION),),
        (OTHER_KEY_GENERATION,),
        id="a-final-key-and-another-in-flight-key",
    ),
    pytest.param(
        (final_receipt_of(FIRST_GENERATION), final_receipt_of(OTHER_BUCKET_GENERATION)),
        (),
        id="the-same-key-in-two-buckets-among-final-receipts",
    ),
    pytest.param(
        (final_receipt_of(FIRST_GENERATION),),
        (OTHER_BUCKET_GENERATION,),
        id="the-same-key-in-two-buckets-across-both",
    ),
]
REPEATED_GENERATIONS = [
    pytest.param(
        (final_receipt_of(FIRST_GENERATION), final_receipt_of(FIRST_GENERATION)),
        (),
        id="twice-among-final-receipts",
    ),
    pytest.param(
        (
            final_receipt_of(FIRST_GENERATION),
            final_receipt_of(FIRST_GENERATION, ReceiptStatus.QUARANTINED),
        ),
        (),
        id="twice-among-final-receipts-with-another-status",
    ),
    pytest.param(
        (),
        (FIRST_GENERATION, FIRST_GENERATION),
        id="twice-among-in-flight-versions",
    ),
    pytest.param(
        (),
        (FIRST_GENERATION, SECOND_GENERATION, FIRST_GENERATION),
        id="twice-among-in-flight-versions-apart",
    ),
    pytest.param(
        (),
        (FIRST_GENERATION, FIRST_GENERATION_REWRITTEN),
        id="twice-among-in-flight-versions-with-other-metadata",
    ),
    pytest.param(
        (final_receipt_of(FIRST_GENERATION),),
        (FIRST_GENERATION,),
        id="once-final-and-once-in-flight",
    ),
    pytest.param(
        (final_receipt_of(FIRST_GENERATION),),
        (FIRST_GENERATION_REWRITTEN,),
        id="once-final-and-once-in-flight-with-other-metadata",
    ),
]
IMMUTABLE_FIELDS = [
    pytest.param(InlineSnapshot.of(SNAPSHOT_TEXT), "compressed", id="inline-snapshot"),
    pytest.param(ArchivedSnapshot(ARCHIVE_URI), "uri", id="archived-snapshot"),
    pytest.param(change_record(), "status", id="change-record"),
    pytest.param(partition_state(), "status", id="partition-state"),
    pytest.param(Claim.busy(OBJECT_VERSION), "status", id="claim"),
    pytest.param(
        Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED), "status", id="receipt"
    ),
    pytest.param(ObjectReceipts(), "final", id="object-receipts"),
    pytest.param(SUMMARY, "status", id="run-summary"),
    pytest.param(run_record(), "run_id", id="run-record"),
]
BOOLEAN_COUNTS = [pytest.param(True, id="true"), pytest.param(False, id="false")]
NEGATIVE_COUNTS = [-1, -100]
ZONES = [UTC, NEW_YORK_WINTER, UTC_PLUS_FIVE]
ZONE_IDS = ["utc", "behind-utc", "ahead-of-utc"]
AWARE_MOMENTS = st.datetimes(
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=RUN_ZONES,
)
UNNORMALISABLE_TIMESTAMPS = [
    pytest.param(
        datetime(9999, 12, 31, 23, 59, tzinfo=NEW_YORK_WINTER),
        id="past-the-latest-utc-time",
    ),
    pytest.param(
        datetime(1, 1, 1, tzinfo=UTC_PLUS_FIVE),
        id="before-the-earliest-utc-time",
    ),
]
EXTREME_UTC_TIMESTAMPS = [
    pytest.param(datetime.max.replace(tzinfo=UTC), id="latest"),
    pytest.param(datetime.min.replace(tzinfo=UTC), id="earliest"),
]
EDGE_OF_UTC_TIMESTAMPS = [
    pytest.param(
        datetime(1, 1, 1, 5, 0, tzinfo=UTC_PLUS_FIVE),
        datetime.min.replace(tzinfo=UTC),
        id="the-earliest-utc-time-from-an-ahead-offset",
    ),
    pytest.param(
        datetime(9999, 12, 31, 18, 59, 59, 999999, tzinfo=NEW_YORK_WINTER),
        datetime.max.replace(tzinfo=UTC),
        id="the-latest-utc-time-from-a-behind-offset",
    ),
]
JUST_PAST_UTC_TIMESTAMPS = [
    pytest.param(
        datetime(1, 1, 1, 4, 59, 59, 999999, tzinfo=UTC_PLUS_FIVE),
        id="a-microsecond-before-the-earliest-utc-time",
    ),
    pytest.param(
        datetime(9999, 12, 31, 19, 0, tzinfo=NEW_YORK_WINTER),
        id="a-microsecond-after-the-latest-utc-time",
    ),
]
COMPARED_TOO_EARLY = "the ordinal was compared before its type was checked"


class IntegerSubclass(int):
    pass


class OrdinalThatMustNotBeCompared:
    def __eq__(self, other: object) -> bool:
        raise AssertionError(COMPARED_TOO_EARLY)

    def __lt__(self, other: object) -> bool:
        raise AssertionError(COMPARED_TOO_EARLY)

    def __le__(self, other: object) -> bool:
        raise AssertionError(COMPARED_TOO_EARLY)

    def __gt__(self, other: object) -> bool:
        raise AssertionError(COMPARED_TOO_EARLY)

    def __ge__(self, other: object) -> bool:
        raise AssertionError(COMPARED_TOO_EARLY)


NON_INTEGER_ORDINALS = [
    pytest.param(0.0, id="float-equal-to-zero"),
    pytest.param(1.0, id="float-equal-to-one"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param(float("nan"), id="not-a-number"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(Decimal(1), id="decimal-equal-to-one"),
    pytest.param("1", id="text"),
    pytest.param(None, id="none"),
]
INTEGER_SUBCLASS_ORDINALS = [
    pytest.param(IntegerSubclass(0), id="subclass-equal-to-zero"),
    pytest.param(IntegerSubclass(2), id="subclass-equal-to-two"),
]
EARLIER_AT = FIRST_AT - timedelta(minutes=30)
SEQUENCER = Sequencer("55AED6")
NEWER_SEQUENCER = Sequencer("55AED7")
OLDER_SEQUENCER = Sequencer("55AED5")
SEQUENCER_WITH_LONGER_TEXT = Sequencer("0F0")
SEQUENCER_WITH_SHORTER_TEXT = Sequencer("FF")
CHECKSUM = ObjectChecksum(
    base64.b64encode(hashlib.sha256(b"inventory part-0").digest()).decode(),
    ChecksumType.FULL_OBJECT,
)
CHECKSUMMED_GENERATION = ObjectVersion(OBJECT_KEY, 1024, "etag-a", checksum=CHECKSUM)
OTHER_CHECKSUM = ObjectChecksum(
    base64.b64encode(hashlib.sha256(b"inventory part-1").digest()).decode(),
    ChecksumType.FULL_OBJECT,
)
CHECKSUMMED_GENERATION_WITH_ANOTHER_ETAG = ObjectVersion(
    OBJECT_KEY, 1024, "etag-z", checksum=CHECKSUM
)
ANOTHER_CHECKSUM_WITH_THE_SAME_ETAG = ObjectVersion(
    OBJECT_KEY, 1024, "etag-a", checksum=OTHER_CHECKSUM
)
VERSIONED_GENERATION_WITH_A_CHECKSUM = ObjectVersion(
    OBJECT_KEY, 1024, "etag-a", version_id="version-1", checksum=CHECKSUM
)
REPEATABLE_GENERATIONS = [
    pytest.param(FIRST_GENERATION, id="etag"),
    pytest.param(CHECKSUMMED_GENERATION, id="sha256"),
]
UNREPEATABLE_GENERATIONS = [
    pytest.param(VERSIONED_GENERATION, id="version-id"),
    pytest.param(VERSIONED_GENERATION_WITH_A_CHECKSUM, id="version-id-and-sha256"),
]
SAME_GENERATION_AS_THE_FIRST = [
    pytest.param(FIRST_GENERATION_REWRITTEN, id="another-size"),
    pytest.param(
        ObjectVersion(OBJECT_KEY, 1024, "etag-a", sequencer="55AED6"),
        id="a-sequencer",
    ),
    pytest.param(
        ObjectVersion(OBJECT_KEY, 1024, "etag-a", last_modified=FIRST_AT),
        id="a-last-modified",
    ),
    pytest.param(ObjectVersion(OBJECT_KEY, 1024, '"etag-a"'), id="a-quoted-etag"),
    pytest.param(
        ObjectVersion(OBJECT_KEY, 1024, "etag-a", version_id="null"),
        id="the-null-version-id",
    ),
    pytest.param(
        ObjectVersion(
            OBJECT_KEY, 2048, "etag-a", sequencer="55AED6", last_modified=SECOND_AT
        ),
        id="every-kind-of-metadata",
    ),
]
OTHER_GENERATION_THAN_THE_FIRST = [
    pytest.param(SECOND_GENERATION, id="another-etag"),
    pytest.param(VERSIONED_GENERATION, id="a-version-id"),
    pytest.param(CHECKSUMMED_GENERATION, id="a-checksum"),
    pytest.param(FIRST_GENERATION_OF_OTHER_KEY, id="another-key"),
    pytest.param(
        ObjectVersion(OBJECT_KEY_IN_OTHER_BUCKET, 1024, "etag-a"), id="another-bucket"
    ),
]
VARIANT_SIDES = [
    pytest.param(True, id="the-claim-has-the-variant"),
    pytest.param(False, id="the-receipt-has-the-variant"),
]
REWRITE_OUTCOMES = [
    pytest.param(
        SEQUENCER, None, NEWER_SEQUENCER, None, True, id="a-greater-sequencer"
    ),
    pytest.param(
        SEQUENCER, None, OLDER_SEQUENCER, None, False, id="a-lesser-sequencer"
    ),
    pytest.param(SEQUENCER, None, SEQUENCER, None, False, id="an-equal-sequencer"),
    pytest.param(
        SEQUENCER_WITH_LONGER_TEXT,
        None,
        SEQUENCER_WITH_SHORTER_TEXT,
        None,
        True,
        id="a-greater-sequencer-written-in-fewer-digits",
    ),
    pytest.param(
        SEQUENCER_WITH_SHORTER_TEXT,
        None,
        SEQUENCER_WITH_LONGER_TEXT,
        None,
        False,
        id="a-lesser-sequencer-written-in-more-digits",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        NEWER_SEQUENCER,
        EARLIER_AT,
        True,
        id="a-greater-sequencer-with-an-earlier-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        NEWER_SEQUENCER,
        FIRST_AT,
        True,
        id="a-greater-sequencer-with-the-same-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        SEQUENCER,
        SECOND_AT,
        False,
        id="an-equal-sequencer-with-a-later-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        OLDER_SEQUENCER,
        SECOND_AT,
        False,
        id="a-lesser-sequencer-with-a-later-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        None,
        NEWER_SEQUENCER,
        SECOND_AT,
        True,
        id="a-greater-sequencer-when-only-the-evidence-has-a-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        None,
        SEQUENCER,
        SECOND_AT,
        False,
        id="an-equal-sequencer-when-only-the-evidence-has-a-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        NEWER_SEQUENCER,
        None,
        True,
        id="a-greater-sequencer-when-only-the-receipt-has-a-last-modified",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        SEQUENCER,
        None,
        False,
        id="an-equal-sequencer-when-only-the-receipt-has-a-last-modified",
    ),
    pytest.param(
        None, FIRST_AT, None, SECOND_AT, True, id="a-strictly-later-last-modified"
    ),
    pytest.param(None, FIRST_AT, None, FIRST_AT, False, id="the-same-last-modified"),
    pytest.param(
        None, FIRST_AT, None, EARLIER_AT, False, id="an-earlier-last-modified"
    ),
    pytest.param(
        None,
        FIRST_AT,
        None,
        FIRST_AT + timedelta(microseconds=1),
        True,
        id="a-last-modified-later-by-a-microsecond",
    ),
    pytest.param(
        None,
        FIRST_AT,
        None,
        FIRST_AT.astimezone(NEW_YORK_WINTER),
        False,
        id="the-same-instant-in-another-offset",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        None,
        SECOND_AT,
        True,
        id="a-later-last-modified-when-only-the-receipt-has-a-sequencer",
    ),
    pytest.param(
        SEQUENCER,
        FIRST_AT,
        None,
        FIRST_AT,
        False,
        id="the-same-last-modified-when-only-the-receipt-has-a-sequencer",
    ),
    pytest.param(
        None,
        FIRST_AT,
        NEWER_SEQUENCER,
        SECOND_AT,
        True,
        id="a-later-last-modified-when-only-the-evidence-has-a-sequencer",
    ),
    pytest.param(
        None,
        FIRST_AT,
        NEWER_SEQUENCER,
        EARLIER_AT,
        False,
        id="an-earlier-last-modified-despite-a-sequencer-the-receipt-cannot-compare",
    ),
    pytest.param(
        SEQUENCER,
        None,
        None,
        SECOND_AT,
        False,
        id="a-receipt-with-only-a-sequencer-and-evidence-with-only-a-last-modified",
    ),
    pytest.param(
        None,
        FIRST_AT,
        NEWER_SEQUENCER,
        None,
        False,
        id="a-receipt-with-only-a-last-modified-and-evidence-with-only-a-sequencer",
    ),
    pytest.param(
        None,
        None,
        NEWER_SEQUENCER,
        None,
        False,
        id="a-receipt-with-neither-field-and-evidence-with-a-sequencer",
    ),
    pytest.param(
        None,
        None,
        None,
        SECOND_AT,
        False,
        id="a-receipt-with-neither-field-and-evidence-with-a-last-modified",
    ),
    pytest.param(
        None,
        None,
        NEWER_SEQUENCER,
        SECOND_AT,
        False,
        id="a-receipt-with-neither-field-and-evidence-with-both",
    ),
]
SEQUENCER_PRESENCES = [
    pytest.param(None, None, id="on-neither-side"),
    pytest.param(SEQUENCER, None, id="only-on-the-receipt"),
    pytest.param(None, NEWER_SEQUENCER, id="only-on-the-evidence"),
]
EVIDENCE_SEQUENCERS = [OLDER_SEQUENCER, SEQUENCER, NEWER_SEQUENCER]
EVIDENCE_MOMENTS = [EARLIER_AT, FIRST_AT, SECOND_AT]
EVIDENCE_OF_EVERY_SHAPE = [
    *(WriteEvidence(sequencer=sequencer) for sequencer in EVIDENCE_SEQUENCERS),
    *(WriteEvidence(last_modified=moment) for moment in EVIDENCE_MOMENTS),
    *(
        WriteEvidence(sequencer, moment)
        for sequencer in EVIDENCE_SEQUENCERS
        for moment in EVIDENCE_MOMENTS
    ),
]


def sequencer_of(number: int) -> Sequencer:
    return Sequencer(format(number, "x"))


SEQUENCERS = st.integers(min_value=0, max_value=16**SEQUENCER_WIDTH - 1).map(
    sequencer_of
)
OPTIONAL_MOMENTS = st.none() | AWARE_MOMENTS


def receipt_at_ordinal(write_ordinal: object) -> Receipt:
    build: Callable[..., Receipt] = Receipt

    return build(OBJECT_VERSION, ReceiptStatus.COMMITTED, write_ordinal=write_ordinal)


def claim_at_ordinal(status: ClaimStatus, write_ordinal: object) -> Claim:
    build: Callable[..., Claim] = Claim
    token = "token-1" if status is ClaimStatus.ACQUIRED else None

    return build(OBJECT_VERSION, status, token, write_ordinal=write_ordinal)


def written_receipt(
    version: ObjectVersion,
    sequencer: Sequencer | None = None,
    last_modified: datetime | None = None,
    status: ReceiptStatus = ReceiptStatus.COMMITTED,
) -> Receipt:
    return Receipt(version, status, sequencer=sequencer, last_modified=last_modified)


def populated_receipt(last_modified: datetime = FIRST_AT) -> Receipt:
    return Receipt(
        OBJECT_VERSION,
        ReceiptStatus.COMMITTED,
        PARTITION,
        "fingerprint-1",
        RecordCount.exact(100),
        INVENTORY,
        FIRST_AT,
        SEQUENCER,
        last_modified,
        2,
    )


ReceiptCarrier = Callable[[ObjectVersion, Receipt], Claim]
CarriedReceipt = Callable[[Claim], Receipt | None]


def finalized_claim_over(version: ObjectVersion, receipt: Receipt) -> Claim:
    return Claim.finalized(version, receipt)


def acquired_claim_over(version: ObjectVersion, receipt: Receipt) -> Claim:
    return Claim.acquired(version, "token-1", intended_receipt=receipt)


RECEIPT_CARRIERS = [
    pytest.param(
        finalized_claim_over, lambda claim: claim.final_receipt, id="final-receipt"
    ),
    pytest.param(
        acquired_claim_over,
        lambda claim: claim.intended_receipt,
        id="intended-receipt",
    ),
]
PopulatedClaim = Callable[[datetime], Claim]
POPULATED_CLAIMS = [
    pytest.param(
        lambda last_modified: Claim.acquired(
            OBJECT_VERSION,
            "token-1",
            intended_receipt=populated_receipt(last_modified),
            write_ordinal=2,
        ),
        id="acquired",
    ),
    pytest.param(
        lambda last_modified: Claim.finalized(
            OBJECT_VERSION, populated_receipt(last_modified)
        ),
        id="finalized",
    ),
]
WRITE_FIELDS_OF_VALUES = [
    pytest.param(
        Claim.acquired(OBJECT_VERSION, "token-1"), "write_ordinal", id="claim-ordinal"
    ),
    pytest.param(
        Claim.finalized(OBJECT_VERSION, final_receipt_of(OBJECT_VERSION)),
        "final_receipt",
        id="claim-final-receipt",
    ),
    pytest.param(populated_receipt(), "sequencer", id="receipt-sequencer"),
    pytest.param(populated_receipt(), "last_modified", id="receipt-last-modified"),
    pytest.param(populated_receipt(), "write_ordinal", id="receipt-ordinal"),
]


ReceiptChange = Callable[[Receipt], Receipt]
DIFFERING_RECEIPT_CHANGES: dict[str, ReceiptChange] = {
    "sequencer": lambda receipt: replace(receipt, sequencer=SEQUENCER),
    "last-modified": lambda receipt: replace(receipt, last_modified=FIRST_AT),
    "write-ordinal": lambda receipt: replace(receipt, write_ordinal=1),
}
SummaryChange = Callable[[RunSummary], RunSummary]
RecordChange = Callable[[RunRecord], RunRecord]
DIFFERING_SUMMARY_CHANGES: dict[str, SummaryChange] = {
    "scope": lambda summary: replace(summary, scope="all"),
    "applied": lambda summary: replace(summary, applied=False),
    "status": lambda summary: replace(summary, status="failed"),
    "succeeded": lambda summary: replace(summary, succeeded=7),
    "failed": lambda summary: replace(summary, failed=1),
    "outcomes": lambda summary: replace(summary, outcomes={"registered": 4}),
    "missing-outcomes": lambda summary: replace(summary, outcomes={}),
    "error": lambda summary: replace(summary, error=ERROR),
    "cause": lambda summary: replace(summary, cause=CAUSE),
}
DIFFERING_RECORD_CHANGES: dict[str, RecordChange] = {
    "run-id": lambda record: replace(record, run_id=OTHER_RUN_ID),
    "table": lambda record: replace(record, table=RATES),
    "started-at": lambda record: replace(record, started_at=SECOND_AT),
    "finished-at": lambda record: replace(record, finished_at=FOURTH_AT),
    "summary": lambda record: replace(
        record, summary=replace(record.summary, failed=1)
    ),
}


class TestWireValues:
    @pytest.mark.parametrize(("enum_type", "expected"), WIRE_VALUES)
    def test_members_serialise_to_their_stored_text(
        self, enum_type: type[StrEnum], expected: Mapping[str, str]
    ) -> None:
        assert {member.name: str(member) for member in enum_type} == expected


class TestInlineSnapshot:
    def test_reads_back_the_text_it_was_made_from(self) -> None:
        snapshot = InlineSnapshot.of(SNAPSHOT_TEXT)

        assert snapshot.snapshot == SNAPSHOT_TEXT

    def test_reads_back_text_outside_ascii(self) -> None:
        text = '{"Comment": "café ☃ 雪"}'

        assert InlineSnapshot.of(text).snapshot == text

    def test_reads_back_empty_text(self) -> None:
        assert InlineSnapshot.of("").snapshot == ""

    @given(st.text())
    def test_round_trips_any_text(self, text: str) -> None:
        assert InlineSnapshot.of(text).snapshot == text

    @given(st.text())
    def test_compresses_the_utf8_text_as_gzip(self, text: str) -> None:
        compressed = InlineSnapshot.of(text).compressed

        assert gzip.decompress(compressed).decode("utf-8") == text

    def test_reads_back_gzip_bytes_it_is_given(self) -> None:
        stored = gzip.compress(SNAPSHOT_TEXT.encode("utf-8"))

        assert InlineSnapshot(stored).snapshot == SNAPSHOT_TEXT

    def test_makes_repetitive_text_smaller(self) -> None:
        text = SNAPSHOT_TEXT * 1000

        assert len(InlineSnapshot.of(text).compressed) < len(text.encode("utf-8"))

    def test_compresses_the_same_text_to_identical_bytes_whatever_the_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(time, "time", lambda: 1_000_000_000.0)
        earlier = InlineSnapshot.of(SNAPSHOT_TEXT)
        monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
        later = InlineSnapshot.of(SNAPSHOT_TEXT)

        assert earlier.compressed == later.compressed
        assert earlier == later

    def test_snapshots_of_different_text_differ(self) -> None:
        assert InlineSnapshot.of("first") != InlineSnapshot.of("second")

    def test_rejects_empty_compressed_bytes(self) -> None:
        with pytest.raises(StateError):
            InlineSnapshot(b"")

    @pytest.mark.parametrize("compressed", CORRUPT_COMPRESSED_SNAPSHOTS)
    def test_rejects_compressed_bytes_that_do_not_hold_text(
        self, compressed: bytes
    ) -> None:
        with pytest.raises(CorruptSnapshot):
            InlineSnapshot(compressed)

    @given(st.integers(min_value=1, max_value=len(COMPRESSED_SNAPSHOT) - 1))
    def test_rejects_gzip_cut_short_wherever_it_ends(self, kept_bytes: int) -> None:
        with pytest.raises(CorruptSnapshot):
            InlineSnapshot(COMPRESSED_SNAPSHOT[:kept_bytes])

    @pytest.mark.parametrize("compressed", CORRUPT_COMPRESSED_CONFIDENTIAL_TEXTS)
    def test_never_repeats_the_payload_in_its_error(self, compressed: bytes) -> None:
        with pytest.raises(CorruptSnapshot) as corruption:
            InlineSnapshot(compressed)

        assert CONFIDENTIAL_TEXT not in str(corruption.value)

    @given(ARBITRARY_COMPRESSED_BYTES)
    def test_fails_with_nothing_but_a_snapshot_or_state_error_whatever_the_bytes(
        self, compressed: bytes
    ) -> None:
        with suppress(CorruptSnapshot, StateError):
            InlineSnapshot(compressed)


class TestArchivedSnapshot:
    def test_exposes_the_archive_uri(self) -> None:
        assert ArchivedSnapshot(ARCHIVE_URI).uri == ARCHIVE_URI

    @pytest.mark.parametrize(
        "uri",
        [
            "",
            " ",
            "http://example-lake/archive/change-1.json.gz",
            "example-lake/archive/change-1.json.gz",
            "s3://",
            "s3://example-lake",
            "s3://example-lake/",
            "s3:///archive/change-1.json.gz",
        ],
    )
    def test_rejects_anything_but_an_s3_uri_with_a_bucket_and_a_key(
        self, uri: str
    ) -> None:
        with pytest.raises(StateError):
            ArchivedSnapshot(uri)


class TestChangeRecord:
    def test_exposes_every_field(self) -> None:
        previous_snapshot = ArchivedSnapshot(ARCHIVE_URI)

        record = ChangeRecord(
            id="change-1",
            table=INVENTORY,
            status=ChangeStatus.APPLYING,
            changes=(APPLIED_COLUMN_ADDED, DOWNGRADED_TYPE_WIDENED),
            observed_fingerprint="fingerprint-1",
            sample_object=OBJECT_VERSION,
            previous_snapshot=previous_snapshot,
            created_at=FIRST_AT,
        )

        assert record.id == "change-1"
        assert record.table == INVENTORY
        assert record.status is ChangeStatus.APPLYING
        assert record.changes == (APPLIED_COLUMN_ADDED, DOWNGRADED_TYPE_WIDENED)
        assert record.observed_fingerprint == "fingerprint-1"
        assert record.sample_object == OBJECT_VERSION
        assert record.previous_snapshot == previous_snapshot
        assert record.created_at == FIRST_AT

    def test_keeps_what_was_requested_what_took_effect_and_why(self) -> None:
        record = change_record()

        applied, downgraded = record.changes

        assert applied.change == COLUMN_ADDED
        assert applied.requested is EvolutionAction.APPLY
        assert applied.effective is EvolutionAction.APPLY
        assert applied.reason is None
        assert downgraded.change == TYPE_WIDENED
        assert downgraded.requested is EvolutionAction.APPLY
        assert downgraded.effective is EvolutionAction.PROPOSE
        assert downgraded.reason == READER_UNSAFE_REASON

    def test_keeps_the_resolved_changes_in_the_order_given(self) -> None:
        record = change_record(changes=(DOWNGRADED_TYPE_WIDENED, APPLIED_COLUMN_ADDED))

        assert record.changes == (DOWNGRADED_TYPE_WIDENED, APPLIED_COLUMN_ADDED)

    @pytest.mark.parametrize("previous_snapshot", PREVIOUS_SNAPSHOTS)
    def test_keeps_the_previous_snapshot_in_any_form(
        self, previous_snapshot: SnapshotRef | None
    ) -> None:
        record = change_record(previous_snapshot=previous_snapshot)

        assert record.previous_snapshot == previous_snapshot

    @pytest.mark.parametrize("change_id", BLANK_TEXTS)
    def test_rejects_a_blank_id(self, change_id: str) -> None:
        with pytest.raises(StateError):
            change_record(change_id=change_id)

    @pytest.mark.parametrize("fingerprint", BLANK_TEXTS)
    def test_rejects_a_blank_observed_fingerprint(self, fingerprint: str) -> None:
        with pytest.raises(StateError):
            change_record(observed_fingerprint=fingerprint)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_creation_time(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            change_record(created_at=naive)

    def test_has_no_base_version_or_target_fingerprint_unless_given(self) -> None:
        record = change_record()

        assert record.base_version_id is None
        assert record.target_fingerprint is None

    def test_keeps_the_base_version_and_target_fingerprint_given(self) -> None:
        record = change_record_against("7", "target-fingerprint-1")

        assert record.base_version_id == "7"
        assert record.target_fingerprint == "target-fingerprint-1"

    def test_keeps_a_base_version_without_a_target_fingerprint(self) -> None:
        record = change_record_against("7", None)

        assert record.base_version_id == "7"
        assert record.target_fingerprint is None

    def test_keeps_a_target_fingerprint_without_a_base_version(self) -> None:
        record = change_record_against(None, "target-fingerprint-1")

        assert record.base_version_id is None
        assert record.target_fingerprint == "target-fingerprint-1"

    @pytest.mark.parametrize("base_version_id", BLANK_TEXTS)
    def test_rejects_a_blank_base_version(self, base_version_id: str) -> None:
        with pytest.raises(StateError):
            change_record_against(base_version_id, "target-fingerprint-1")

    @pytest.mark.parametrize("target_fingerprint", BLANK_TEXTS)
    def test_rejects_a_blank_target_fingerprint(self, target_fingerprint: str) -> None:
        with pytest.raises(StateError):
            change_record_against("7", target_fingerprint)

    @pytest.mark.parametrize(
        ("base_version_id", "target_fingerprint"),
        [
            pytest.param("8", "target-fingerprint-1", id="base-version"),
            pytest.param("7", "target-fingerprint-2", id="target-fingerprint"),
            pytest.param(None, "target-fingerprint-1", id="missing-base-version"),
            pytest.param("7", None, id="missing-target-fingerprint"),
        ],
    )
    def test_records_differing_in_either_field_are_not_equal(
        self, base_version_id: str | None, target_fingerprint: str | None
    ) -> None:
        record = change_record_against("7", "target-fingerprint-1")

        other = change_record_against(base_version_id, target_fingerprint)

        assert other != record

    def test_has_no_provenance_or_base_stamp_unless_given(self) -> None:
        record = change_record()

        assert record.provenance is None
        assert record.base_change_id is None
        assert record.base_fingerprint is None

    def test_positional_construction_without_the_stamp_fields_is_unaffected(
        self,
    ) -> None:
        record = ChangeRecord(
            "change-1",
            INVENTORY,
            ChangeStatus.APPLYING,
            RESOLVED_CHANGES,
            "fingerprint-1",
            OBJECT_VERSION,
            None,
            FIRST_AT,
            "7",
            "target-fingerprint-1",
        )

        assert record.provenance is None
        assert record.base_change_id is None
        assert record.base_fingerprint is None
        assert record.base_version_id == "7"
        assert record.target_fingerprint == "target-fingerprint-1"
        assert record == change_record_against("7", "target-fingerprint-1")

    def test_positional_construction_places_the_stamp_fields_after_the_target_fingerprint(
        self,
    ) -> None:
        record = ChangeRecord(
            "change-1",
            INVENTORY,
            ChangeStatus.APPLYING,
            RESOLVED_CHANGES,
            "fingerprint-1",
            OBJECT_VERSION,
            None,
            FIRST_AT,
            "7",
            "target-fingerprint-1",
            PROVENANCE,
            "change-0",
            "base-fingerprint-1",
        )

        assert record.base_version_id == "7"
        assert record.target_fingerprint == "target-fingerprint-1"
        assert record.provenance == PROVENANCE
        assert record.base_change_id == "change-0"
        assert record.base_fingerprint == "base-fingerprint-1"

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), STAMP_PRESENCES
    )
    def test_keeps_the_provenance_and_base_stamp_given(
        self,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        record = change_record_stamped(provenance, base_change_id, base_fingerprint)

        assert record.provenance == provenance
        assert record.base_change_id == base_change_id
        assert record.base_fingerprint == base_fingerprint

    def test_keeps_the_provenance_and_base_stamp_beside_the_base_version_and_target_fingerprint(
        self,
    ) -> None:
        record = replace(
            change_record_stamped(PROVENANCE, "change-0", "base-fingerprint-1"),
            base_version_id="7",
            target_fingerprint="target-fingerprint-1",
        )

        assert record.provenance == PROVENANCE
        assert record.base_change_id == "change-0"
        assert record.base_fingerprint == "base-fingerprint-1"
        assert record.base_version_id == "7"
        assert record.target_fingerprint == "target-fingerprint-1"

    @pytest.mark.parametrize("base_change_id", EVERY_BLANK_TEXT)
    def test_rejects_a_blank_base_change_id(self, base_change_id: str) -> None:
        with pytest.raises(StateError, match="base_change_id"):
            change_record_stamped(PROVENANCE, base_change_id, "base-fingerprint-1")

    @pytest.mark.parametrize("base_fingerprint", EVERY_BLANK_TEXT)
    def test_rejects_a_blank_base_fingerprint(self, base_fingerprint: str) -> None:
        with pytest.raises(StateError, match="base_fingerprint"):
            change_record_stamped(PROVENANCE, "change-0", base_fingerprint)

    def test_equal_stamps_make_records_equal_and_hash_alike(self) -> None:
        first = change_record_stamped(PROVENANCE, "change-0", "base-fingerprint-1")
        second = change_record_stamped(
            Provenance(TableMode.SHADOW, EventOrigin.RECONCILE, "run-1"),
            "change-0",
            "base-fingerprint-1",
        )

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), DIFFERING_STAMPS
    )
    def test_records_differing_in_any_stamp_field_are_not_equal(
        self,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        record = change_record_stamped(PROVENANCE, "change-0", "base-fingerprint-1")

        other = change_record_stamped(provenance, base_change_id, base_fingerprint)

        assert other != record
        assert len({other, record}) == 2


class TestChangeRecordWithStatus:
    @pytest.mark.parametrize("previous_snapshot", PREVIOUS_SNAPSHOTS)
    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_changes_only_the_status(
        self, status: ChangeStatus, previous_snapshot: SnapshotRef | None
    ) -> None:
        record = change_record(previous_snapshot=previous_snapshot)

        updated = record.with_status(status)

        assert updated == change_record(
            status=status, previous_snapshot=previous_snapshot
        )

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_keeps_the_resolved_changes(self, status: ChangeStatus) -> None:
        record = change_record(changes=(DOWNGRADED_TYPE_WIDENED, APPLIED_COLUMN_ADDED))

        updated = record.with_status(status)

        assert updated.changes == (DOWNGRADED_TYPE_WIDENED, APPLIED_COLUMN_ADDED)
        assert updated.changes[0].requested is EvolutionAction.APPLY
        assert updated.changes[0].effective is EvolutionAction.PROPOSE
        assert updated.changes[0].reason == READER_UNSAFE_REASON

    def test_leaves_the_original_record_unchanged(self) -> None:
        proposed = change_record(status=ChangeStatus.PROPOSED)

        applied = proposed.with_status(ChangeStatus.APPLIED)

        assert proposed.status is ChangeStatus.PROPOSED
        assert applied.status is ChangeStatus.APPLIED
        assert applied is not proposed

    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_keeps_the_base_version_and_target_fingerprint(
        self, status: ChangeStatus
    ) -> None:
        record = change_record_against("7", "target-fingerprint-1")

        updated = record.with_status(status)

        assert updated.base_version_id == "7"
        assert updated.target_fingerprint == "target-fingerprint-1"
        assert updated == change_record_against(
            "7", "target-fingerprint-1", status=status
        )

    @pytest.mark.parametrize(
        ("provenance", "base_change_id", "base_fingerprint"), STAMP_PRESENCES
    )
    @pytest.mark.parametrize("status", list(ChangeStatus))
    def test_keeps_the_provenance_and_base_stamp(
        self,
        status: ChangeStatus,
        provenance: Provenance | None,
        base_change_id: str | None,
        base_fingerprint: str | None,
    ) -> None:
        record = change_record_stamped(provenance, base_change_id, base_fingerprint)

        updated = record.with_status(status)

        assert updated.provenance == provenance
        assert updated.base_change_id == base_change_id
        assert updated.base_fingerprint == base_fingerprint
        assert updated == change_record_stamped(
            provenance, base_change_id, base_fingerprint, status=status
        )


class TestPartitionStateConstruction:
    def test_exposes_every_field(self) -> None:
        state = PartitionState(
            partition=PARTITION,
            status=PartitionStatus.EMPTY_CANDIDATE,
            location=PARTITION_LOCATION,
            empty_since=FIRST_AT,
            updated_at=SECOND_AT,
        )

        assert state.partition == PARTITION
        assert state.status is PartitionStatus.EMPTY_CANDIDATE
        assert state.location == PARTITION_LOCATION
        assert state.empty_since == FIRST_AT
        assert state.updated_at == SECOND_AT

    @pytest.mark.parametrize("status", STATUSES_WITHOUT_EMPTY_PERIOD)
    def test_accepts_statuses_other_than_empty_candidate_without_empty_since(
        self, status: PartitionStatus
    ) -> None:
        assert partition_state(status).empty_since is None

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_update_time(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            partition_state(updated_at=naive)

    def test_rejects_an_empty_candidate_without_empty_since(self) -> None:
        with pytest.raises(StateError):
            partition_state(PartitionStatus.EMPTY_CANDIDATE, empty_since=None)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_an_empty_candidate_with_a_naive_empty_since(
        self, naive: datetime
    ) -> None:
        with pytest.raises(StateError):
            partition_state(PartitionStatus.EMPTY_CANDIDATE, empty_since=naive)

    @pytest.mark.parametrize("status", STATUSES_WITHOUT_EMPTY_PERIOD)
    def test_rejects_empty_since_on_any_other_status(
        self, status: PartitionStatus
    ) -> None:
        with pytest.raises(StateError):
            partition_state(status, empty_since=FIRST_AT)


class TestPartitionStateTransitions:
    def test_registered_state_starts_registered_without_empty_since(self) -> None:
        state = PartitionState.registered(PARTITION, PARTITION_LOCATION, SECOND_AT)

        assert state.partition == PARTITION
        assert state.status is PartitionStatus.REGISTERED
        assert state.location == PARTITION_LOCATION
        assert state.empty_since is None
        assert state.updated_at == SECOND_AT

    @pytest.mark.parametrize("starting_status", list(PartitionStatus))
    @pytest.mark.parametrize(("transition", "target_status"), TRANSITIONS_TO_STATUS)
    def test_moves_to_the_target_status_and_stamps_the_time(
        self,
        transition: Transition,
        target_status: PartitionStatus,
        starting_status: PartitionStatus,
    ) -> None:
        moved = transition(partition_state_in(starting_status), SECOND_AT)

        assert moved.status is target_status
        assert moved.updated_at == SECOND_AT

    @pytest.mark.parametrize("starting_status", STATUSES_WITHOUT_EMPTY_PERIOD)
    def test_empty_candidate_starts_its_empty_period_at_the_given_time(
        self, starting_status: PartitionStatus
    ) -> None:
        moved = partition_state_in(starting_status).mark_empty_candidate(SECOND_AT)

        assert moved.empty_since == SECOND_AT

    def test_empty_candidate_keeps_the_original_empty_since(self) -> None:
        empty = partition_state(PartitionStatus.EMPTY_CANDIDATE, FIRST_AT, FIRST_AT)

        moved = empty.mark_empty_candidate(SECOND_AT)

        assert moved.status is PartitionStatus.EMPTY_CANDIDATE
        assert moved.empty_since == FIRST_AT
        assert moved.updated_at == SECOND_AT

    @pytest.mark.parametrize("starting_status", list(PartitionStatus))
    @pytest.mark.parametrize(
        "transition",
        [
            pytest.param(PartitionState.mark_registered, id="mark-registered"),
            pytest.param(PartitionState.mark_removed, id="mark-removed"),
        ],
    )
    def test_registered_and_removed_clear_empty_since(
        self, transition: Transition, starting_status: PartitionStatus
    ) -> None:
        moved = transition(partition_state_in(starting_status), SECOND_AT)

        assert moved.empty_since is None

    @pytest.mark.parametrize("starting_status", list(PartitionStatus))
    @pytest.mark.parametrize("transition", TRANSITIONS)
    def test_keeps_the_partition_and_location(
        self, transition: Transition, starting_status: PartitionStatus
    ) -> None:
        moved = transition(partition_state_in(starting_status), SECOND_AT)

        assert moved.partition == PARTITION
        assert moved.location == PARTITION_LOCATION

    @pytest.mark.parametrize("transition", TRANSITIONS)
    def test_returns_a_new_state_and_leaves_the_original_unchanged(
        self, transition: Transition
    ) -> None:
        original = partition_state(PartitionStatus.EMPTY_CANDIDATE, FIRST_AT, FIRST_AT)

        moved = transition(original, SECOND_AT)

        assert moved != original
        assert original == partition_state(
            PartitionStatus.EMPTY_CANDIDATE, FIRST_AT, FIRST_AT
        )

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    @pytest.mark.parametrize("transition", TRANSITIONS)
    def test_rejects_a_naive_time(
        self, transition: Transition, naive: datetime
    ) -> None:
        with pytest.raises(StateError):
            transition(partition_state(), naive)


class TestPartitionStateLifecycle:
    def test_stays_empty_since_the_first_empty_mark_until_registered_again(
        self,
    ) -> None:
        registered = PartitionState.registered(PARTITION, PARTITION_LOCATION, FIRST_AT)

        first_empty = registered.mark_empty_candidate(SECOND_AT)
        still_empty = first_empty.mark_empty_candidate(THIRD_AT)
        registered_again = still_empty.mark_registered(FOURTH_AT)

        assert first_empty.empty_since == SECOND_AT
        assert still_empty.empty_since == SECOND_AT
        assert still_empty.updated_at == THIRD_AT
        assert registered_again.status is PartitionStatus.REGISTERED
        assert registered_again.empty_since is None
        assert registered_again.updated_at == FOURTH_AT

    def test_an_empty_candidate_that_is_removed_forgets_when_it_became_empty(
        self,
    ) -> None:
        registered = PartitionState.registered(PARTITION, PARTITION_LOCATION, FIRST_AT)
        still_empty = registered.mark_empty_candidate(SECOND_AT).mark_empty_candidate(
            THIRD_AT
        )

        removed = still_empty.mark_removed(FOURTH_AT)

        assert removed.status is PartitionStatus.REMOVED
        assert removed.empty_since is None
        assert removed.updated_at == FOURTH_AT

    def test_a_registered_partition_that_empties_again_starts_a_new_empty_period(
        self,
    ) -> None:
        registered = PartitionState.registered(PARTITION, PARTITION_LOCATION, FIRST_AT)
        registered_again = registered.mark_empty_candidate(SECOND_AT).mark_registered(
            THIRD_AT
        )

        empty_again = registered_again.mark_empty_candidate(FOURTH_AT)

        assert empty_again.empty_since == FOURTH_AT


class TestReceiptStatus:
    @pytest.mark.parametrize(
        ("status", "is_final"),
        [
            (ReceiptStatus.PROCESSING, False),
            (ReceiptStatus.PUBLISHING, False),
            (ReceiptStatus.COMMITTED, True),
            (ReceiptStatus.QUARANTINED, True),
            (ReceiptStatus.REJECTED, True),
            (ReceiptStatus.IGNORED, True),
            (ReceiptStatus.SUPERSEDED, True),
            (ReceiptStatus.REMOVED, True),
        ],
    )
    def test_is_final_once_the_object_has_an_outcome(
        self, status: ReceiptStatus, is_final: bool
    ) -> None:
        assert status.is_final is is_final

    def test_the_final_statuses_are_exactly_the_outcomes_an_object_can_have(
        self,
    ) -> None:
        final = {status.value for status in ReceiptStatus if status.is_final}

        assert final == {
            "committed",
            "quarantined",
            "rejected",
            "ignored",
            "superseded",
            "removed",
        }


class TestClaim:
    def test_acquired_claim_carries_its_token_and_has_nothing_pending(self) -> None:
        claim = Claim.acquired(OBJECT_VERSION, "token-1")

        assert claim.version == OBJECT_VERSION
        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.token == "token-1"
        assert claim.pending == ()
        assert claim.is_acquired
        assert not claim.has_pending

    def test_acquired_claim_keeps_pending_envelopes_in_order(self) -> None:
        first = envelope("event-1")
        second = envelope("event-2")

        claim = Claim.acquired(OBJECT_VERSION, "token-1", pending=(first, second))

        assert claim.pending == (first, second)
        assert claim.has_pending

    @pytest.mark.parametrize(
        ("claim", "status"),
        [
            pytest.param(Claim.busy(OBJECT_VERSION), ClaimStatus.BUSY, id="busy"),
            pytest.param(
                Claim.finalized(OBJECT_VERSION), ClaimStatus.FINALIZED, id="finalized"
            ),
        ],
    )
    def test_claim_that_is_not_acquired_has_no_token_and_nothing_pending(
        self, claim: Claim, status: ClaimStatus
    ) -> None:
        assert claim.version == OBJECT_VERSION
        assert claim.status is status
        assert claim.token is None
        assert claim.pending == ()
        assert not claim.is_acquired
        assert not claim.has_pending

    def test_token_and_pending_default_to_none_and_empty(self) -> None:
        assert Claim(OBJECT_VERSION, ClaimStatus.BUSY) == Claim.busy(OBJECT_VERSION)
        assert Claim(OBJECT_VERSION, ClaimStatus.ACQUIRED, "token-1") == (
            Claim.acquired(OBJECT_VERSION, "token-1")
        )

    @pytest.mark.parametrize("token", [None, *BLANK_TEXTS])
    def test_rejects_an_acquired_claim_without_a_usable_token(
        self, token: str | None
    ) -> None:
        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, ClaimStatus.ACQUIRED, token)

    def test_acquired_factory_rejects_a_blank_token(self) -> None:
        with pytest.raises(StateError):
            Claim.acquired(OBJECT_VERSION, " ")

    @pytest.mark.parametrize("token", ["token-1", ""])
    @pytest.mark.parametrize("status", UNACQUIRED_CLAIM_STATUSES)
    def test_rejects_a_token_on_a_claim_that_is_not_acquired(
        self, status: ClaimStatus, token: str
    ) -> None:
        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, status, token)

    @pytest.mark.parametrize("status", UNACQUIRED_CLAIM_STATUSES)
    def test_rejects_pending_envelopes_on_a_claim_that_is_not_acquired(
        self, status: ClaimStatus
    ) -> None:
        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, status, pending=(envelope(),))

    @pytest.mark.parametrize(
        "claim",
        [
            pytest.param(Claim.acquired(OBJECT_VERSION, "token-1"), id="acquired"),
            pytest.param(Claim.busy(OBJECT_VERSION), id="busy"),
            pytest.param(Claim.finalized(OBJECT_VERSION), id="finalized"),
        ],
    )
    def test_carries_no_intended_receipt_by_default(self, claim: Claim) -> None:
        assert claim.intended_receipt is None

    def test_acquired_claim_carries_its_intended_receipt(self) -> None:
        intended = final_receipt_of(OBJECT_VERSION)

        claim = Claim.acquired(OBJECT_VERSION, "token-1", intended_receipt=intended)

        assert claim.intended_receipt == intended
        assert claim.is_acquired
        assert claim.pending == ()

    def test_acquired_claim_carries_pending_envelopes_and_an_intended_receipt_together(
        self,
    ) -> None:
        pending = (envelope("event-1"), envelope("event-2"))
        intended = final_receipt_of(OBJECT_VERSION)

        claim = Claim.acquired(
            OBJECT_VERSION, "token-1", pending=pending, intended_receipt=intended
        )

        assert claim.pending == pending
        assert claim.intended_receipt == intended

    def test_acquired_factory_takes_the_intended_receipt_after_the_pending_envelopes(
        self,
    ) -> None:
        pending = (envelope(),)
        intended = final_receipt_of(OBJECT_VERSION)

        claim = Claim.acquired(OBJECT_VERSION, "token-1", pending, intended)

        assert claim.pending == pending
        assert claim.intended_receipt == intended

    @pytest.mark.parametrize("status", FINAL_RECEIPT_STATUSES)
    def test_acquired_claim_carries_an_intended_receipt_of_any_final_status(
        self, status: ReceiptStatus
    ) -> None:
        intended = final_receipt_of(OBJECT_VERSION, status)

        claim = Claim.acquired(OBJECT_VERSION, "token-1", intended_receipt=intended)

        assert claim.intended_receipt == intended

    @pytest.mark.parametrize("intended_version", VERSIONS_OF_THE_FIRST_GENERATION)
    def test_acquired_claim_carries_an_intended_receipt_of_its_own_generation(
        self, intended_version: ObjectVersion
    ) -> None:
        intended = final_receipt_of(intended_version)

        claim = Claim.acquired(FIRST_GENERATION, "token-1", intended_receipt=intended)

        assert claim.intended_receipt == intended

    @pytest.mark.parametrize("intended_version", VERSIONS_UNLIKE_THE_FIRST_GENERATION)
    def test_rejects_an_intended_receipt_of_another_generation(
        self, intended_version: ObjectVersion
    ) -> None:
        intended = final_receipt_of(intended_version)

        with pytest.raises(StateError):
            Claim.acquired(FIRST_GENERATION, "token-1", intended_receipt=intended)

    @pytest.mark.parametrize("status", UNACQUIRED_CLAIM_STATUSES)
    def test_rejects_an_intended_receipt_on_a_claim_that_is_not_acquired(
        self, status: ClaimStatus
    ) -> None:
        intended = final_receipt_of(OBJECT_VERSION)

        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, status, intended_receipt=intended)


class TestClaimWriteOrdinal:
    @pytest.mark.parametrize(
        "claim",
        [
            pytest.param(Claim.acquired(OBJECT_VERSION, "token-1"), id="acquired"),
            pytest.param(Claim.busy(OBJECT_VERSION), id="busy"),
            pytest.param(Claim.finalized(OBJECT_VERSION), id="finalized"),
        ],
    )
    def test_is_zero_by_default(self, claim: Claim) -> None:
        assert claim.write_ordinal == 0

    def test_is_declared_after_the_intended_receipt_so_positional_callers_are_unaffected(
        self,
    ) -> None:
        assert [field.name for field in fields(Claim)] == [
            "version",
            "status",
            "token",
            "pending",
            "intended_receipt",
            "write_ordinal",
            "final_receipt",
        ]

    @pytest.mark.parametrize("write_ordinal", [0, 1, 2, 10])
    def test_acquired_claim_carries_the_stored_ordinal(
        self, write_ordinal: int
    ) -> None:
        claim = Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=write_ordinal)

        assert claim.write_ordinal == write_ordinal
        assert claim.is_acquired

    @given(write_ordinal=st.integers(min_value=0))
    def test_acquired_claim_carries_any_whole_ordinal_of_at_least_zero(
        self, write_ordinal: int
    ) -> None:
        claim = Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=write_ordinal)

        assert claim.write_ordinal == write_ordinal

    def test_acquired_factory_takes_the_write_ordinal_after_the_intended_receipt(
        self,
    ) -> None:
        pending = (envelope(),)
        intended = final_receipt_of(OBJECT_VERSION)

        claim = Claim.acquired(OBJECT_VERSION, "token-1", pending, intended, 3)

        assert claim.pending == pending
        assert claim.intended_receipt == intended
        assert claim.write_ordinal == 3

    def test_acquired_claim_carries_its_ordinal_with_pending_envelopes_and_an_intended_receipt(
        self,
    ) -> None:
        pending = (envelope("event-1"), envelope("event-2"))
        intended = final_receipt_of(OBJECT_VERSION)

        claim = Claim.acquired(
            OBJECT_VERSION,
            "token-1",
            pending=pending,
            intended_receipt=intended,
            write_ordinal=2,
        )

        assert claim.pending == pending
        assert claim.intended_receipt == intended
        assert claim.write_ordinal == 2

    def test_claims_of_different_ordinals_are_not_equal(self) -> None:
        first_write = Claim.acquired(OBJECT_VERSION, "token-1")
        rewrite = Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=1)

        assert first_write != rewrite

    @pytest.mark.parametrize("status", UNACQUIRED_CLAIM_STATUSES)
    def test_a_claim_that_is_not_acquired_accepts_a_zero_ordinal(
        self, status: ClaimStatus
    ) -> None:
        claim = Claim(OBJECT_VERSION, status, write_ordinal=0)

        assert claim == Claim(OBJECT_VERSION, status)

    @pytest.mark.parametrize("write_ordinal", [1, 2, 10])
    @pytest.mark.parametrize("status", UNACQUIRED_CLAIM_STATUSES)
    def test_rejects_a_non_zero_ordinal_on_a_claim_that_is_not_acquired(
        self, status: ClaimStatus, write_ordinal: int
    ) -> None:
        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, status, write_ordinal=write_ordinal)

    @pytest.mark.parametrize("write_ordinal", NEGATIVE_COUNTS)
    @pytest.mark.parametrize("status", list(ClaimStatus))
    def test_rejects_a_negative_ordinal(
        self, status: ClaimStatus, write_ordinal: int
    ) -> None:
        with pytest.raises(StateError):
            claim_at_ordinal(status, write_ordinal)

    @pytest.mark.parametrize("write_ordinal", BOOLEAN_COUNTS)
    @pytest.mark.parametrize("status", list(ClaimStatus))
    def test_rejects_a_boolean_ordinal(
        self, status: ClaimStatus, write_ordinal: bool
    ) -> None:
        with pytest.raises(StateError):
            claim_at_ordinal(status, write_ordinal)

    @pytest.mark.parametrize("write_ordinal", NON_INTEGER_ORDINALS)
    @pytest.mark.parametrize("status", list(ClaimStatus))
    def test_rejects_an_ordinal_that_is_not_an_integer(
        self, status: ClaimStatus, write_ordinal: object
    ) -> None:
        with pytest.raises(StateError):
            claim_at_ordinal(status, write_ordinal)

    @pytest.mark.parametrize("write_ordinal", INTEGER_SUBCLASS_ORDINALS)
    @pytest.mark.parametrize("status", list(ClaimStatus))
    def test_rejects_an_ordinal_that_is_a_subclass_of_integer(
        self, status: ClaimStatus, write_ordinal: IntegerSubclass
    ) -> None:
        with pytest.raises(StateError):
            claim_at_ordinal(status, write_ordinal)

    def test_acquired_factory_rejects_an_invalid_ordinal(self) -> None:
        with pytest.raises(StateError):
            Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=-1)

    @pytest.mark.parametrize("status", list(ClaimStatus))
    def test_rejects_an_ordinal_without_comparing_it(self, status: ClaimStatus) -> None:
        with pytest.raises(StateError):
            claim_at_ordinal(status, OrdinalThatMustNotBeCompared())

    def test_rejects_replacing_the_ordinal_of_an_acquired_claim_with_a_negative_one(
        self,
    ) -> None:
        claim = Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=2)

        with pytest.raises(StateError):
            replace(claim, write_ordinal=-1)

    def test_a_finalized_claim_keeps_the_ordinal_on_its_final_receipt_and_not_on_itself(
        self,
    ) -> None:
        final = replace(final_receipt_of(OBJECT_VERSION), write_ordinal=2)
        claim = Claim.finalized(OBJECT_VERSION, final)

        with pytest.raises(StateError):
            replace(claim, write_ordinal=final.write_ordinal)

    @pytest.mark.parametrize(
        ("claim_ordinal", "intended_ordinal"), [(0, 2), (2, 0), (3, 1), (1, 3)]
    )
    def test_an_acquired_claim_does_not_check_its_ordinal_against_its_intended_receipt(
        self, claim_ordinal: int, intended_ordinal: int
    ) -> None:
        intended = replace(
            final_receipt_of(OBJECT_VERSION), write_ordinal=intended_ordinal
        )

        claim = Claim.acquired(
            OBJECT_VERSION,
            "token-1",
            intended_receipt=intended,
            write_ordinal=claim_ordinal,
        )

        assert claim.write_ordinal == claim_ordinal
        assert claim.intended_receipt is intended


class TestClaimFinalReceipt:
    @pytest.mark.parametrize(
        "claim",
        [
            pytest.param(Claim.acquired(OBJECT_VERSION, "token-1"), id="acquired"),
            pytest.param(Claim.busy(OBJECT_VERSION), id="busy"),
            pytest.param(Claim.finalized(OBJECT_VERSION), id="finalized"),
        ],
    )
    def test_is_none_by_default(self, claim: Claim) -> None:
        assert claim.final_receipt is None

    def test_is_the_last_field_so_positional_callers_are_unaffected(self) -> None:
        assert [field.name for field in fields(Claim)][-1] == "final_receipt"

    def test_finalized_claim_carries_its_final_receipt(self) -> None:
        final = final_receipt_of(OBJECT_VERSION)

        claim = Claim.finalized(OBJECT_VERSION, final)

        assert claim.final_receipt == final
        assert claim.status is ClaimStatus.FINALIZED

    def test_finalized_factory_accepts_the_final_receipt_by_keyword(self) -> None:
        final = final_receipt_of(OBJECT_VERSION)

        claim = Claim.finalized(OBJECT_VERSION, final_receipt=final)

        assert claim == Claim.finalized(OBJECT_VERSION, final)

    def test_finalized_factory_keeps_working_without_a_final_receipt(self) -> None:
        claim = Claim.finalized(OBJECT_VERSION)

        assert claim == Claim(OBJECT_VERSION, ClaimStatus.FINALIZED)
        assert claim.final_receipt is None

    @pytest.mark.parametrize("status", FINAL_RECEIPT_STATUSES)
    def test_finalized_claim_carries_a_final_receipt_of_any_final_status(
        self, status: ReceiptStatus
    ) -> None:
        final = final_receipt_of(OBJECT_VERSION, status)

        claim = Claim.finalized(OBJECT_VERSION, final)

        assert claim.final_receipt == final

    @pytest.mark.parametrize("final_version", VERSIONS_OF_THE_FIRST_GENERATION)
    def test_finalized_claim_carries_a_final_receipt_of_its_own_generation(
        self, final_version: ObjectVersion
    ) -> None:
        final = final_receipt_of(final_version)

        claim = Claim.finalized(FIRST_GENERATION, final)

        assert claim.final_receipt == final

    @pytest.mark.parametrize("final_version", VERSIONS_UNLIKE_THE_FIRST_GENERATION)
    def test_rejects_a_final_receipt_of_another_generation(
        self, final_version: ObjectVersion
    ) -> None:
        final = final_receipt_of(final_version)

        with pytest.raises(StateError):
            Claim.finalized(FIRST_GENERATION, final)

    def test_finalized_claim_keeps_the_write_evidence_and_ordinal_of_its_final_receipt(
        self,
    ) -> None:
        final = Receipt(
            OBJECT_VERSION,
            ReceiptStatus.COMMITTED,
            sequencer=SEQUENCER,
            last_modified=FIRST_AT,
            write_ordinal=2,
        )

        claim = Claim.finalized(OBJECT_VERSION, final)

        assert claim.final_receipt == final
        assert claim.write_ordinal == 0

    def test_finalized_claim_with_a_final_receipt_has_no_token_pending_or_intended_receipt(
        self,
    ) -> None:
        claim = Claim.finalized(OBJECT_VERSION, final_receipt_of(OBJECT_VERSION))

        assert claim.token is None
        assert claim.pending == ()
        assert claim.intended_receipt is None
        assert not claim.is_acquired

    def test_rejects_a_final_receipt_on_an_acquired_claim(self) -> None:
        final = final_receipt_of(OBJECT_VERSION)

        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, ClaimStatus.ACQUIRED, "token-1", final_receipt=final)

    def test_rejects_a_final_receipt_on_a_busy_claim(self) -> None:
        final = final_receipt_of(OBJECT_VERSION)

        with pytest.raises(StateError):
            Claim(OBJECT_VERSION, ClaimStatus.BUSY, final_receipt=final)

    def test_claims_with_different_final_receipts_are_not_equal(self) -> None:
        committed = Claim.finalized(OBJECT_VERSION, final_receipt_of(OBJECT_VERSION))
        removed = Claim.finalized(
            OBJECT_VERSION, final_receipt_of(OBJECT_VERSION, ReceiptStatus.REMOVED)
        )

        assert committed != removed
        assert committed != Claim.finalized(OBJECT_VERSION)


class TestClaimReceiptVersion:
    @pytest.mark.parametrize(("carry", "carried"), RECEIPT_CARRIERS)
    @pytest.mark.parametrize("is_variant_claimed", VARIANT_SIDES)
    @pytest.mark.parametrize("variant", SAME_GENERATION_AS_THE_FIRST)
    def test_accepts_a_receipt_of_the_same_generation_whatever_else_its_version_carries(
        self,
        carry: ReceiptCarrier,
        carried: CarriedReceipt,
        is_variant_claimed: bool,
        variant: ObjectVersion,
    ) -> None:
        claimed, written = (
            (variant, FIRST_GENERATION)
            if is_variant_claimed
            else (FIRST_GENERATION, variant)
        )
        receipt = final_receipt_of(written)

        claim = carry(claimed, receipt)

        assert carried(claim) is receipt

    @pytest.mark.parametrize(("carry", "_carried"), RECEIPT_CARRIERS)
    @pytest.mark.parametrize("is_variant_claimed", VARIANT_SIDES)
    @pytest.mark.parametrize("variant", OTHER_GENERATION_THAN_THE_FIRST)
    def test_rejects_a_receipt_of_another_generation_from_either_side(
        self,
        carry: ReceiptCarrier,
        _carried: CarriedReceipt,
        is_variant_claimed: bool,
        variant: ObjectVersion,
    ) -> None:
        claimed, written = (
            (variant, FIRST_GENERATION)
            if is_variant_claimed
            else (FIRST_GENERATION, variant)
        )

        with pytest.raises(StateError):
            carry(claimed, final_receipt_of(written))

    @pytest.mark.parametrize(("carry", "carried"), RECEIPT_CARRIERS)
    def test_a_checksummed_generation_is_decided_by_its_checksum_and_not_its_etag(
        self, carry: ReceiptCarrier, carried: CarriedReceipt
    ) -> None:
        receipt = final_receipt_of(CHECKSUMMED_GENERATION_WITH_ANOTHER_ETAG)

        claim = carry(CHECKSUMMED_GENERATION, receipt)

        assert carried(claim) is receipt

    @pytest.mark.parametrize(("carry", "_carried"), RECEIPT_CARRIERS)
    def test_rejects_a_receipt_of_another_checksum_with_the_same_etag(
        self, carry: ReceiptCarrier, _carried: CarriedReceipt
    ) -> None:
        receipt = final_receipt_of(ANOTHER_CHECKSUM_WITH_THE_SAME_ETAG)

        with pytest.raises(StateError):
            carry(CHECKSUMMED_GENERATION, receipt)

    @pytest.mark.parametrize(("carry", "carried"), RECEIPT_CARRIERS)
    @pytest.mark.parametrize("write_ordinal", [0, 1, 2])
    def test_a_carried_receipt_does_not_move_the_ordinal_of_the_claim(
        self, carry: ReceiptCarrier, carried: CarriedReceipt, write_ordinal: int
    ) -> None:
        receipt = replace(final_receipt_of(OBJECT_VERSION), write_ordinal=write_ordinal)

        claim = carry(OBJECT_VERSION, receipt)

        assert claim.write_ordinal == 0
        assert carried(claim) is receipt


class TestClaimValueSemantics:
    @pytest.mark.parametrize("build", POPULATED_CLAIMS)
    def test_claims_built_apart_from_the_same_values_are_equal_and_hash_alike(
        self, build: PopulatedClaim
    ) -> None:
        first = build(FIRST_AT)
        second = build(FIRST_AT)

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    @pytest.mark.parametrize("build", POPULATED_CLAIMS)
    def test_claims_carrying_one_instant_in_any_offset_are_equal_and_hash_alike(
        self, build: PopulatedClaim, zone: timezone
    ) -> None:
        in_utc = build(FIRST_AT)
        in_zone = build(FIRST_AT.astimezone(zone))

        assert in_zone == in_utc
        assert hash(in_zone) == hash(in_utc)

    @pytest.mark.parametrize("build", POPULATED_CLAIMS)
    def test_claims_carrying_different_instants_are_not_equal(
        self, build: PopulatedClaim
    ) -> None:
        assert build(FIRST_AT) != build(SECOND_AT)

    @pytest.mark.parametrize(("carry", "_carried"), RECEIPT_CARRIERS)
    @pytest.mark.parametrize(
        "change",
        DIFFERING_RECEIPT_CHANGES.values(),
        ids=DIFFERING_RECEIPT_CHANGES.keys(),
    )
    def test_claims_carrying_receipts_that_differ_in_a_write_field_are_not_equal(
        self, carry: ReceiptCarrier, _carried: CarriedReceipt, change: ReceiptChange
    ) -> None:
        receipt = final_receipt_of(OBJECT_VERSION)

        assert carry(OBJECT_VERSION, receipt) != carry(OBJECT_VERSION, change(receipt))

    def test_acquired_claims_of_different_ordinals_are_different_set_members(
        self,
    ) -> None:
        claims = {
            Claim.acquired(OBJECT_VERSION, "token-1", write_ordinal=write_ordinal)
            for write_ordinal in (0, 1, 2, 2)
        }

        assert len(claims) == 3

    def test_claims_on_one_generation_are_equal_whatever_else_its_version_carries(
        self,
    ) -> None:
        first = Claim.finalized(FIRST_GENERATION, final_receipt_of(FIRST_GENERATION))
        rewritten = Claim.finalized(
            FIRST_GENERATION_REWRITTEN, final_receipt_of(FIRST_GENERATION_REWRITTEN)
        )

        assert first == rewritten
        assert hash(first) == hash(rewritten)

    @pytest.mark.parametrize(("instance", "field_name"), WRITE_FIELDS_OF_VALUES)
    def test_the_write_fields_cannot_be_modified(
        self, instance: object, field_name: str
    ) -> None:
        with pytest.raises(FrozenInstanceError):
            setattr(instance, field_name, None)


class TestReceiptWriteFields:
    def test_default_to_no_sequencer_no_last_modified_and_ordinal_zero(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED)

        assert receipt.sequencer is None
        assert receipt.last_modified is None
        assert receipt.write_ordinal == 0

    def test_exposes_the_sequencer_the_last_modified_and_the_write_ordinal(
        self,
    ) -> None:
        receipt = Receipt(
            OBJECT_VERSION,
            ReceiptStatus.COMMITTED,
            sequencer=SEQUENCER,
            last_modified=FIRST_AT,
            write_ordinal=2,
        )

        assert receipt.sequencer == SEQUENCER
        assert receipt.last_modified == FIRST_AT
        assert receipt.write_ordinal == 2

    def test_are_the_last_fields_so_positional_callers_are_unaffected(self) -> None:
        assert [field.name for field in fields(Receipt)] == [
            "version",
            "status",
            "partition",
            "fingerprint",
            "record_count",
            "table",
            "completed_at",
            "sequencer",
            "last_modified",
            "write_ordinal",
        ]

    def test_a_receipt_without_them_equals_one_with_the_defaults_spelled_out(
        self,
    ) -> None:
        plain = Receipt(
            OBJECT_VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            "fingerprint-1",
            RecordCount.exact(100),
            INVENTORY,
            FIRST_AT,
        )

        spelled_out = Receipt(
            OBJECT_VERSION,
            ReceiptStatus.COMMITTED,
            PARTITION,
            "fingerprint-1",
            RecordCount.exact(100),
            INVENTORY,
            FIRST_AT,
            sequencer=None,
            last_modified=None,
            write_ordinal=0,
        )

        assert plain == spelled_out
        assert hash(plain) == hash(spelled_out)

    @pytest.mark.parametrize(
        "change",
        DIFFERING_RECEIPT_CHANGES.values(),
        ids=DIFFERING_RECEIPT_CHANGES.keys(),
    )
    def test_receipts_differing_in_one_of_them_are_not_equal(
        self, change: ReceiptChange
    ) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED)

        other = change(receipt)

        assert other != receipt

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_normalises_an_aware_last_modified_in_any_offset_to_utc(
        self, zone: timezone
    ) -> None:
        receipt = written_receipt(
            OBJECT_VERSION, last_modified=FIRST_AT.astimezone(zone)
        )

        assert receipt.last_modified == FIRST_AT
        assert receipt.last_modified is not None
        assert receipt.last_modified.tzinfo is UTC

    @given(moment=AWARE_MOMENTS)
    def test_normalises_any_aware_last_modified_to_the_same_instant_in_utc(
        self, moment: datetime
    ) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=moment)

        assert receipt.last_modified == moment
        assert receipt.last_modified is not None
        assert receipt.last_modified.tzinfo is UTC

    @pytest.mark.parametrize("moment", EXTREME_UTC_TIMESTAMPS)
    def test_accepts_the_extreme_last_modified_times_that_utc_can_express(
        self, moment: datetime
    ) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=moment)

        assert receipt.last_modified == moment

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_last_modified(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            written_receipt(OBJECT_VERSION, last_modified=naive)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_replacing_the_last_modified_with_a_naive_time(
        self, naive: datetime
    ) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=FIRST_AT)

        with pytest.raises(StateError):
            replace(receipt, last_modified=naive)

    @pytest.mark.parametrize("moment", UNNORMALISABLE_TIMESTAMPS)
    def test_rejects_a_last_modified_that_cannot_be_expressed_in_utc(
        self, moment: datetime
    ) -> None:
        with pytest.raises(StateError):
            written_receipt(OBJECT_VERSION, last_modified=moment)

    @pytest.mark.parametrize(("moment", "expected"), EDGE_OF_UTC_TIMESTAMPS)
    def test_accepts_a_last_modified_that_lands_exactly_on_the_edge_of_utc(
        self, moment: datetime, expected: datetime
    ) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=moment)

        assert receipt.last_modified == expected
        assert receipt.last_modified is not None
        assert receipt.last_modified.tzinfo is UTC

    @pytest.mark.parametrize("moment", JUST_PAST_UTC_TIMESTAMPS)
    def test_rejects_a_last_modified_that_lands_just_past_the_edge_of_utc(
        self, moment: datetime
    ) -> None:
        with pytest.raises(StateError):
            written_receipt(OBJECT_VERSION, last_modified=moment)

    @pytest.mark.parametrize("moment", UNNORMALISABLE_TIMESTAMPS)
    def test_rejects_replacing_the_last_modified_with_a_time_utc_cannot_express(
        self, moment: datetime
    ) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=FIRST_AT)

        with pytest.raises(StateError):
            replace(receipt, last_modified=moment)

    def test_a_repeated_local_hour_keeps_both_instants_apart_in_utc(self) -> None:
        first_pass = fall_back_local_time(30, is_repeat=False)
        second_pass = fall_back_local_time(30, is_repeat=True)

        first = written_receipt(OBJECT_VERSION, last_modified=first_pass)
        second = written_receipt(OBJECT_VERSION, last_modified=second_pass)

        assert first.last_modified == datetime(2025, 11, 2, 5, 30, tzinfo=UTC)
        assert second.last_modified == datetime(2025, 11, 2, 6, 30, tzinfo=UTC)

    def test_a_zone_that_is_utc_under_another_name_is_normalised_to_utc(self) -> None:
        moment = datetime(2026, 10, 27, 19, 5, tzinfo=ZoneInfo("UTC"))

        receipt = written_receipt(OBJECT_VERSION, last_modified=moment)

        assert receipt.last_modified == FIRST_AT
        assert receipt.last_modified is not None
        assert receipt.last_modified.tzinfo is UTC

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_receipts_of_one_instant_in_any_offset_are_equal_and_hash_alike(
        self, zone: timezone
    ) -> None:
        in_utc = populated_receipt(FIRST_AT)
        in_zone = populated_receipt(FIRST_AT.astimezone(zone))

        assert in_zone == in_utc
        assert hash(in_zone) == hash(in_utc)
        assert len({in_zone, in_utc}) == 1

    def test_keeps_the_offset_of_the_completion_time_while_normalising_the_last_modified(
        self,
    ) -> None:
        moment = FIRST_AT.astimezone(NEW_YORK_WINTER)

        receipt = Receipt(
            OBJECT_VERSION,
            ReceiptStatus.COMMITTED,
            completed_at=moment,
            last_modified=moment,
        )

        assert receipt.completed_at is not None
        assert receipt.completed_at.utcoffset() == NEW_YORK_WINTER.utcoffset(None)
        assert receipt.last_modified is not None
        assert receipt.last_modified.tzinfo is UTC

    @pytest.mark.parametrize("write_ordinal", [0, 1, 2, 10])
    def test_keeps_the_ordinal_it_is_given(self, write_ordinal: int) -> None:
        receipt = Receipt(
            OBJECT_VERSION, ReceiptStatus.COMMITTED, write_ordinal=write_ordinal
        )

        assert receipt.write_ordinal == write_ordinal

    @given(write_ordinal=st.integers(min_value=0))
    def test_keeps_any_whole_ordinal_of_at_least_zero(self, write_ordinal: int) -> None:
        receipt = Receipt(
            OBJECT_VERSION, ReceiptStatus.COMMITTED, write_ordinal=write_ordinal
        )

        assert receipt.write_ordinal == write_ordinal

    @pytest.mark.parametrize("write_ordinal", NEGATIVE_COUNTS)
    def test_rejects_a_negative_ordinal(self, write_ordinal: int) -> None:
        with pytest.raises(StateError):
            receipt_at_ordinal(write_ordinal)

    @pytest.mark.parametrize("write_ordinal", BOOLEAN_COUNTS)
    def test_rejects_a_boolean_ordinal(self, write_ordinal: bool) -> None:
        with pytest.raises(StateError):
            receipt_at_ordinal(write_ordinal)

    @pytest.mark.parametrize("write_ordinal", NON_INTEGER_ORDINALS)
    def test_rejects_an_ordinal_that_is_not_an_integer(
        self, write_ordinal: object
    ) -> None:
        with pytest.raises(StateError):
            receipt_at_ordinal(write_ordinal)

    @pytest.mark.parametrize("write_ordinal", INTEGER_SUBCLASS_ORDINALS)
    def test_rejects_an_ordinal_that_is_a_subclass_of_integer(
        self, write_ordinal: IntegerSubclass
    ) -> None:
        with pytest.raises(StateError):
            receipt_at_ordinal(write_ordinal)

    def test_rejects_replacing_the_ordinal_with_a_negative_one(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED)

        with pytest.raises(StateError):
            replace(receipt, write_ordinal=-1)

    def test_rejects_an_ordinal_without_comparing_it(self) -> None:
        with pytest.raises(StateError):
            receipt_at_ordinal(OrdinalThatMustNotBeCompared())


class TestReceiptEvidence:
    def test_is_none_when_the_receipt_has_neither_a_sequencer_nor_a_last_modified(
        self,
    ) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED)

        assert receipt.evidence is None

    def test_is_the_sequencer_alone_when_there_is_no_last_modified(self) -> None:
        receipt = written_receipt(OBJECT_VERSION, SEQUENCER)

        assert receipt.evidence == WriteEvidence(sequencer=SEQUENCER)

    def test_is_the_last_modified_alone_when_there_is_no_sequencer(self) -> None:
        receipt = written_receipt(OBJECT_VERSION, last_modified=FIRST_AT)

        assert receipt.evidence == WriteEvidence(last_modified=FIRST_AT)

    def test_is_the_sequencer_and_the_last_modified_when_both_are_set(self) -> None:
        receipt = written_receipt(OBJECT_VERSION, SEQUENCER, FIRST_AT)

        assert receipt.evidence == WriteEvidence(SEQUENCER, FIRST_AT)

    @pytest.mark.parametrize("zone", ZONES, ids=ZONE_IDS)
    def test_carries_the_last_modified_as_a_utc_instant(self, zone: timezone) -> None:
        receipt = written_receipt(
            OBJECT_VERSION, last_modified=FIRST_AT.astimezone(zone)
        )

        assert receipt.evidence == WriteEvidence(last_modified=FIRST_AT)

    @pytest.mark.parametrize(
        "version", [*REPEATABLE_GENERATIONS, *UNREPEATABLE_GENERATIONS]
    )
    @pytest.mark.parametrize("status", FINAL_RECEIPT_STATUSES)
    def test_is_shown_for_every_generation_and_final_status(
        self, version: ObjectVersion, status: ReceiptStatus
    ) -> None:
        receipt = written_receipt(version, SEQUENCER, FIRST_AT, status)

        assert receipt.evidence == WriteEvidence(SEQUENCER, FIRST_AT)

    def test_ignores_the_write_ordinal_and_every_other_field(self) -> None:
        receipt = populated_receipt()
        rewritten = replace(receipt, write_ordinal=7, completed_at=SECOND_AT)

        assert rewritten.evidence == receipt.evidence


class TestReceiptIsRewrittenBy:
    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    @given(
        receipt_sequencer=st.none() | st.sampled_from(EVIDENCE_SEQUENCERS),
        receipt_modified=st.none() | st.sampled_from(EVIDENCE_MOMENTS),
        evidence=st.sampled_from(EVIDENCE_OF_EVERY_SHAPE),
    )
    def test_is_exactly_the_evidence_describing_a_newer_write_than_the_receipt(
        self,
        version: ObjectVersion,
        receipt_sequencer: Sequencer | None,
        receipt_modified: datetime | None,
        evidence: WriteEvidence,
    ) -> None:
        receipt = written_receipt(version, receipt_sequencer, receipt_modified)

        assert receipt.is_rewritten_by(evidence) is (
            receipt.evidence is not None
            and evidence.describes_a_newer_write_than(receipt.evidence)
        )

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    @pytest.mark.parametrize(
        (
            "receipt_sequencer",
            "receipt_modified",
            "evidence_sequencer",
            "evidence_modified",
            "is_rewritten",
        ),
        REWRITE_OUTCOMES,
    )
    def test_is_decided_by_the_sequencers_and_otherwise_by_the_last_modified_times(
        self,
        version: ObjectVersion,
        receipt_sequencer: Sequencer | None,
        receipt_modified: datetime | None,
        evidence_sequencer: Sequencer | None,
        evidence_modified: datetime | None,
        is_rewritten: bool,
    ) -> None:
        receipt = written_receipt(version, receipt_sequencer, receipt_modified)
        evidence = WriteEvidence(evidence_sequencer, evidence_modified)

        assert receipt.is_rewritten_by(evidence) is is_rewritten

    @pytest.mark.parametrize("version", UNREPEATABLE_GENERATIONS)
    @pytest.mark.parametrize(
        (
            "receipt_sequencer",
            "receipt_modified",
            "evidence_sequencer",
            "evidence_modified",
            "_is_rewritten",
        ),
        REWRITE_OUTCOMES,
    )
    def test_never_rewrites_a_generation_that_cannot_repeat(
        self,
        version: ObjectVersion,
        receipt_sequencer: Sequencer | None,
        receipt_modified: datetime | None,
        evidence_sequencer: Sequencer | None,
        evidence_modified: datetime | None,
        _is_rewritten: bool,
    ) -> None:
        receipt = written_receipt(version, receipt_sequencer, receipt_modified)
        evidence = WriteEvidence(evidence_sequencer, evidence_modified)

        assert not receipt.is_rewritten_by(evidence)

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    @given(
        sequencer=SEQUENCERS,
        receipt_modified=OPTIONAL_MOMENTS,
        evidence_modified=OPTIONAL_MOMENTS,
    )
    def test_equal_sequencers_never_fall_through_to_the_last_modified_times(
        self,
        version: ObjectVersion,
        sequencer: Sequencer,
        receipt_modified: datetime | None,
        evidence_modified: datetime | None,
    ) -> None:
        receipt = written_receipt(version, sequencer, receipt_modified)
        evidence = WriteEvidence(sequencer, evidence_modified)

        assert not receipt.is_rewritten_by(evidence)

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    def test_sequencers_written_with_other_padding_and_case_are_equal(
        self, version: ObjectVersion
    ) -> None:
        receipt = written_receipt(version, Sequencer("0055aed6"), FIRST_AT)
        evidence = WriteEvidence(Sequencer("55AED6"), SECOND_AT)

        assert not receipt.is_rewritten_by(evidence)

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    def test_a_repeated_local_hour_is_ordered_by_instant_not_by_wall_clock(
        self, version: ObjectVersion
    ) -> None:
        first_pass = fall_back_local_time(30, is_repeat=False)
        second_pass = fall_back_local_time(30, is_repeat=True)
        receipt = written_receipt(version, last_modified=first_pass)

        assert receipt.is_rewritten_by(WriteEvidence(last_modified=second_pass))
        assert not written_receipt(version, last_modified=second_pass).is_rewritten_by(
            WriteEvidence(last_modified=first_pass)
        )

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    @given(
        receipt_sequencer=SEQUENCERS,
        evidence_sequencer=SEQUENCERS,
        receipt_modified=OPTIONAL_MOMENTS,
        evidence_modified=OPTIONAL_MOMENTS,
    )
    def test_two_sequencers_decide_whatever_the_last_modified_times_say(
        self,
        version: ObjectVersion,
        receipt_sequencer: Sequencer,
        evidence_sequencer: Sequencer,
        receipt_modified: datetime | None,
        evidence_modified: datetime | None,
    ) -> None:
        receipt = written_receipt(version, receipt_sequencer, receipt_modified)
        evidence = WriteEvidence(evidence_sequencer, evidence_modified)

        assert receipt.is_rewritten_by(evidence) is (
            evidence_sequencer > receipt_sequencer
        )

    @pytest.mark.parametrize("version", REPEATABLE_GENERATIONS)
    @pytest.mark.parametrize(
        ("receipt_sequencer", "evidence_sequencer"), SEQUENCER_PRESENCES
    )
    @given(receipt_modified=AWARE_MOMENTS, evidence_modified=AWARE_MOMENTS)
    def test_without_a_sequencer_on_both_sides_a_strictly_later_last_modified_decides(
        self,
        version: ObjectVersion,
        receipt_sequencer: Sequencer | None,
        evidence_sequencer: Sequencer | None,
        receipt_modified: datetime,
        evidence_modified: datetime,
    ) -> None:
        receipt = written_receipt(version, receipt_sequencer, receipt_modified)
        evidence = WriteEvidence(evidence_sequencer, evidence_modified)

        assert receipt.is_rewritten_by(evidence) is (
            evidence_modified > receipt_modified
        )

    @pytest.mark.parametrize("status", FINAL_RECEIPT_STATUSES)
    def test_is_decided_alike_for_every_final_status(
        self, status: ReceiptStatus
    ) -> None:
        receipt = written_receipt(FIRST_GENERATION, SEQUENCER, status=status)

        assert receipt.is_rewritten_by(WriteEvidence(NEWER_SEQUENCER))
        assert not receipt.is_rewritten_by(WriteEvidence(OLDER_SEQUENCER))


class TestReceipt:
    def test_exposes_every_field(self) -> None:
        receipt = Receipt(
            version=OBJECT_VERSION,
            status=ReceiptStatus.COMMITTED,
            partition=PARTITION,
            fingerprint="fingerprint-1",
            record_count=RecordCount.exact(100),
            table=INVENTORY,
            completed_at=FIRST_AT,
        )

        assert receipt.version == OBJECT_VERSION
        assert receipt.status is ReceiptStatus.COMMITTED
        assert receipt.partition == PARTITION
        assert receipt.fingerprint == "fingerprint-1"
        assert receipt.record_count == RecordCount.exact(100)
        assert receipt.table == INVENTORY
        assert receipt.completed_at == FIRST_AT

    def test_partition_fingerprint_and_record_count_default_to_none(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.IGNORED)

        assert receipt.partition is None
        assert receipt.fingerprint is None
        assert receipt.record_count is None

    def test_table_and_completion_time_default_to_none(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.IGNORED)

        assert receipt.table is None
        assert receipt.completed_at is None

    def test_accepts_a_table_without_a_partition(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.REJECTED, table=INVENTORY)

        assert receipt.table == INVENTORY
        assert receipt.partition is None

    def test_accepts_a_partition_without_a_table(self) -> None:
        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED, PARTITION)

        assert receipt.partition == PARTITION
        assert receipt.table is None

    def test_accepts_a_partition_of_the_same_table(self) -> None:
        receipt = Receipt(
            OBJECT_VERSION, ReceiptStatus.COMMITTED, PARTITION, table=INVENTORY
        )

        assert receipt.partition == PARTITION
        assert receipt.table == INVENTORY

    def test_rejects_a_partition_of_another_table(self) -> None:
        with pytest.raises(StateError):
            Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED, PARTITION, table=RATES)

    def test_accepts_an_aware_completion_time_in_any_offset(self) -> None:
        moment = FIRST_AT.astimezone(NEW_YORK_WINTER)

        receipt = Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED, completed_at=moment)

        assert receipt.completed_at == FIRST_AT

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_completion_time(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            Receipt(OBJECT_VERSION, ReceiptStatus.COMMITTED, completed_at=naive)

    @pytest.mark.parametrize("status", FINAL_RECEIPT_STATUSES)
    def test_accepts_every_final_status(self, status: ReceiptStatus) -> None:
        assert Receipt(OBJECT_VERSION, status).status is status

    @pytest.mark.parametrize("status", IN_FLIGHT_RECEIPT_STATUSES)
    def test_rejects_a_status_that_is_not_final(self, status: ReceiptStatus) -> None:
        with pytest.raises(StateError):
            Receipt(OBJECT_VERSION, status)


class TestObjectReceipts:
    def test_holds_nothing_by_default(self) -> None:
        object_receipts = ObjectReceipts()

        assert object_receipts.final == ()
        assert object_receipts.in_flight == ()

    def test_exposes_final_receipts_and_in_flight_versions(self) -> None:
        receipt = final_receipt_of(FIRST_GENERATION)

        object_receipts = ObjectReceipts(
            final=(receipt,), in_flight=(SECOND_GENERATION,)
        )

        assert object_receipts.final == (receipt,)
        assert object_receipts.in_flight == (SECOND_GENERATION,)

    def test_keeps_final_receipts_in_generation_order(self) -> None:
        first = final_receipt_of(FIRST_GENERATION)
        second = final_receipt_of(SECOND_GENERATION, ReceiptStatus.QUARANTINED)
        third = final_receipt_of(THIRD_GENERATION, ReceiptStatus.REJECTED)

        object_receipts = ObjectReceipts(final=(third, first, second))

        assert object_receipts.final == (first, second, third)

    def test_keeps_in_flight_versions_in_generation_order(self) -> None:
        object_receipts = ObjectReceipts(
            in_flight=(THIRD_GENERATION, FIRST_GENERATION, SECOND_GENERATION)
        )

        assert object_receipts.in_flight == (
            FIRST_GENERATION,
            SECOND_GENERATION,
            THIRD_GENERATION,
        )

    def test_orders_generations_by_generation_not_by_etag(self) -> None:
        object_receipts = ObjectReceipts(
            final=(
                final_receipt_of(VERSIONED_GENERATION),
                final_receipt_of(SECOND_GENERATION),
            ),
            in_flight=(OTHER_VERSIONED_GENERATION, THIRD_GENERATION),
        )

        assert object_receipts.final == (
            final_receipt_of(SECOND_GENERATION),
            final_receipt_of(VERSIONED_GENERATION),
        )
        assert object_receipts.in_flight == (
            THIRD_GENERATION,
            OTHER_VERSIONED_GENERATION,
        )

    def test_equals_object_receipts_supplied_in_another_order(self) -> None:
        in_order = ObjectReceipts(
            final=(
                final_receipt_of(FIRST_GENERATION),
                final_receipt_of(SECOND_GENERATION),
            ),
            in_flight=(THIRD_GENERATION, FOURTH_GENERATION),
        )

        supplied_reversed = ObjectReceipts(
            final=(
                final_receipt_of(SECOND_GENERATION),
                final_receipt_of(FIRST_GENERATION),
            ),
            in_flight=(FOURTH_GENERATION, THIRD_GENERATION),
        )

        assert supplied_reversed == in_order

    @given(
        shuffled=st.permutations(GENERATIONS_IN_ORDER),
        final_count=st.integers(min_value=0, max_value=len(GENERATIONS_IN_ORDER)),
    )
    def test_reports_each_tuple_in_generation_order_whatever_the_supplied_order(
        self, shuffled: list[ObjectVersion], final_count: int
    ) -> None:
        final_versions = shuffled[:final_count]
        in_flight_versions = shuffled[final_count:]

        object_receipts = ObjectReceipts(
            final=tuple(final_receipt_of(version) for version in final_versions),
            in_flight=tuple(in_flight_versions),
        )

        assert object_receipts.final == tuple(
            final_receipt_of(version)
            for version in GENERATIONS_IN_ORDER
            if version in final_versions
        )
        assert object_receipts.in_flight == tuple(
            version for version in GENERATIONS_IN_ORDER if version in in_flight_versions
        )

    def test_differs_when_a_generation_is_final_instead_of_in_flight(self) -> None:
        final = ObjectReceipts(final=(final_receipt_of(FIRST_GENERATION),))
        in_flight = ObjectReceipts(in_flight=(FIRST_GENERATION,))

        assert final != in_flight

    def test_accepts_final_and_in_flight_generations_of_one_object(self) -> None:
        object_receipts = ObjectReceipts(
            final=(final_receipt_of(FIRST_GENERATION),),
            in_flight=(SECOND_GENERATION, THIRD_GENERATION),
        )

        assert len(object_receipts.final) == 1
        assert len(object_receipts.in_flight) == 2

    @pytest.mark.parametrize(("final", "in_flight"), MIXED_OBJECT_KEYS)
    def test_rejects_versions_of_more_than_one_object_key(
        self, final: tuple[Receipt, ...], in_flight: tuple[ObjectVersion, ...]
    ) -> None:
        with pytest.raises(StateError):
            ObjectReceipts(final=final, in_flight=in_flight)

    @pytest.mark.parametrize(("final", "in_flight"), REPEATED_GENERATIONS)
    def test_rejects_a_generation_that_appears_more_than_once(
        self, final: tuple[Receipt, ...], in_flight: tuple[ObjectVersion, ...]
    ) -> None:
        with pytest.raises(StateError):
            ObjectReceipts(final=final, in_flight=in_flight)


class TestRunKind:
    def test_is_read_back_from_its_stored_text(self) -> None:
        assert RunKind("reconcile") is RunKind.RECONCILE

    @pytest.mark.parametrize("text", ["", "Reconcile", "plan"])
    def test_rejects_text_that_names_no_kind(self, text: str) -> None:
        with pytest.raises(ValueError):
            RunKind(text)


class TestRunSummary:
    def test_exposes_every_field(self) -> None:
        summary = RunSummary(
            scope="all",
            applied=False,
            status="failed",
            succeeded=4,
            failed=2,
            outcomes=OUTCOMES,
            error=ERROR,
            cause=CAUSE,
        )

        assert summary.scope == "all"
        assert summary.applied is False
        assert summary.status == "failed"
        assert summary.succeeded == 4
        assert summary.failed == 2
        assert dict(summary.outcomes) == OUTCOMES
        assert summary.error == ERROR
        assert summary.cause == CAUSE

    def test_has_no_outcomes_error_or_cause_unless_given(self) -> None:
        summary = RunSummary(
            scope="recent", applied=True, status="succeeded", succeeded=6, failed=0
        )

        assert dict(summary.outcomes) == {}
        assert summary.error is None
        assert summary.cause is None

    def test_outcomes_are_unaffected_by_later_changes_to_the_mapping_given(
        self,
    ) -> None:
        outcomes = {"registered": 3}
        summary = run_summary(outcomes=outcomes)

        outcomes["registered"] = 99
        outcomes["removed"] = 1

        assert dict(summary.outcomes) == {"registered": 3}

    @pytest.mark.parametrize("outcomes", [None, OUTCOMES])
    def test_outcomes_are_read_only(self, outcomes: Mapping[str, int] | None) -> None:
        summary = run_summary(outcomes=outcomes)

        assert not isinstance(summary.outcomes, MutableMapping)

    @given(outcomes=st.dictionaries(OUTCOME_NAMES, st.integers(min_value=0)))
    def test_keeps_any_named_non_negative_outcome_counts(
        self, outcomes: dict[str, int]
    ) -> None:
        summary = run_summary(outcomes=outcomes)

        assert dict(summary.outcomes) == outcomes

    @given(succeeded=st.integers(min_value=0), failed=st.integers(min_value=0))
    def test_keeps_any_non_negative_counts(self, succeeded: int, failed: int) -> None:
        summary = run_summary(succeeded=succeeded, failed=failed)

        assert summary.succeeded == succeeded
        assert summary.failed == failed

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_scope(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(scope=blank)

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_status(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(status=blank)

    @pytest.mark.parametrize("count", NEGATIVE_COUNTS)
    def test_rejects_a_negative_succeeded_count(self, count: int) -> None:
        with pytest.raises(StateError):
            run_summary(succeeded=count)

    @pytest.mark.parametrize("count", NEGATIVE_COUNTS)
    def test_rejects_a_negative_failed_count(self, count: int) -> None:
        with pytest.raises(StateError):
            run_summary(failed=count)

    @pytest.mark.parametrize("flag", BOOLEAN_COUNTS)
    def test_rejects_a_boolean_succeeded_count(self, flag: bool) -> None:
        with pytest.raises(StateError):
            run_summary(succeeded=flag)

    @pytest.mark.parametrize("flag", BOOLEAN_COUNTS)
    def test_rejects_a_boolean_failed_count(self, flag: bool) -> None:
        with pytest.raises(StateError):
            run_summary(failed=flag)

    def test_accepts_zero_counts(self) -> None:
        summary = run_summary(succeeded=0, failed=0)

        assert summary.succeeded == 0
        assert summary.failed == 0

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_outcome_name(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(outcomes={blank: 1})

    @pytest.mark.parametrize("count", NEGATIVE_COUNTS)
    def test_rejects_a_negative_outcome_count(self, count: int) -> None:
        with pytest.raises(StateError):
            run_summary(outcomes={"registered": count})

    @pytest.mark.parametrize("flag", BOOLEAN_COUNTS)
    def test_rejects_a_boolean_outcome_count(self, flag: bool) -> None:
        with pytest.raises(StateError):
            run_summary(outcomes={"registered": flag})

    def test_accepts_a_zero_outcome_count(self) -> None:
        summary = run_summary(outcomes={"registered": 0})

        assert dict(summary.outcomes) == {"registered": 0}

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_error(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(error=blank)

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_cause(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(cause=blank)

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_cause_next_to_an_error(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_summary(error=ERROR, cause=blank)

    def test_accepts_an_error_without_a_cause(self) -> None:
        summary = run_summary(error=ERROR)

        assert summary.error == ERROR
        assert summary.cause is None

    def test_accepts_a_cause_without_an_error(self) -> None:
        summary = run_summary(cause=CAUSE)

        assert summary.error is None
        assert summary.cause == CAUSE

    def test_equal_summaries_are_equal_and_hash_alike(self) -> None:
        first = run_summary(outcomes={"registered": 3, "removed": 2}, error=ERROR)
        second = run_summary(outcomes={"removed": 2, "registered": 3}, error=ERROR)

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    @given(outcomes=st.dictionaries(OUTCOME_NAMES, st.integers(min_value=0)))
    def test_summaries_equal_whatever_the_order_of_their_outcomes_hash_alike(
        self, outcomes: dict[str, int]
    ) -> None:
        first = run_summary(outcomes=outcomes)
        second = run_summary(outcomes=dict(reversed(outcomes.items())))

        assert first == second
        assert hash(first) == hash(second)

    @pytest.mark.parametrize(
        "change",
        DIFFERING_SUMMARY_CHANGES.values(),
        ids=DIFFERING_SUMMARY_CHANGES.keys(),
    )
    def test_summaries_differing_in_any_field_are_not_equal(
        self, change: SummaryChange
    ) -> None:
        other = change(SUMMARY)

        assert other != SUMMARY


class TestRunRecord:
    def test_exposes_every_field(self) -> None:
        record = RunRecord(
            run_id=RUN_ID,
            kind=RunKind.RECONCILE,
            table=INVENTORY,
            started_at=FIRST_AT,
            finished_at=SECOND_AT,
            summary=SUMMARY,
        )

        assert record.run_id == RUN_ID
        assert record.kind is RunKind.RECONCILE
        assert record.table == INVENTORY
        assert record.started_at == FIRST_AT
        assert record.finished_at == SECOND_AT
        assert record.summary == SUMMARY

    @pytest.mark.parametrize("blank", BLANK_TEXTS)
    def test_rejects_a_blank_run_id(self, blank: str) -> None:
        with pytest.raises(StateError):
            run_record(run_id=blank)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_start_time(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            run_record(started_at=naive)

    @pytest.mark.parametrize("naive", NAIVE_TIMESTAMPS)
    def test_rejects_a_naive_finish_time(self, naive: datetime) -> None:
        with pytest.raises(StateError):
            run_record(finished_at=naive)

    def test_accepts_aware_times_in_any_offset(self) -> None:
        record = run_record(
            started_at=FIRST_AT.astimezone(NEW_YORK_WINTER),
            finished_at=THIRD_AT.astimezone(UTC_PLUS_FIVE),
        )

        assert record.started_at == FIRST_AT
        assert record.finished_at == THIRD_AT

    def test_accepts_a_run_that_finishes_the_instant_it_starts(self) -> None:
        record = run_record(started_at=FIRST_AT, finished_at=FIRST_AT)

        assert record.finished_at == record.started_at

    def test_rejects_a_run_that_finishes_before_it_starts(self) -> None:
        with pytest.raises(StateError):
            run_record(started_at=SECOND_AT, finished_at=FIRST_AT)

    def test_accepts_the_same_instant_written_in_another_offset(self) -> None:
        record = run_record(
            started_at=FIRST_AT, finished_at=FIRST_AT.astimezone(NEW_YORK_WINTER)
        )

        assert record.finished_at == record.started_at

    def test_compares_instants_rather_than_clock_readings(self) -> None:
        earlier_instant_later_clock = (FIRST_AT - timedelta(minutes=1)).astimezone(
            UTC_PLUS_FIVE
        )

        with pytest.raises(StateError):
            run_record(started_at=FIRST_AT, finished_at=earlier_instant_later_clock)

    def test_accepts_a_run_finishing_in_the_repeated_hour_when_its_clock_reads_earlier(
        self,
    ) -> None:
        first_pass = fall_back_local_time(50, is_repeat=False)
        second_pass = fall_back_local_time(10, is_repeat=True)

        record = run_record(started_at=first_pass, finished_at=second_pass)

        run_time = record.finished_at.astimezone(UTC) - record.started_at.astimezone(
            UTC
        )
        assert run_time == timedelta(minutes=20)

    def test_rejects_a_run_starting_in_the_repeated_hour_and_finishing_in_its_first_pass(
        self,
    ) -> None:
        first_pass = fall_back_local_time(50, is_repeat=False)
        second_pass = fall_back_local_time(10, is_repeat=True)

        with pytest.raises(StateError):
            run_record(started_at=second_pass, finished_at=first_pass)

    @given(duration=RUN_DURATIONS, zone=RUN_ZONES)
    def test_accepts_any_run_finishing_at_or_after_its_start(
        self, duration: timedelta, zone: timezone
    ) -> None:
        finished_at = FIRST_AT + duration

        record = run_record(
            started_at=FIRST_AT, finished_at=finished_at.astimezone(zone)
        )

        assert record.finished_at == finished_at

    @given(duration=NEGATIVE_RUN_DURATIONS, zone=RUN_ZONES)
    def test_rejects_any_run_finishing_before_its_start(
        self, duration: timedelta, zone: timezone
    ) -> None:
        finished_at = (FIRST_AT + duration).astimezone(zone)

        with pytest.raises(StateError):
            run_record(started_at=FIRST_AT, finished_at=finished_at)

    def test_equal_records_are_equal_and_hash_alike(self) -> None:
        first = run_record(summary=run_summary(outcomes={"registered": 3}))
        second = run_record(summary=run_summary(outcomes={"registered": 3}))

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    def test_records_equal_across_offsets_of_the_same_instants(self) -> None:
        utc_record = run_record()
        new_york_record = run_record(
            started_at=FIRST_AT.astimezone(NEW_YORK_WINTER),
            finished_at=THIRD_AT.astimezone(NEW_YORK_WINTER),
        )

        assert new_york_record == utc_record
        assert hash(new_york_record) == hash(utc_record)

    @pytest.mark.parametrize(
        "change",
        DIFFERING_RECORD_CHANGES.values(),
        ids=DIFFERING_RECORD_CHANGES.keys(),
    )
    def test_records_differing_in_any_field_are_not_equal(
        self, change: RecordChange
    ) -> None:
        other = change(run_record())

        assert other != run_record()


class TestValueSemantics:
    @pytest.mark.parametrize(("instance", "field_name"), IMMUTABLE_FIELDS)
    def test_cannot_be_modified(self, instance: object, field_name: str) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(instance, field_name, None)

    @pytest.mark.parametrize(("instance", "_field_name"), IMMUTABLE_FIELDS)
    def test_carries_no_instance_dictionary(
        self, instance: object, _field_name: str
    ) -> None:
        assert not hasattr(instance, "__dict__")
