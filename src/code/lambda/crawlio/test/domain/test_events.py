import base64
import hashlib
import json
import re
from collections.abc import (
    Callable,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
)
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import IntEnum
from fractions import Fraction
from inspect import Parameter, signature
from itertools import batched, permutations, product
from typing import get_args

import pytest
from crawlio.application.event_delivery import Provenance as DeliveredProvenance
from crawlio.config.document import ChangeKindName
from crawlio.domain.contract import TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EnvelopeFactory,
    EventError,
    EventOrigin,
    EventType,
    LayoutViolation,
    ObjectRejected,
    PartitionAvailable,
    PartitionEmptyCandidate,
    PartitionRemoved,
    Provenance,
    QuarantineReason,
    RegisteredObject,
    RejectionReason,
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import ArrayType, PrimitiveType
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
from hypothesis import given
from hypothesis import strategies as st

BUCKET = "example-lake"
DATA_KEY = "lake/inventory/year=2026/month=10/part-0.parquet"
SECOND_KEY = "lake/inventory/year=2026/month=10/part-1.parquet"
THIRD_KEY = "lake/inventory/year=2026/month=10/part-2.parquet"
RATES_KEY = "lake/rates/year=2026/month=10/part-0.parquet"
DATA_URI = "s3://example-lake/lake/inventory/year=2026/month=10/part-0.parquet"
LOCATION_URI = "s3://example-lake/lake/inventory/year=2026/month=10/"
VERSION_ID = "3sL4kqtJlcpXroDTDmJ.Ee6g8Zq"
OTHER_VERSION_ID = "9xT2mWqPzLrNvB8cYdFhJ.Ka7Ue"
SHA256_TEXT = base64.b64encode(
    hashlib.sha256(b"example-lake inventory part-0.parquet").digest()
).decode()
OTHER_SHA256_TEXT = base64.b64encode(
    hashlib.sha256(b"example-lake inventory part-1.parquet").digest()
).decode()
SHA256_CHECKSUM = ObjectChecksum(SHA256_TEXT, ChecksumType.FULL_OBJECT)
OTHER_SHA256_CHECKSUM = ObjectChecksum(OTHER_SHA256_TEXT, ChecksumType.FULL_OBJECT)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{SHA256_TEXT}-3", ChecksumType.COMPOSITE)

INVENTORY = TableRef("example_db", "inventory")
SHADOW_INVENTORY = TableRef("example_db_shadow", "inventory")
PARTITION_KEYS = ("year", "month")
PARTITION = PartitionRef(INVENTORY, PARTITION_KEYS, ("2026", "10"))
SHADOW_PARTITION = PartitionRef(SHADOW_INVENTORY, PARTITION_KEYS, ("2026", "10"))
NEXT_MONTH_PARTITION = PartitionRef(INVENTORY, PARTITION_KEYS, ("2026", "11"))
LOCATION = S3Location(BUCKET, "lake/inventory/year=2026/month=10/")
TABLE_LOCATION = S3Location(BUCKET, "lake/inventory/")

MINUS_FIVE = timezone(timedelta(hours=-5))
OCCURRED_AT = datetime(2026, 10, 27, 19, 5, tzinfo=UTC)
OCCURRED_AT_MINUS_FIVE = datetime(2026, 10, 27, 14, 5, tzinfo=MINUS_FIVE)
EXACT_COUNT = RecordCount.exact(500)
LATER = OCCURRED_AT + timedelta(hours=1)
JUST_LATER = OCCURRED_AT + timedelta(microseconds=1)
EMPTY_SINCE = datetime(2026, 10, 27, 12, 30, tzinfo=MINUS_FIVE)
BLANKS = ["", " ", "\t\n"]


class SubclassedOne(int):
    pass


class EnumeratedOne(IntEnum):
    ONE = 1


NON_INTEGER_SCHEMA_VERSIONS = [
    pytest.param(1.0, id="float-equal-to-one"),
    pytest.param(Decimal(1), id="decimal-equal-to-one"),
    pytest.param(Fraction(1), id="fraction-equal-to-one"),
    pytest.param(complex(1, 0), id="complex-equal-to-one"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param("1", id="text"),
    pytest.param(b"1", id="bytes"),
    pytest.param(None, id="none"),
]
INTEGER_SUBCLASS_SCHEMA_VERSIONS = [
    pytest.param(SubclassedOne(1), id="int-subclass"),
    pytest.param(EnumeratedOne.ONE, id="int-enum"),
]


class ZoneWithoutOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


NAIVE_OCCURRENCES = [
    pytest.param(datetime(2026, 10, 27, 19, 5), id="naive"),
    pytest.param(
        datetime(2026, 10, 27, 19, 5, tzinfo=ZoneWithoutOffset()), id="no-utc-offset"
    ),
]

ADDED_COLUMN = SchemaChange(
    ChangeKind.COLUMN_ADDED, "discount", None, PrimitiveType("double")
)
CONFLICTING_TAGS = SchemaChange(
    ChangeKind.TYPE_CONFLICT,
    "tags",
    ArrayType(PrimitiveType("string")),
    PrimitiveType("string"),
)
MISSING_COLUMN = SchemaChange(
    ChangeKind.COLUMN_MISSING, "legacy_code", PrimitiveType("string"), None
)
CHANGES = (ADDED_COLUMN, CONFLICTING_TAGS, MISSING_COLUMN)
CHANGE_DETAILS = [
    {
        "kind": "columnAdded",
        "path": "discount",
        "catalogType": None,
        "observedType": "double",
    },
    {
        "kind": "typeConflict",
        "path": "tags",
        "catalogType": "array<string>",
        "observedType": "string",
    },
    {
        "kind": "columnMissing",
        "path": "legacy_code",
        "catalogType": "string",
        "observedType": None,
    },
]
WIDENED_QUANTITY = SchemaChange(
    ChangeKind.TYPE_WIDENED, "quantity", PrimitiveType("int"), PrimitiveType("bigint")
)
READER_UNSAFE_REASON = "readerUnsafe:parquet:int->bigint"
PROPOSED_COLUMN = ResolvedChange(
    ADDED_COLUMN, EvolutionAction.PROPOSE, EvolutionAction.PROPOSE
)
DOWNGRADED_WIDENING = ResolvedChange(
    WIDENED_QUANTITY,
    EvolutionAction.APPLY,
    EvolutionAction.PROPOSE,
    READER_UNSAFE_REASON,
)
QUARANTINED_TAGS = ResolvedChange(
    CONFLICTING_TAGS, EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE
)
RESOLVED_CHANGES = (PROPOSED_COLUMN, DOWNGRADED_WIDENING, QUARANTINED_TAGS)
RESOLVED_CHANGE_DETAILS = [
    {
        "kind": "columnAdded",
        "path": "discount",
        "catalogType": None,
        "observedType": "double",
        "requested": "propose",
        "effective": "propose",
        "reason": None,
    },
    {
        "kind": "typeWidened",
        "path": "quantity",
        "catalogType": "int",
        "observedType": "bigint",
        "requested": "apply",
        "effective": "propose",
        "reason": "readerUnsafe:parquet:int->bigint",
    },
    {
        "kind": "typeConflict",
        "path": "tags",
        "catalogType": "array<string>",
        "observedType": "string",
        "requested": "quarantine",
        "effective": "quarantine",
        "reason": None,
    },
]
RESOLUTIONS = [
    pytest.param(
        EvolutionAction.APPLY,
        EvolutionAction.PROPOSE,
        READER_UNSAFE_REASON,
        id="apply-downgraded-to-propose",
    ),
    pytest.param(
        EvolutionAction.IGNORE,
        EvolutionAction.QUARANTINE,
        READER_UNSAFE_REASON,
        id="ignore-escalated-to-quarantine",
    ),
    pytest.param(EvolutionAction.APPLY, EvolutionAction.APPLY, None, id="apply"),
    pytest.param(EvolutionAction.PROPOSE, EvolutionAction.PROPOSE, None, id="propose"),
    pytest.param(
        EvolutionAction.QUARANTINE, EvolutionAction.QUARANTINE, None, id="quarantine"
    ),
    pytest.param(EvolutionAction.IGNORE, EvolutionAction.IGNORE, None, id="ignore"),
]
NON_BOOTSTRAP_CAUSES = [
    cause for cause in SchemaChangeCause if cause is not SchemaChangeCause.BOOTSTRAP
]
BOOTSTRAP_SCHEMA = Schema(
    (
        Column("sku", PrimitiveType("string")),
        Column("quantity", PrimitiveType("int")),
        Column("tags", ArrayType(PrimitiveType("string"))),
    )
)
BOOTSTRAP_CHANGES = (
    SchemaChange(ChangeKind.COLUMN_ADDED, "sku", None, PrimitiveType("string")),
    SchemaChange(ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")),
    SchemaChange(
        ChangeKind.COLUMN_ADDED, "tags", None, ArrayType(PrimitiveType("string"))
    ),
)
BOOTSTRAP_CHANGE_DETAILS = [
    {
        "kind": "columnAdded",
        "path": "sku",
        "catalogType": None,
        "observedType": "string",
    },
    {
        "kind": "columnAdded",
        "path": "quantity",
        "catalogType": None,
        "observedType": "int",
    },
    {
        "kind": "columnAdded",
        "path": "tags",
        "catalogType": None,
        "observedType": "array<string>",
    },
]
CHANGE_KIND_CONFIG_NAMES = [
    (ChangeKind.COLUMN_ADDED, "columnAdded"),
    (ChangeKind.COLUMN_MISSING, "columnMissing"),
    (ChangeKind.FIELD_ADDED, "fieldAdded"),
    (ChangeKind.FIELD_MISSING, "fieldMissing"),
    (ChangeKind.FIELD_CASE_MISMATCH, "fieldCaseMismatch"),
    (ChangeKind.TYPE_WIDENED, "typeWidened"),
    (ChangeKind.TYPE_NARROWER_IN_FILE, "typeNarrowerInFile"),
    (ChangeKind.TYPE_CONFLICT, "typeConflict"),
    (ChangeKind.POSITION_MISMATCH, "positionMismatch"),
]


def version_of(
    key: str = DATA_KEY,
    etag: str = "abc123",
    sequencer: str | None = None,
    size: int = 1024,
    version_id: str | None = None,
    checksum: ObjectChecksum | None = None,
) -> ObjectVersion:
    return ObjectVersion(
        ObjectKey(BUCKET, key),
        size,
        etag,
        sequencer,
        version_id=version_id,
        checksum=checksum,
    )


def registered(
    version: ObjectVersion, record_count: RecordCount = EXACT_COUNT
) -> RegisteredObject:
    return RegisteredObject(version=version, record_count=record_count)


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def numbered_objects(count: int) -> list[RegisteredObject]:
    return [
        registered(
            version_of(
                f"{LOCATION.prefix}part-{index:03d}.parquet",
                f"etag-{index:03d}",
                size=index,
            )
        )
        for index in range(count)
    ]


def versioned_objects(count: int) -> list[RegisteredObject]:
    return [
        registered(
            version_of(
                f"{LOCATION.prefix}part-{index:03d}.parquet",
                f"etag-{index:03d}",
                size=index,
                version_id=f"version-{index:03d}" if index % 2 else None,
            )
        )
        for index in range(count)
    ]


def unchanged(
    changes: tuple[SchemaChange, ...], action: EvolutionAction
) -> tuple[ResolvedChange, ...]:
    return tuple(ResolvedChange(change, action, action) for change in changes)


def announced(objects: Sequence[RegisteredObject]) -> tuple[PartitionAvailable, ...]:
    return PartitionAvailable.announcements(PARTITION, LOCATION, objects, OCCURRED_AT)


def listed_objects(
    announcements: Sequence[PartitionAvailable],
) -> list[RegisteredObject]:
    return [item for event in announcements for item in event.objects]


def version_ids_in(detail: Mapping[str, object]) -> list[object]:
    objects = detail["objects"]
    assert isinstance(objects, list)

    return [item["versionId"] for item in objects]


FIRST_OBJECT = registered(version_of())
SECOND_OBJECT = registered(
    version_of(SECOND_KEY, "def456", size=2048), RecordCount.estimated(700)
)
THIRD_OBJECT = registered(
    version_of(THIRD_KEY, "0a9b8c", size=4096), RecordCount.unknown()
)

PARTITION_AVAILABLE = PartitionAvailable(
    partition=PARTITION,
    location=LOCATION,
    objects=(FIRST_OBJECT,),
    occurred_at=OCCURRED_AT,
)
SCHEMA_CHANGED = SchemaChanged(
    table=INVENTORY,
    change_id="change-1",
    changes=CHANGES,
    previous_fingerprint="fingerprint-0",
    fingerprint="fingerprint-1",
    occurred_at=OCCURRED_AT,
    cause=SchemaChangeCause.INGEST,
)
BOOTSTRAP_SCHEMA_CHANGED = SchemaChanged.bootstrap(
    INVENTORY, "change-1", BOOTSTRAP_SCHEMA, "fingerprint-1", OCCURRED_AT
)
SCHEMA_CHANGE_PROPOSED = SchemaChangeProposed(
    table=INVENTORY,
    change_id="change-1",
    changes=RESOLVED_CHANGES,
    sample=version_of(),
    occurred_at=OCCURRED_AT,
)
SCHEMA_QUARANTINED = SchemaQuarantined(
    table=INVENTORY,
    change_id="change-1",
    changes=RESOLVED_CHANGES,
    sample=version_of(),
    occurred_at=OCCURRED_AT,
)
TABLE_MISSING_QUARANTINED = SchemaQuarantined.table_missing(
    INVENTORY, version_of(), OCCURRED_AT
)
OBJECT_REJECTED = ObjectRejected(
    table=INVENTORY,
    version=version_of(),
    reason="unreadable footer",
    occurred_at=OCCURRED_AT,
)
PARTITION_EMPTY_CANDIDATE = PartitionEmptyCandidate(
    partition=PARTITION,
    location=LOCATION,
    empty_since=EMPTY_SINCE,
    occurred_at=OCCURRED_AT,
)
PARTITION_REMOVED = PartitionRemoved(
    partition=PARTITION,
    location=LOCATION,
    reason="lifecycle expired",
    occurred_at=OCCURRED_AT,
)
LAYOUT_VIOLATION = LayoutViolation(
    table=INVENTORY,
    key=ObjectKey(BUCKET, DATA_KEY),
    reason="missing month segment",
    occurred_at=OCCURRED_AT,
)

EVENTS: tuple[DomainEvent, ...] = (
    PARTITION_AVAILABLE,
    SCHEMA_CHANGED,
    SCHEMA_CHANGE_PROPOSED,
    SCHEMA_QUARANTINED,
    OBJECT_REJECTED,
    PARTITION_EMPTY_CANDIDATE,
    PARTITION_REMOVED,
    LAYOUT_VIOLATION,
)
EVENT_PARAMS = [
    *(pytest.param(event, id=type(event).__name__) for event in EVENTS),
    pytest.param(BOOTSTRAP_SCHEMA_CHANGED, id="SchemaChangedBootstrap"),
    pytest.param(TABLE_MISSING_QUARANTINED, id="SchemaQuarantinedTableMissing"),
]
EVENT_TYPES = [
    (PARTITION_AVAILABLE, EventType.PARTITION_AVAILABLE),
    (SCHEMA_CHANGED, EventType.SCHEMA_CHANGED),
    (SCHEMA_CHANGE_PROPOSED, EventType.SCHEMA_CHANGE_PROPOSED),
    (SCHEMA_QUARANTINED, EventType.SCHEMA_QUARANTINED),
    (OBJECT_REJECTED, EventType.OBJECT_REJECTED),
    (PARTITION_EMPTY_CANDIDATE, EventType.PARTITION_EMPTY_CANDIDATE),
    (PARTITION_REMOVED, EventType.PARTITION_REMOVED),
    (LAYOUT_VIOLATION, EventType.LAYOUT_VIOLATION),
]
PROPOSAL_PARAMS = [
    pytest.param(SCHEMA_CHANGE_PROPOSED, id="SchemaChangeProposed"),
    pytest.param(SCHEMA_QUARANTINED, id="SchemaQuarantined"),
]
PROPOSAL_ACTIONS = [
    pytest.param(
        SCHEMA_CHANGE_PROPOSED, EvolutionAction.PROPOSE, id="SchemaChangeProposed"
    ),
    pytest.param(
        SCHEMA_QUARANTINED, EvolutionAction.QUARANTINE, id="SchemaQuarantined"
    ),
]
CHANGE_ID_PARAMS = [
    pytest.param(SCHEMA_CHANGED, id="SchemaChanged"),
    *PROPOSAL_PARAMS,
]
REASON_PARAMS = [
    pytest.param(OBJECT_REJECTED, id="ObjectRejected"),
    pytest.param(PARTITION_REMOVED, id="PartitionRemoved"),
    pytest.param(LAYOUT_VIOLATION, id="LayoutViolation"),
]


def available_with(*objects: RegisteredObject) -> PartitionAvailable:
    return replace(PARTITION_AVAILABLE, objects=objects)


def segments_over(alphabet: str, longest: int) -> list[str]:
    return [
        "".join(characters)
        for length in range(1, longest + 1)
        for characters in product(alphabet, repeat=length)
    ]


def available_in(values: tuple[str, ...]) -> PartitionAvailable:
    return replace(
        PARTITION_AVAILABLE, partition=PartitionRef(INVENTORY, PARTITION_KEYS, values)
    )


def rejected_with(version: ObjectVersion) -> ObjectRejected:
    return replace(OBJECT_REJECTED, version=version)


def table_missing_with(sample: ObjectVersion) -> SchemaQuarantined:
    return replace(TABLE_MISSING_QUARANTINED, sample=sample)


def available_over(version: ObjectVersion) -> PartitionAvailable:
    return available_with(registered(version))


type ObjectEventOver = Callable[
    [ObjectVersion], PartitionAvailable | ObjectRejected | SchemaQuarantined
]

OBJECT_EVENT_BUILDERS = [
    pytest.param(available_over, id="PartitionAvailable"),
    pytest.param(rejected_with, id="ObjectRejected"),
    pytest.param(table_missing_with, id="SchemaQuarantinedTableMissing"),
]


def schema_changed_over(changes: tuple[SchemaChange, ...]) -> SchemaChanged:
    return replace(SCHEMA_CHANGED, changes=changes)


def proposed_over(changes: tuple[SchemaChange, ...]) -> SchemaChangeProposed:
    return replace(
        SCHEMA_CHANGE_PROPOSED, changes=unchanged(changes, EvolutionAction.PROPOSE)
    )


def quarantined_over(changes: tuple[SchemaChange, ...]) -> SchemaQuarantined:
    return replace(
        SCHEMA_QUARANTINED, changes=unchanged(changes, EvolutionAction.QUARANTINE)
    )


type SchemaEventOver = Callable[
    [tuple[SchemaChange, ...]],
    SchemaChanged | SchemaChangeProposed | SchemaQuarantined,
]

CHANGE_DESCRIBERS = [
    pytest.param(schema_changed_over, id="SchemaChanged"),
    pytest.param(proposed_over, id="SchemaChangeProposed"),
    pytest.param(quarantined_over, id="SchemaQuarantined"),
]
EMPTY_CHANGE_PARAMS = [
    pytest.param(schema_changed_over, EventType.SCHEMA_CHANGED, id="SchemaChanged"),
    pytest.param(
        proposed_over, EventType.SCHEMA_CHANGE_PROPOSED, id="SchemaChangeProposed"
    ),
    pytest.param(
        quarantined_over, EventType.SCHEMA_QUARANTINED, id="SchemaQuarantined"
    ),
]


def rendered_kinds(
    event: SchemaChanged | SchemaChangeProposed | SchemaQuarantined,
) -> set[object]:
    changes = event.detail()["changes"]
    assert isinstance(changes, list)

    return {change["kind"] for change in changes}


def envelope_with_text(
    id: str = "event-1",
    deployment: str = "example-prod",
    database: str = "example_db",
    table: str = "inventory",
    crawlio_version: str = "0.1.0",
    correlation_id: str = "message-1",
) -> Envelope:
    return replace(
        ENVELOPE,
        id=id,
        deployment=deployment,
        database=database,
        table=table,
        crawlio_version=crawlio_version,
        correlation_id=correlation_id,
    )


def envelope_with_schema_version(schema_version: object) -> Envelope:
    rebuild: Callable[..., Envelope] = replace

    return rebuild(ENVELOPE, schema_version=schema_version)


SEQUENCED_OBJECT = registered(version_of(sequencer="0055"))

SHADOW_PAIRS = [
    pytest.param(
        PARTITION_AVAILABLE,
        replace(PARTITION_AVAILABLE, partition=SHADOW_PARTITION),
        id="PartitionAvailable",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, table=SHADOW_INVENTORY),
        id="SchemaChanged",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        replace(SCHEMA_CHANGE_PROPOSED, table=SHADOW_INVENTORY),
        id="SchemaChangeProposed",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        replace(SCHEMA_QUARANTINED, table=SHADOW_INVENTORY),
        id="SchemaQuarantined",
    ),
    pytest.param(
        TABLE_MISSING_QUARANTINED,
        replace(TABLE_MISSING_QUARANTINED, table=SHADOW_INVENTORY),
        id="SchemaQuarantinedTableMissing",
    ),
    pytest.param(
        OBJECT_REJECTED,
        replace(OBJECT_REJECTED, table=SHADOW_INVENTORY),
        id="ObjectRejected",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        replace(PARTITION_EMPTY_CANDIDATE, partition=SHADOW_PARTITION),
        id="PartitionEmptyCandidate",
    ),
    pytest.param(
        PARTITION_REMOVED,
        replace(PARTITION_REMOVED, partition=SHADOW_PARTITION),
        id="PartitionRemoved",
    ),
    pytest.param(
        LAYOUT_VIOLATION,
        replace(LAYOUT_VIOLATION, table=SHADOW_INVENTORY),
        id="LayoutViolation",
    ),
]

NON_IDENTIFYING_CHANGES = [
    pytest.param(
        PARTITION_AVAILABLE,
        replace(PARTITION_AVAILABLE, location=TABLE_LOCATION),
        id="partition-available-location",
    ),
    pytest.param(
        PARTITION_AVAILABLE,
        replace(PARTITION_AVAILABLE, occurred_at=LATER),
        id="partition-available-occurred-at",
    ),
    pytest.param(
        PARTITION_AVAILABLE,
        available_with(registered(version_of(size=4096), RecordCount.unknown())),
        id="partition-available-size-and-record-count",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, changes=(ADDED_COLUMN,)),
        id="schema-changed-changes",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, fingerprint="fingerprint-2"),
        id="schema-changed-fingerprint",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, previous_fingerprint="fingerprint-9"),
        id="schema-changed-previous-fingerprint",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, cause=SchemaChangeCause.REFRESH),
        id="schema-changed-cause",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, occurred_at=LATER),
        id="schema-changed-occurred-at",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        replace(SCHEMA_CHANGE_PROPOSED, changes=(PROPOSED_COLUMN,)),
        id="schema-change-proposed-changes",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        replace(SCHEMA_CHANGE_PROPOSED, sample=version_of(SECOND_KEY)),
        id="schema-change-proposed-sample",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        replace(SCHEMA_CHANGE_PROPOSED, occurred_at=LATER),
        id="schema-change-proposed-occurred-at",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        replace(SCHEMA_QUARANTINED, changes=(QUARANTINED_TAGS,)),
        id="schema-quarantined-changes",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        replace(SCHEMA_QUARANTINED, sample=version_of(SECOND_KEY)),
        id="schema-quarantined-sample",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        replace(SCHEMA_QUARANTINED, occurred_at=LATER),
        id="schema-quarantined-occurred-at",
    ),
    pytest.param(
        TABLE_MISSING_QUARANTINED,
        replace(TABLE_MISSING_QUARANTINED, occurred_at=LATER),
        id="table-missing-occurred-at",
    ),
    pytest.param(
        OBJECT_REJECTED,
        replace(OBJECT_REJECTED, reason="empty file"),
        id="object-rejected-reason",
    ),
    pytest.param(
        OBJECT_REJECTED,
        replace(OBJECT_REJECTED, occurred_at=LATER),
        id="object-rejected-occurred-at",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        replace(PARTITION_EMPTY_CANDIDATE, location=TABLE_LOCATION),
        id="partition-empty-candidate-location",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        replace(PARTITION_EMPTY_CANDIDATE, empty_since=OCCURRED_AT),
        id="partition-empty-candidate-empty-since",
    ),
    pytest.param(
        PARTITION_REMOVED,
        replace(PARTITION_REMOVED, location=TABLE_LOCATION),
        id="partition-removed-location",
    ),
    pytest.param(
        PARTITION_REMOVED,
        replace(PARTITION_REMOVED, reason="grace period elapsed"),
        id="partition-removed-reason",
    ),
    pytest.param(
        LAYOUT_VIOLATION,
        replace(LAYOUT_VIOLATION, reason="unexpected segment"),
        id="layout-violation-reason",
    ),
    pytest.param(
        LAYOUT_VIOLATION,
        replace(LAYOUT_VIOLATION, occurred_at=LATER),
        id="layout-violation-occurred-at",
    ),
]

IDENTIFYING_CHANGES = [
    pytest.param(
        PARTITION_AVAILABLE,
        replace(PARTITION_AVAILABLE, partition=NEXT_MONTH_PARTITION),
        id="partition-available-partition-values",
    ),
    pytest.param(
        PARTITION_AVAILABLE,
        available_with(registered(version_of(etag="def456"))),
        id="partition-available-etag",
    ),
    pytest.param(
        available_with(SEQUENCED_OBJECT),
        available_with(registered(version_of(etag="def456", sequencer="0055"))),
        id="partition-available-etag-behind-the-same-sequencer",
    ),
    pytest.param(
        PARTITION_AVAILABLE,
        available_with(FIRST_OBJECT, SECOND_OBJECT),
        id="partition-available-extra-object",
    ),
    pytest.param(
        PARTITION_AVAILABLE,
        available_with(registered(version_of(SECOND_KEY))),
        id="partition-available-object-key",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        replace(SCHEMA_CHANGED, change_id="change-2"),
        id="schema-changed-change-id",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        replace(SCHEMA_CHANGE_PROPOSED, change_id="change-2"),
        id="schema-change-proposed-change-id",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        replace(SCHEMA_QUARANTINED, change_id="change-2"),
        id="schema-quarantined-change-id",
    ),
    pytest.param(
        TABLE_MISSING_QUARANTINED,
        table_missing_with(version_of(SECOND_KEY)),
        id="table-missing-sample-key",
    ),
    pytest.param(
        TABLE_MISSING_QUARANTINED,
        table_missing_with(version_of(etag="def456")),
        id="table-missing-sample-etag",
    ),
    pytest.param(
        table_missing_with(version_of(sequencer="0055")),
        table_missing_with(version_of(etag="def456", sequencer="0055")),
        id="table-missing-etag-behind-the-same-sequencer",
    ),
    pytest.param(
        OBJECT_REJECTED,
        rejected_with(version_of(SECOND_KEY)),
        id="object-rejected-key",
    ),
    pytest.param(
        OBJECT_REJECTED,
        rejected_with(version_of(etag="def456")),
        id="object-rejected-etag",
    ),
    pytest.param(
        rejected_with(version_of(sequencer="0055")),
        rejected_with(version_of(etag="def456", sequencer="0055")),
        id="object-rejected-etag-behind-the-same-sequencer",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        replace(PARTITION_EMPTY_CANDIDATE, partition=NEXT_MONTH_PARTITION),
        id="partition-empty-candidate-partition-values",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        replace(PARTITION_EMPTY_CANDIDATE, occurred_at=JUST_LATER),
        id="partition-empty-candidate-occurred-at",
    ),
    pytest.param(
        PARTITION_REMOVED,
        replace(PARTITION_REMOVED, partition=NEXT_MONTH_PARTITION),
        id="partition-removed-partition-values",
    ),
    pytest.param(
        PARTITION_REMOVED,
        replace(PARTITION_REMOVED, occurred_at=JUST_LATER),
        id="partition-removed-occurred-at",
    ),
    pytest.param(
        LAYOUT_VIOLATION,
        replace(LAYOUT_VIOLATION, key=ObjectKey(BUCKET, RATES_KEY)),
        id="layout-violation-key",
    ),
]

SEQUENCER_VARIANTS = [
    pytest.param(
        available_with(SEQUENCED_OBJECT),
        available_with(registered(version_of())),
        id="partition-available-with-and-without-sequencer",
    ),
    pytest.param(
        available_with(SEQUENCED_OBJECT),
        available_with(registered(version_of(sequencer="0066"))),
        id="partition-available-another-sequencer",
    ),
    pytest.param(
        rejected_with(version_of(sequencer="0055")),
        rejected_with(version_of()),
        id="object-rejected-with-and-without-sequencer",
    ),
    pytest.param(
        rejected_with(version_of(sequencer="0055")),
        rejected_with(version_of(sequencer="0066")),
        id="object-rejected-another-sequencer",
    ),
    pytest.param(
        table_missing_with(version_of(sequencer="0055")),
        table_missing_with(version_of()),
        id="table-missing-with-and-without-sequencer",
    ),
    pytest.param(
        table_missing_with(version_of(sequencer="0055")),
        table_missing_with(version_of(sequencer="0066")),
        id="table-missing-another-sequencer",
    ),
]

SEQUENCED_SAMPLE_PAIRS = [
    pytest.param(
        replace(event, sample=version_of(sequencer="0055")),
        event,
        id=type(event).__name__,
    )
    for event in (SCHEMA_CHANGE_PROPOSED, SCHEMA_QUARANTINED)
]

VERSIONED_VERSION = version_of(version_id=VERSION_ID, checksum=SHA256_CHECKSUM)
VERSIONED_PAIRS = [
    pytest.param(
        rejected_with(VERSIONED_VERSION),
        rejected_with(version_of()),
        id="ObjectRejected",
    ),
    pytest.param(
        table_missing_with(VERSIONED_VERSION),
        table_missing_with(version_of()),
        id="SchemaQuarantinedTableMissing",
    ),
    *(
        pytest.param(
            replace(event, sample=VERSIONED_VERSION), event, id=type(event).__name__
        )
        for event in (SCHEMA_CHANGE_PROPOSED, SCHEMA_QUARANTINED)
    ),
]

QUOTED_ETAG_VARIANTS = [
    pytest.param(
        rejected_with(version_of(etag='"abc123"')),
        rejected_with(version_of(etag="abc123")),
        id="object-rejected",
    ),
    pytest.param(
        rejected_with(version_of(etag='"abc123"', sequencer="0055")),
        rejected_with(version_of(etag="abc123")),
        id="object-rejected-with-sequencer",
    ),
    pytest.param(
        available_with(registered(version_of(etag='"abc123"'))),
        available_with(registered(version_of(etag="abc123"))),
        id="partition-available",
    ),
    pytest.param(
        available_with(registered(version_of(etag='"abc123"', sequencer="0055"))),
        available_with(registered(version_of(etag="abc123"))),
        id="partition-available-with-sequencer",
    ),
    pytest.param(
        table_missing_with(version_of(etag='"abc123"')),
        table_missing_with(version_of(etag="abc123")),
        id="table-missing",
    ),
    pytest.param(
        table_missing_with(version_of(etag='"abc123"', sequencer="0055")),
        table_missing_with(version_of(etag="abc123")),
        id="table-missing-with-sequencer",
    ),
]

DIFFERENT_GENERATION_PAIRS = [
    pytest.param(
        version_of(),
        version_of(checksum=SHA256_CHECKSUM),
        id="etag-only-and-sha256",
    ),
    pytest.param(
        version_of(version_id=VERSION_ID),
        version_of(checksum=SHA256_CHECKSUM),
        id="version-id-and-sha256",
    ),
    pytest.param(
        version_of(version_id=VERSION_ID),
        version_of(version_id=OTHER_VERSION_ID),
        id="two-version-ids",
    ),
    pytest.param(
        version_of(checksum=SHA256_CHECKSUM),
        version_of(checksum=OTHER_SHA256_CHECKSUM),
        id="two-sha256-checksums-sharing-an-etag",
    ),
    pytest.param(
        version_of(checksum=SHA256_CHECKSUM),
        version_of(checksum=COMPOSITE_CHECKSUM),
        id="full-object-and-composite-sha256",
    ),
]

SAME_GENERATION_PAIRS = [
    pytest.param(
        version_of(),
        version_of(size=4096),
        id="size-of-an-etag-version",
    ),
    pytest.param(
        version_of(version_id=VERSION_ID),
        version_of(version_id=VERSION_ID, size=4096),
        id="size-of-a-version-id-version",
    ),
    pytest.param(
        version_of(version_id=VERSION_ID),
        version_of(version_id=VERSION_ID, sequencer="0055"),
        id="sequencer-of-a-version-id-version",
    ),
    pytest.param(
        version_of(version_id=VERSION_ID),
        version_of(version_id=VERSION_ID, checksum=SHA256_CHECKSUM),
        id="checksum-of-a-version-id-version",
    ),
    pytest.param(
        version_of(checksum=SHA256_CHECKSUM),
        version_of(checksum=SHA256_CHECKSUM, sequencer="0055"),
        id="sequencer-of-a-sha256-version",
    ),
    pytest.param(
        version_of(),
        version_of(version_id="null"),
        id="null-version-id-of-an-etag-version",
    ),
    pytest.param(
        version_of(checksum=SHA256_CHECKSUM),
        version_of(checksum=SHA256_CHECKSUM, version_id="null"),
        id="null-version-id-of-a-sha256-version",
    ),
]

SHIFTED_BOUNDARY_PAIRS = [
    pytest.param(
        available_with(registered(version_of(DATA_KEY + "ab", "c"))),
        available_with(registered(version_of(DATA_KEY, "abc"))),
        id="partition-available-object",
    ),
    pytest.param(
        rejected_with(version_of(DATA_KEY + "ab", "c")),
        rejected_with(version_of(DATA_KEY, "abc")),
        id="object-rejected-version",
    ),
    pytest.param(
        table_missing_with(version_of(DATA_KEY + "ab", "c")),
        table_missing_with(version_of(DATA_KEY, "abc")),
        id="table-missing-sample",
    ),
]

DELIMITER_HEAVY_SEGMENTS = segments_over("a|,:", longest=3)

AWKWARD_CHANGE_IDS = [
    'a"b',
    "a\\b",
    'a","b',
    '["a"]',
    "a b",
    "a  b",
    "line\nbreak",
    "caf\u00e9",
    "cafe\u0301",
    "\u65e5\u672c\u8a9e",
]

PINNED_EVENT_IDS = [
    pytest.param(
        available_with(
            registered(version_of(SECOND_KEY, '"def456"')),
            registered(version_of(DATA_KEY, sequencer="0055")),
        ),
        "d80cb0eaba5af0a201fc3577ac7e7ae27bb0ddf8cd660abb896de677ea5d93aa",
        id="PartitionAvailable",
    ),
    pytest.param(
        available_with(
            registered(version_of(THIRD_KEY, "0a9b8c")),
            registered(version_of(SECOND_KEY, checksum=SHA256_CHECKSUM)),
            registered(version_of(DATA_KEY, version_id=VERSION_ID)),
        ),
        "6ec0c586e38b5b5a8c601a020274cd3c9b94e5d918d0d6d273aa179f31c0839b",
        id="PartitionAvailableWithEveryGenerationKind",
    ),
    pytest.param(
        available_over(
            version_of(version_id=VERSION_ID, checksum=SHA256_CHECKSUM, size=4096)
        ),
        "5309d9be18666f51728c3e7794f994eddd47c409b2a449fd1434510bbbd7435d",
        id="PartitionAvailableWithVersionIdAndChecksum",
    ),
    pytest.param(
        rejected_with(version_of(etag='"abc123"')),
        "adfeb36f2b5745d8965af808ab926672846c46cbce83068f9f951fd6f574ff50",
        id="ObjectRejected",
    ),
    pytest.param(
        rejected_with(version_of(etag='"abc123"', sequencer="0055")),
        "adfeb36f2b5745d8965af808ab926672846c46cbce83068f9f951fd6f574ff50",
        id="ObjectRejectedWithSequencer",
    ),
    pytest.param(
        rejected_with(version_of(version_id=VERSION_ID)),
        "bc6059ba0770e5c8035eb67e0d33d2944c8949f66a85c3441c4be1f018421acd",
        id="ObjectRejectedWithVersionId",
    ),
    pytest.param(
        rejected_with(
            version_of(
                version_id=VERSION_ID,
                checksum=SHA256_CHECKSUM,
                sequencer="0055",
                size=4096,
            )
        ),
        "bc6059ba0770e5c8035eb67e0d33d2944c8949f66a85c3441c4be1f018421acd",
        id="ObjectRejectedWithVersionIdChecksumAndSequencer",
    ),
    pytest.param(
        rejected_with(version_of(checksum=SHA256_CHECKSUM)),
        "8ac5613033233643497c8ffe8afa7a78bd8f8c8bcaf1e177deb7b96cf3e807e5",
        id="ObjectRejectedWithSha256",
    ),
    pytest.param(
        rejected_with(version_of(checksum=COMPOSITE_CHECKSUM)),
        "ff745501860005fa95b338d01ef71bc7bc9a2a38ff4b257ce072bbdde9412f59",
        id="ObjectRejectedWithCompositeSha256",
    ),
    pytest.param(
        rejected_with(version_of(version_id="null")),
        "adfeb36f2b5745d8965af808ab926672846c46cbce83068f9f951fd6f574ff50",
        id="ObjectRejectedWithNullVersionId",
    ),
    pytest.param(
        SCHEMA_CHANGED,
        "7e4eea47fd2fc6f457d7043c0c9d61a7361ecd1abedf85e9aae1924271750a0b",
        id="SchemaChanged",
    ),
    pytest.param(
        SCHEMA_CHANGE_PROPOSED,
        "70eb0918dfe6411d1b00b5081cffcb1e0732ce39e26de1ed061a5e98e09296b4",
        id="SchemaChangeProposed",
    ),
    pytest.param(
        SCHEMA_QUARANTINED,
        "3f825f974ad2221965c3f9111c9484e85a08991eb38862c4a41881c322f67811",
        id="SchemaQuarantined",
    ),
    pytest.param(
        BOOTSTRAP_SCHEMA_CHANGED,
        "7e4eea47fd2fc6f457d7043c0c9d61a7361ecd1abedf85e9aae1924271750a0b",
        id="SchemaChangedBootstrap",
    ),
    pytest.param(
        TABLE_MISSING_QUARANTINED,
        "3bdc54fd2cd1a193a27a122b4d42a2b7638a8755f0ae4bf7dd9255c2666d1b14",
        id="SchemaQuarantinedTableMissing",
    ),
    pytest.param(
        table_missing_with(version_of(etag='"abc123"', sequencer="0055")),
        "3bdc54fd2cd1a193a27a122b4d42a2b7638a8755f0ae4bf7dd9255c2666d1b14",
        id="SchemaQuarantinedTableMissingWithSequencer",
    ),
    pytest.param(
        table_missing_with(version_of(version_id=VERSION_ID)),
        "ee5403cfdfe00d50fd48f22c8193dd17cd54de65438bc1620e5f4daecc98d0d6",
        id="SchemaQuarantinedTableMissingWithVersionId",
    ),
    pytest.param(
        PARTITION_EMPTY_CANDIDATE,
        "7f3a2ba2c27716c6f445d2e7c59cfbc488c04bf3bfe75caadd1e158749a9b954",
        id="PartitionEmptyCandidate",
    ),
    pytest.param(
        PARTITION_REMOVED,
        "f1c00d3423b18a43bf0e5f24f32fbc39b33e1f2d6dd6a67d4c26ed249f32bfd1",
        id="PartitionRemoved",
    ),
    pytest.param(
        LAYOUT_VIOLATION,
        "1c84530f33e8230821a149f58e6d2c16458b1d64fef8400955f2d5a05f26c3b9",
        id="LayoutViolation",
    ),
]

type OrdinalCarrierAt = Callable[[object], RegisteredObject | ObjectRejected]
type RewritableEventOver = Callable[
    [ObjectVersion], PartitionAvailable | ObjectRejected
]
type RewritableEventAt = Callable[
    [ObjectVersion, int], PartitionAvailable | ObjectRejected
]
type GenerationEndingWith = Callable[[str], ObjectVersion]


def rewrite(item: RegisteredObject, write_ordinal: int) -> RegisteredObject:
    return replace(item, write_ordinal=write_ordinal)


def registered_at(write_ordinal: object) -> RegisteredObject:
    rebuild: Callable[..., RegisteredObject] = replace

    return rebuild(FIRST_OBJECT, write_ordinal=write_ordinal)


def rejected_at_ordinal(write_ordinal: object) -> ObjectRejected:
    rebuild: Callable[..., ObjectRejected] = replace

    return rebuild(OBJECT_REJECTED, write_ordinal=write_ordinal)


def checksum_missing_at_ordinal(write_ordinal: object) -> ObjectRejected:
    reject: Callable[..., ObjectRejected] = ObjectRejected.checksum_missing

    return reject(INVENTORY, version_of(), OCCURRED_AT, write_ordinal=write_ordinal)


def available_at(version: ObjectVersion, write_ordinal: int) -> PartitionAvailable:
    return available_with(rewrite(registered(version), write_ordinal))


def rejected_at(version: ObjectVersion, write_ordinal: int) -> ObjectRejected:
    return replace(rejected_with(version), write_ordinal=write_ordinal)


def etag_generation_ending_with(suffix: str) -> ObjectVersion:
    return version_of(etag=f"abc123{suffix}")


def version_id_generation_ending_with(suffix: str) -> ObjectVersion:
    return version_of(version_id=f"{VERSION_ID}{suffix}")


DEFAULT_ORDINAL_CARRIERS = [
    pytest.param(FIRST_OBJECT, id="RegisteredObject"),
    pytest.param(OBJECT_REJECTED, id="ObjectRejected"),
]
ORDINAL_CARRIERS = [
    pytest.param(registered_at, id="RegisteredObject"),
    pytest.param(rejected_at_ordinal, id="ObjectRejected"),
    pytest.param(checksum_missing_at_ordinal, id="ObjectRejectedForMissingChecksum"),
]
NON_INTEGER_ORDINALS = [
    pytest.param(0.0, id="float-equal-to-zero"),
    pytest.param(1.0, id="float-equal-to-one"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param(Decimal(1), id="decimal-equal-to-one"),
    pytest.param("1", id="text"),
    pytest.param(None, id="none"),
    pytest.param(SubclassedOne(1), id="int-subclass"),
    pytest.param(EnumeratedOne.ONE, id="int-enum"),
]
REWRITABLE_EVENTS_AT = [
    pytest.param(available_at, id="PartitionAvailable"),
    pytest.param(rejected_at, id="ObjectRejected"),
]
REWRITABLE_EVENT_PAIRS = [
    pytest.param(available_over, available_at, id="PartitionAvailable"),
    pytest.param(rejected_with, rejected_at, id="ObjectRejected"),
]
GENERATION_KINDS = [
    pytest.param(version_of(), id="etag"),
    pytest.param(version_of(version_id=VERSION_ID), id="version-id"),
    pytest.param(version_of(checksum=SHA256_CHECKSUM), id="sha256"),
]
GENERATIONS_ENDING_WITH = [
    pytest.param(etag_generation_ending_with, id="etag"),
    pytest.param(version_id_generation_ending_with, id="version-id"),
]
PINNED_REWRITE_IDS = [
    pytest.param(
        available_at,
        version_of(),
        0,
        "20a39c53d535210e49b0f3a60538a6137a6d08cafee90459350f05dcbcf88cd2",
        id="PartitionAvailableEtagAtOrdinalZero",
    ),
    pytest.param(
        available_at,
        version_of(version_id=VERSION_ID),
        0,
        "5309d9be18666f51728c3e7794f994eddd47c409b2a449fd1434510bbbd7435d",
        id="PartitionAvailableVersionIdAtOrdinalZero",
    ),
    pytest.param(
        available_at,
        version_of(checksum=SHA256_CHECKSUM),
        0,
        "a8e71c132f432c40042c9d620936fb33055b5cace907b75a5144f237668a843e",
        id="PartitionAvailableSha256AtOrdinalZero",
    ),
    pytest.param(
        rejected_at,
        version_of(),
        0,
        "adfeb36f2b5745d8965af808ab926672846c46cbce83068f9f951fd6f574ff50",
        id="ObjectRejectedEtagAtOrdinalZero",
    ),
    pytest.param(
        rejected_at,
        version_of(version_id=VERSION_ID),
        0,
        "bc6059ba0770e5c8035eb67e0d33d2944c8949f66a85c3441c4be1f018421acd",
        id="ObjectRejectedVersionIdAtOrdinalZero",
    ),
    pytest.param(
        rejected_at,
        version_of(checksum=SHA256_CHECKSUM),
        0,
        "8ac5613033233643497c8ffe8afa7a78bd8f8c8bcaf1e177deb7b96cf3e807e5",
        id="ObjectRejectedSha256AtOrdinalZero",
    ),
    pytest.param(
        available_at,
        version_of(),
        1,
        "8288080b70c058a407cf9e1ffdcc0f5a5a4d18ce5d569fe7637d34aa7e25e9a0",
        id="PartitionAvailableEtagAtOrdinalOne",
    ),
    pytest.param(
        available_at,
        version_of(),
        2,
        "8e7308baacfe3357edafe60ac4d6c201fdae690593179b1efdeee2670f748bb9",
        id="PartitionAvailableEtagAtOrdinalTwo",
    ),
    pytest.param(
        available_at,
        version_of(version_id=VERSION_ID),
        1,
        "8c8ec54f219bd6f1ef0d0d3ba983782d1210aa2e0d97e59ee52af30bd96eb4cc",
        id="PartitionAvailableVersionIdAtOrdinalOne",
    ),
    pytest.param(
        available_at,
        version_of(checksum=SHA256_CHECKSUM),
        1,
        "7884bdcd3ef5ad2501af7930f5523cdd952e7e97a54bf512a3c5c655676ae3de",
        id="PartitionAvailableSha256AtOrdinalOne",
    ),
    pytest.param(
        rejected_at,
        version_of(),
        1,
        "dc365ecd74a4d437b4c1f47af931abeb8d0721129582d70f8f595358022a2f09",
        id="ObjectRejectedEtagAtOrdinalOne",
    ),
    pytest.param(
        rejected_at,
        version_of(),
        2,
        "6dfdab4bd67680366e6411ac785e80cfbc0d99331d57c55f6ad648012e993997",
        id="ObjectRejectedEtagAtOrdinalTwo",
    ),
    pytest.param(
        rejected_at,
        version_of(version_id=VERSION_ID),
        1,
        "8ac3e920816c6961283b32f8c0d1050a4dc06482d6fbf18040c71f8a3ea9ed72",
        id="ObjectRejectedVersionIdAtOrdinalOne",
    ),
    pytest.param(
        rejected_at,
        version_of(checksum=SHA256_CHECKSUM),
        1,
        "04bf80d5efe40f366798c033b698e8a51a3089cb14e755b6c82366dd535e9898",
        id="ObjectRejectedSha256AtOrdinalOne",
    ),
]
UNREWRITTEN_PARTITION_ID = (
    "918ac403e777e8bf9f79d19cbae1122763689068d02193ac4281fb4e47467d21"
)
PARTITION_ID_WITH_SECOND_OBJECT_AT_ORDINAL_TWO = (
    "fbd64b66f78554d8d9d1e2a4372ef42b08c575075e3dcd7c971898dcd7b58ca7"
)
ORDINAL_PAIRS_OF_ONE_OBJECT = [
    pytest.param(0, 1, id="zero-then-one"),
    pytest.param(1, 0, id="one-then-zero"),
    pytest.param(1, 2, id="one-then-two"),
    pytest.param(2, 1, id="two-then-one"),
]
OBJECT_ORDERS = list(permutations(range(3)))

ENVELOPE_DETAIL: dict[str, object] = {
    "partition": {"year": "2026", "month": "10"},
    "objects": [{"key": DATA_KEY, "size": 1024}],
}
ENVELOPE = Envelope(
    id="event-1",
    type=EventType.PARTITION_AVAILABLE,
    occurred_at=OCCURRED_AT,
    deployment="example-prod",
    database="example_db",
    table="inventory",
    crawlio_version="0.1.0",
    mode=TableMode.ACTIVE,
    origin=EventOrigin.NOTIFICATION,
    correlation_id="message-1",
    detail=ENVELOPE_DETAIL,
)
ENVELOPE_DICT: dict[str, object] = {
    "id": "event-1",
    "type": "PartitionAvailable",
    "schemaVersion": 1,
    "occurredAt": "2026-10-27T19:05:00Z",
    "deployment": "example-prod",
    "database": "example_db",
    "table": "inventory",
    "crawlioVersion": "0.1.0",
    "mode": "active",
    "origin": "notification",
    "correlationId": "message-1",
    "detail": ENVELOPE_DETAIL,
}
ENVELOPE_TEXT_FIELDS = [
    "id",
    "deployment",
    "database",
    "table",
    "crawlio_version",
    "correlation_id",
]
OCCURRED_AT_RENDERINGS = [
    pytest.param(OCCURRED_AT, "2026-10-27T19:05:00Z", id="utc"),
    pytest.param(OCCURRED_AT_MINUS_FIVE, "2026-10-27T19:05:00Z", id="minus-five"),
    pytest.param(
        datetime(2026, 10, 28, 0, 35, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        "2026-10-27T19:05:00Z",
        id="half-hour-offset",
    ),
    pytest.param(
        OCCURRED_AT.replace(microsecond=250000),
        "2026-10-27T19:05:00.250000Z",
        id="microseconds",
    ),
]
PLAIN_PAYLOAD_TYPES: list[tuple[str, type[object]]] = [
    ("id", str),
    ("type", str),
    ("schemaVersion", int),
    ("occurredAt", str),
    ("mode", str),
    ("origin", str),
    ("detail", dict),
]
WRONG_TYPED_VALUES = [
    pytest.param("id", 5, id="id"),
    pytest.param("type", 5, id="type"),
    pytest.param("schemaVersion", "1", id="schema-version"),
    pytest.param("schemaVersion", True, id="schema-version-boolean"),
    pytest.param("schemaVersion", 1.0, id="schema-version-float"),
    pytest.param("occurredAt", 20261027, id="occurred-at"),
    pytest.param("deployment", None, id="deployment"),
    pytest.param("database", ["example_db"], id="database"),
    pytest.param("table", 7, id="table"),
    pytest.param("crawlioVersion", 0.1, id="crawlio-version"),
    pytest.param("mode", None, id="mode"),
    pytest.param("origin", 1, id="origin"),
    pytest.param("correlationId", None, id="correlation-id"),
    pytest.param("detail", [], id="detail-list"),
    pytest.param("detail", "{}", id="detail-text"),
]
INVALID_VALUES = [
    pytest.param("type", "Unknown", id="unknown-type"),
    pytest.param("mode", "staging", id="unknown-mode"),
    pytest.param("origin", "manual", id="unknown-origin"),
    pytest.param("occurredAt", "yesterday", id="unparseable-occurred-at"),
    pytest.param("occurredAt", "2026-10-27T19:05:00", id="naive-occurred-at"),
    pytest.param("schemaVersion", 2, id="future-schema-version"),
    pytest.param("id", "", id="blank-id"),
    pytest.param("correlationId", " ", id="blank-correlation-id"),
]

NON_BLANK_TEXT = st.text(min_size=1).filter(lambda text: text.strip() != "")
JSON_SCALARS = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**63), max_value=2**63 - 1)
    | st.text()
)
JSON_VALUES: st.SearchStrategy[object] = st.recursive(
    JSON_SCALARS,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(), children, max_size=3)
    ),
    max_leaves=8,
)
ENVELOPES = st.builds(
    Envelope,
    id=NON_BLANK_TEXT,
    type=st.sampled_from(EventType),
    occurred_at=st.datetimes(timezones=st.just(UTC)),
    deployment=NON_BLANK_TEXT,
    database=NON_BLANK_TEXT,
    table=NON_BLANK_TEXT,
    crawlio_version=NON_BLANK_TEXT,
    mode=st.sampled_from(TableMode),
    origin=st.sampled_from(EventOrigin),
    correlation_id=NON_BLANK_TEXT,
    detail=st.dictionaries(st.text(), JSON_VALUES, max_size=4),
)

FACTORY = EnvelopeFactory(deployment="example-prod", crawlio_version="0.1.0")

SPLIT_SIZES = [
    pytest.param(1, [1], id="one-object"),
    pytest.param(50, [50], id="exactly-the-limit"),
    pytest.param(51, [50, 1], id="one-over-the-limit"),
    pytest.param(100, [50, 50], id="two-full-announcements"),
    pytest.param(101, [50, 50, 1], id="two-full-announcements-and-one-more"),
    pytest.param(120, [50, 50, 20], id="three-announcements"),
]
OBJECTS_FOR_THREE_ANNOUNCEMENTS = numbered_objects(120)
SHUFFLED_OBJECTS = st.permutations(OBJECTS_FOR_THREE_ANNOUNCEMENTS)
DUPLICATE_OBJECT_PAIRS = [
    pytest.param(FIRST_OBJECT, FIRST_OBJECT, id="same-object-twice"),
    pytest.param(
        FIRST_OBJECT,
        registered(version_of(), RecordCount.unknown()),
        id="other-record-count",
    ),
    pytest.param(FIRST_OBJECT, registered(version_of(size=1)), id="other-size"),
    pytest.param(
        FIRST_OBJECT,
        registered(version_of(sequencer="0066")),
        id="other-sequencer",
    ),
    pytest.param(
        FIRST_OBJECT, registered(version_of(etag='"abc123"')), id="quoted-etag"
    ),
    pytest.param(
        FIRST_OBJECT, registered(version_of(version_id="null")), id="null-version-id"
    ),
    pytest.param(
        registered(version_of(version_id=VERSION_ID)),
        registered(version_of(etag="def456", size=7, version_id=VERSION_ID)),
        id="same-version-id-other-etag-and-size",
    ),
    pytest.param(
        registered(version_of(checksum=SHA256_CHECKSUM)),
        registered(version_of(etag="def456", checksum=SHA256_CHECKSUM)),
        id="same-sha256-other-etag",
    ),
]
DISTINCT_OBJECT_PAIRS = [
    pytest.param(
        FIRST_OBJECT, registered(version_of(etag="def456")), id="same-key-other-etag"
    ),
    pytest.param(
        FIRST_OBJECT, registered(version_of(SECOND_KEY)), id="other-key-same-etag"
    ),
    pytest.param(
        FIRST_OBJECT,
        registered(version_of(version_id=VERSION_ID)),
        id="same-key-version-id-and-etag-only",
    ),
    pytest.param(
        registered(version_of(version_id=VERSION_ID)),
        registered(version_of(version_id=OTHER_VERSION_ID)),
        id="same-key-two-version-ids",
    ),
    pytest.param(
        FIRST_OBJECT,
        registered(version_of(checksum=SHA256_CHECKSUM)),
        id="same-key-etag-only-and-sha256",
    ),
]
DUPLICATE_AT_BATCH_EDGES = [
    pytest.param(50, 49, id="50-objects-copying-index-49"),
    pytest.param(51, 49, id="51-objects-copying-index-49"),
    pytest.param(51, 50, id="51-objects-copying-index-50"),
    pytest.param(100, 99, id="100-objects-copying-index-99"),
    pytest.param(101, 49, id="101-objects-copying-index-49"),
    pytest.param(101, 99, id="101-objects-copying-index-99"),
    pytest.param(101, 100, id="101-objects-copying-index-100"),
]
SAME_KEY_SPLIT_SIZES = [
    pytest.param(51, [50, 1], id="one-over-the-limit"),
    pytest.param(101, [50, 50, 1], id="two-full-announcements-and-one-more"),
]


def duplicate_of(item: RegisteredObject) -> RegisteredObject:
    return registered(
        replace(item.version, size=item.version.size + 1, sequencer="0066"),
        RecordCount.estimated(9),
    )


def generations_of_one_key(count: int) -> list[RegisteredObject]:
    return [registered(version_of(etag=f"etag-{index:03d}")) for index in range(count)]


def nested_detail() -> dict[str, object]:
    return {
        "partition": {"year": "2026", "month": "10"},
        "location": LOCATION_URI,
        "objects": [
            {"key": DATA_KEY, "size": 1024, "tags": ["a", "b"]},
            {"key": SECOND_KEY, "size": 2048, "tags": []},
        ],
    }


def envelope_with_detail(detail: Mapping[str, object]) -> Envelope:
    return replace(ENVELOPE, detail=detail)


def nested_payload() -> dict[str, object]:
    return {**ENVELOPE_DICT, "detail": nested_detail()}


def nested_list(container: Mapping[str, object], key: str) -> list[object]:
    value = container[key]
    assert isinstance(value, list)

    return value


def nested_mapping(container: Mapping[str, object], key: str) -> dict[str, object]:
    value = container[key]
    assert isinstance(value, dict)

    return value


def wipe_mutable_containers(value: object) -> None:
    if isinstance(value, Mapping):
        children = list(value.values())
    elif isinstance(value, Sequence) and not isinstance(value, str):
        children = list(value)
    else:
        return
    for child in children:
        wipe_mutable_containers(child)
    if isinstance(value, MutableMapping | MutableSequence):
        value.clear()


class TestEventVocabulary:
    @pytest.mark.parametrize(
        ("member", "text"),
        [
            (EventType.PARTITION_AVAILABLE, "PartitionAvailable"),
            (EventType.SCHEMA_CHANGED, "SchemaChanged"),
            (EventType.SCHEMA_CHANGE_PROPOSED, "SchemaChangeProposed"),
            (EventType.SCHEMA_QUARANTINED, "SchemaQuarantined"),
            (EventType.OBJECT_REJECTED, "ObjectRejected"),
            (EventType.PARTITION_EMPTY_CANDIDATE, "PartitionEmptyCandidate"),
            (EventType.PARTITION_REMOVED, "PartitionRemoved"),
            (EventType.LAYOUT_VIOLATION, "LayoutViolation"),
        ],
    )
    def test_event_types_serialise_to_their_names(
        self, member: EventType, text: str
    ) -> None:
        assert str(member) == text
        assert EventType(text) is member

    def test_event_types_are_a_closed_set_of_eight(self) -> None:
        assert len(EventType) == 8

    @pytest.mark.parametrize(
        ("member", "text"),
        [
            (EventOrigin.NOTIFICATION, "notification"),
            (EventOrigin.RECONCILE, "reconcile"),
            (EventOrigin.OPERATOR, "operator"),
        ],
    )
    def test_event_origins_serialise_to_their_values(
        self, member: EventOrigin, text: str
    ) -> None:
        assert str(member) == text
        assert EventOrigin(text) is member

    def test_event_origins_are_a_closed_set_of_three(self) -> None:
        assert len(EventOrigin) == 3

    @pytest.mark.parametrize(
        ("member", "text"),
        [
            (SchemaChangeCause.INGEST, "ingest"),
            (SchemaChangeCause.BOOTSTRAP, "bootstrap"),
            (SchemaChangeCause.REFRESH, "refresh"),
            (SchemaChangeCause.ROLLBACK, "rollback"),
        ],
    )
    def test_schema_change_causes_serialise_to_their_values(
        self, member: SchemaChangeCause, text: str
    ) -> None:
        assert str(member) == text
        assert SchemaChangeCause(text) is member

    def test_schema_change_causes_are_a_closed_set_of_four(self) -> None:
        assert len(SchemaChangeCause) == 4

    def test_quarantine_reasons_serialise_to_their_values(self) -> None:
        assert str(QuarantineReason.TABLE_MISSING) == "tableMissing"
        assert QuarantineReason("tableMissing") is QuarantineReason.TABLE_MISSING

    def test_quarantine_reasons_are_a_closed_set_of_one(self) -> None:
        assert len(QuarantineReason) == 1

    def test_rejection_reasons_serialise_to_their_values(self) -> None:
        assert str(RejectionReason.CHECKSUM_MISSING) == "checksumMissing"
        assert RejectionReason("checksumMissing") is RejectionReason.CHECKSUM_MISSING


class TestEventContract:
    @pytest.mark.parametrize(
        ("event", "expected"),
        EVENT_TYPES,
        ids=[type(e).__name__ for e, _ in EVENT_TYPES],
    )
    def test_declares_its_event_type_on_class_and_instance(
        self, event: DomainEvent, expected: EventType
    ) -> None:
        assert event.type is expected
        assert type(event).type is expected

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_exposes_the_table_it_belongs_to(self, event: DomainEvent) -> None:
        assert event.table == INVENTORY

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_keeps_an_aware_occurrence_unchanged(self, event: DomainEvent) -> None:
        moved = replace(event, occurred_at=OCCURRED_AT_MINUS_FIVE)

        assert moved.occurred_at == OCCURRED_AT_MINUS_FIVE
        assert moved.occurred_at.utcoffset() == timedelta(hours=-5)

    @pytest.mark.parametrize("occurred_at", NAIVE_OCCURRENCES)
    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_rejects_a_naive_occurrence(
        self, event: DomainEvent, occurred_at: datetime
    ) -> None:
        with pytest.raises(EventError):
            replace(event, occurred_at=occurred_at)

    @pytest.mark.parametrize("blank", BLANKS)
    @pytest.mark.parametrize("event", CHANGE_ID_PARAMS)
    def test_rejects_a_blank_change_id(
        self,
        event: SchemaChanged | SchemaChangeProposed | SchemaQuarantined,
        blank: str,
    ) -> None:
        with pytest.raises(EventError):
            replace(event, change_id=blank)

    @pytest.mark.parametrize("blank", BLANKS)
    @pytest.mark.parametrize("event", REASON_PARAMS)
    def test_rejects_a_blank_reason(
        self,
        event: ObjectRejected | PartitionRemoved | LayoutViolation,
        blank: str,
    ) -> None:
        with pytest.raises(EventError):
            replace(event, reason=blank)

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_detail_is_json_ready(self, event: DomainEvent) -> None:
        detail = event.detail()

        assert json.loads(json.dumps(detail)) == detail

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_cannot_be_modified(self, event: DomainEvent) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(event, "occurred_at", LATER)

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_carries_no_instance_dictionary(self, event: DomainEvent) -> None:
        assert not hasattr(event, "__dict__")


class TestEventId:
    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_is_a_lowercase_sha256_hex_digest(self, event: DomainEvent) -> None:
        assert re.fullmatch(r"[0-9a-f]{64}", event.event_id)

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_is_the_same_for_equal_events(self, event: DomainEvent) -> None:
        equal_event = replace(event)

        assert equal_event == event
        assert equal_event.event_id == event.event_id

    def test_differs_between_event_types_sharing_identifying_fields(self) -> None:
        identifiers = {event.event_id for event in EVENTS}

        assert len(identifiers) == len(EVENTS)

    @pytest.mark.parametrize(("event", "in_shadow_table"), SHADOW_PAIRS)
    def test_differs_for_the_same_event_in_another_table(
        self, event: DomainEvent, in_shadow_table: DomainEvent
    ) -> None:
        assert in_shadow_table.table == SHADOW_INVENTORY
        assert in_shadow_table.event_id != event.event_id

    @pytest.mark.parametrize(("event", "changed"), NON_IDENTIFYING_CHANGES)
    def test_ignores_fields_that_do_not_identify_the_event(
        self, event: DomainEvent, changed: DomainEvent
    ) -> None:
        assert changed != event
        assert changed.event_id == event.event_id

    @pytest.mark.parametrize(
        "event",
        [
            pytest.param(PARTITION_EMPTY_CANDIDATE, id="PartitionEmptyCandidate"),
            pytest.param(PARTITION_REMOVED, id="PartitionRemoved"),
        ],
    )
    def test_identifies_an_occurrence_by_its_instant_not_its_offset(
        self, event: PartitionEmptyCandidate | PartitionRemoved
    ) -> None:
        in_another_offset = replace(event, occurred_at=OCCURRED_AT_MINUS_FIVE)

        assert in_another_offset.event_id == event.event_id

    @pytest.mark.parametrize(("event", "changed"), IDENTIFYING_CHANGES)
    def test_changes_with_every_identifying_field(
        self, event: DomainEvent, changed: DomainEvent
    ) -> None:
        assert changed.event_id != event.event_id

    @pytest.mark.parametrize(("observed", "other"), SEQUENCER_VARIANTS)
    def test_hashes_the_typed_generation_whatever_the_sequencer(
        self, observed: DomainEvent, other: DomainEvent
    ) -> None:
        assert other.event_id == observed.event_id

    @pytest.mark.parametrize("build", OBJECT_EVENT_BUILDERS)
    def test_differs_between_the_version_id_and_the_etag_only_version_of_an_object(
        self, build: ObjectEventOver
    ) -> None:
        etag_only = build(version_of())
        versioned = build(version_of(version_id=VERSION_ID))

        assert versioned.event_id != etag_only.event_id

    @pytest.mark.parametrize(("first", "second"), DIFFERENT_GENERATION_PAIRS)
    @pytest.mark.parametrize("build", OBJECT_EVENT_BUILDERS)
    def test_differs_between_object_versions_of_different_generations(
        self, build: ObjectEventOver, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        assert build(first).event_id != build(second).event_id

    @pytest.mark.parametrize(("first", "second"), SAME_GENERATION_PAIRS)
    @pytest.mark.parametrize("build", OBJECT_EVENT_BUILDERS)
    def test_ignores_what_is_not_part_of_the_object_generation(
        self, build: ObjectEventOver, first: ObjectVersion, second: ObjectVersion
    ) -> None:
        assert build(first).event_id == build(second).event_id

    @pytest.mark.parametrize(("quoted", "unquoted"), QUOTED_ETAG_VARIANTS)
    def test_ignores_the_quoting_of_etags(
        self, quoted: DomainEvent, unquoted: DomainEvent
    ) -> None:
        assert quoted.event_id == unquoted.event_id

    @pytest.mark.parametrize("describe", CHANGE_DESCRIBERS)
    def test_ignores_the_kinds_of_the_changes_a_schema_event_describes(
        self, describe: SchemaEventOver
    ) -> None:
        identifiers = {
            describe((SchemaChange(kind, "discount"),)).event_id
            for kind, _ in CHANGE_KIND_CONFIG_NAMES
        }

        assert identifiers == {describe(CHANGES).event_id}

    @given(objects=st.permutations([FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT]))
    def test_ignores_the_order_of_registered_objects(
        self, objects: list[RegisteredObject]
    ) -> None:
        original = available_with(FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT)

        assert available_with(*objects).event_id == original.event_id

    @pytest.mark.parametrize(("shifted", "original"), SHIFTED_BOUNDARY_PAIRS)
    def test_keeps_key_and_generation_boundaries_unambiguous(
        self, shifted: DomainEvent, original: DomainEvent
    ) -> None:
        assert shifted.event_id != original.event_id

    @pytest.mark.parametrize(("event", "expected_id"), PINNED_EVENT_IDS)
    def test_is_stable_across_processes_and_releases(
        self, event: DomainEvent, expected_id: str
    ) -> None:
        assert event.event_id == expected_id

    def test_keeps_change_ids_with_special_characters_distinct(self) -> None:
        identifiers = {
            replace(SCHEMA_CHANGED, change_id=change_id).event_id
            for change_id in AWKWARD_CHANGE_IDS
        }

        assert len(identifiers) == len(AWKWARD_CHANGE_IDS)

    def test_ignores_the_order_of_versions_of_the_same_object(self) -> None:
        older = registered(version_of(etag="abc123"))
        newer = registered(version_of(etag="def456"))

        assert available_with(older, newer).event_id == (
            available_with(newer, older).event_id
        )

    def test_never_shares_an_id_between_distinct_partition_values(self) -> None:
        all_values = list(product(DELIMITER_HEAVY_SEGMENTS, repeat=2))

        identifiers = {available_in(values).event_id for values in all_values}

        assert len(identifiers) == len(all_values)


class TestPartitionAvailable:
    def test_detail_describes_the_partition_location_and_object(self) -> None:
        assert PARTITION_AVAILABLE.detail() == {
            "partition": {"year": "2026", "month": "10"},
            "location": LOCATION_URI,
            "objects": [
                {
                    "key": DATA_KEY,
                    "size": 1024,
                    "etag": "abc123",
                    "versionId": None,
                    "recordCount": 500,
                    "recordCountQuality": "exact",
                }
            ],
        }

    def test_detail_lists_objects_in_the_given_order_with_every_count_quality(
        self,
    ) -> None:
        available = available_with(SECOND_OBJECT, THIRD_OBJECT, FIRST_OBJECT)

        assert available.detail()["objects"] == [
            {
                "key": SECOND_KEY,
                "size": 2048,
                "etag": "def456",
                "versionId": None,
                "recordCount": 700,
                "recordCountQuality": "estimated",
            },
            {
                "key": THIRD_KEY,
                "size": 4096,
                "etag": "0a9b8c",
                "versionId": None,
                "recordCount": None,
                "recordCountQuality": "unknown",
            },
            {
                "key": DATA_KEY,
                "size": 1024,
                "etag": "abc123",
                "versionId": None,
                "recordCount": 500,
                "recordCountQuality": "exact",
            },
        ]

    def test_detail_carries_the_version_id_of_a_versioned_object(self) -> None:
        available = available_over(version_of(version_id=VERSION_ID))

        assert available.detail()["objects"] == [
            {
                "key": DATA_KEY,
                "size": 1024,
                "etag": "abc123",
                "versionId": VERSION_ID,
                "recordCount": 500,
                "recordCountQuality": "exact",
            }
        ]

    def test_detail_carries_the_version_id_of_a_versioned_object_with_a_checksum(
        self,
    ) -> None:
        available = available_over(VERSIONED_VERSION)

        assert version_ids_in(available.detail()) == [VERSION_ID]

    def test_detail_reports_a_null_version_id_as_no_version_id(self) -> None:
        available = available_over(version_of(version_id="null"))

        assert version_ids_in(available.detail()) == [None]

    def test_detail_lists_each_object_with_its_own_version_id(self) -> None:
        available = available_with(
            registered(version_of(DATA_KEY, version_id=VERSION_ID)),
            registered(version_of(SECOND_KEY)),
            registered(version_of(THIRD_KEY, version_id=OTHER_VERSION_ID)),
        )

        assert version_ids_in(available.detail()) == [
            VERSION_ID,
            None,
            OTHER_VERSION_ID,
        ]

    def test_detail_lists_the_object_fields_in_a_fixed_order(self) -> None:
        objects = available_over(version_of(version_id=VERSION_ID)).detail()["objects"]

        assert isinstance(objects, list)
        assert list(objects[0]) == [
            "key",
            "size",
            "etag",
            "versionId",
            "recordCount",
            "recordCountQuality",
        ]

    def test_exposes_the_table_of_its_partition(self) -> None:
        assert replace(PARTITION_AVAILABLE, partition=SHADOW_PARTITION).table == (
            SHADOW_INVENTORY
        )

    def test_rejects_an_empty_object_list(self) -> None:
        with pytest.raises(EventError):
            available_with()

    @pytest.mark.parametrize(
        "outsider",
        [
            pytest.param(registered(version_of(RATES_KEY)), id="other-prefix"),
            pytest.param(
                registered(
                    ObjectVersion(ObjectKey("other-lake", DATA_KEY), 1024, "abc123")
                ),
                id="other-bucket",
            ),
        ],
    )
    def test_rejects_objects_outside_the_location(
        self, outsider: RegisteredObject
    ) -> None:
        with pytest.raises(EventError):
            available_with(FIRST_OBJECT, outsider)

    def test_lists_at_most_fifty_objects(self) -> None:
        assert PartitionAvailable.MAX_OBJECTS == 50
        assert "MAX_OBJECTS" not in signature(PartitionAvailable).parameters

    def test_accepts_exactly_the_most_objects_it_may_list(self) -> None:
        objects = numbered_objects(PartitionAvailable.MAX_OBJECTS)

        assert available_with(*objects).objects == tuple(objects)

    def test_rejects_one_object_more_than_it_may_list(self) -> None:
        objects = numbered_objects(PartitionAvailable.MAX_OBJECTS + 1)

        with pytest.raises(EventError):
            available_with(*objects)

    @pytest.mark.parametrize(("first", "second"), DUPLICATE_OBJECT_PAIRS)
    def test_rejects_two_objects_with_the_same_identity(
        self, first: RegisteredObject, second: RegisteredObject
    ) -> None:
        with pytest.raises(EventError):
            available_with(first, SECOND_OBJECT, second)

    @pytest.mark.parametrize(("first", "second"), DISTINCT_OBJECT_PAIRS)
    def test_accepts_objects_that_differ_in_key_or_generation(
        self, first: RegisteredObject, second: RegisteredObject
    ) -> None:
        assert available_with(first, second).objects == (first, second)

    @pytest.mark.parametrize("listed", [FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT])
    def test_announces_the_version_of_each_object_it_lists(
        self, listed: RegisteredObject
    ) -> None:
        available = available_with(FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT)

        assert available.announces(listed.version)

    def test_announces_a_listed_version_whatever_the_sequencer(self) -> None:
        available = available_with(SEQUENCED_OBJECT, SECOND_OBJECT)

        assert available.announces(version_of())
        assert available.announces(version_of(sequencer="0066"))

    def test_announces_a_listed_version_id_whatever_the_size_and_the_checksum(
        self,
    ) -> None:
        available = available_with(registered(version_of(version_id=VERSION_ID)))

        assert available.announces(
            version_of(version_id=VERSION_ID, size=1, checksum=SHA256_CHECKSUM)
        )

    @pytest.mark.parametrize(
        "unlisted",
        [
            pytest.param(version_of(RATES_KEY), id="other-key"),
            pytest.param(version_of(etag="def456"), id="other-generation"),
            pytest.param(
                version_of(version_id=VERSION_ID),
                id="version-id-generation-of-a-listed-etag",
            ),
            pytest.param(THIRD_OBJECT.version, id="object-of-another-key"),
        ],
    )
    def test_does_not_announce_a_version_it_does_not_list(
        self, unlisted: ObjectVersion
    ) -> None:
        available = available_with(FIRST_OBJECT, SECOND_OBJECT)

        assert not available.announces(unlisted)


class TestPartitionAvailableAnnouncements:
    def test_rejects_no_objects(self) -> None:
        with pytest.raises(EventError):
            announced([])

    @pytest.mark.parametrize(("count", "sizes"), SPLIT_SIZES)
    def test_splits_objects_into_announcements_of_at_most_the_limit(
        self, count: int, sizes: list[int]
    ) -> None:
        announcements = announced(numbered_objects(count))

        assert [len(event.objects) for event in announcements] == sizes

    @pytest.mark.parametrize("count", [1, 50, 51, 120])
    def test_lists_every_object_exactly_once_ordered_by_key_across_announcements(
        self, count: int
    ) -> None:
        in_reverse = list(reversed(numbered_objects(count)))

        announcements = announced(in_reverse)

        assert listed_objects(announcements) == numbered_objects(count)

    @pytest.mark.parametrize("count", [1, 50, 51, 101])
    def test_every_announcement_carries_the_version_ids_of_its_own_objects(
        self, count: int
    ) -> None:
        objects = versioned_objects(count)
        version_ids = [item.version.version_id for item in objects]

        announcements = announced(list(reversed(objects)))

        assert [version_ids_in(event.detail()) for event in announcements] == [
            list(batch)
            for batch in batched(
                version_ids, PartitionAvailable.MAX_OBJECTS, strict=False
            )
        ]

    def test_orders_the_versions_of_one_key_by_generation(self) -> None:
        older = registered(version_of(etag="0a9b8c"))
        middle = registered(version_of(etag="abc123"))
        newer = registered(version_of(etag="def456"))

        announcements = announced([newer, older, middle])

        assert announcements == (available_with(older, middle, newer),)

    def test_orders_objects_by_key_whatever_the_input_order(self) -> None:
        announcements = announced([THIRD_OBJECT, FIRST_OBJECT, SECOND_OBJECT])

        assert announcements == (
            available_with(FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT),
        )

    def test_shares_partition_location_and_occurrence_across_announcements(
        self,
    ) -> None:
        announcements = announced(OBJECTS_FOR_THREE_ANNOUNCEMENTS)

        assert {event.partition for event in announcements} == {PARTITION}
        assert {event.location for event in announcements} == {LOCATION}
        assert {event.occurred_at for event in announcements} == {OCCURRED_AT}

    def test_gives_every_announcement_its_own_event_id(self) -> None:
        announcements = announced(OBJECTS_FOR_THREE_ANNOUNCEMENTS)

        assert len({event.event_id for event in announcements}) == len(announcements)

    @given(shuffled=SHUFFLED_OBJECTS)
    def test_announces_the_same_objects_identically_whatever_the_input_order(
        self, shuffled: list[RegisteredObject]
    ) -> None:
        original = announced(OBJECTS_FOR_THREE_ANNOUNCEMENTS)

        reordered = announced(shuffled)

        assert reordered == original
        assert [event.event_id for event in reordered] == [
            event.event_id for event in original
        ]

    def test_announces_each_object_in_exactly_one_announcement(self) -> None:
        announcements = announced(OBJECTS_FOR_THREE_ANNOUNCEMENTS)

        announcing_counts = {
            sum(event.announces(item.version) for event in announcements)
            for item in OBJECTS_FOR_THREE_ANNOUNCEMENTS
        }

        assert announcing_counts == {1}

    def test_rejects_objects_outside_the_location(self) -> None:
        outsider = registered(version_of(RATES_KEY))

        with pytest.raises(EventError):
            announced([FIRST_OBJECT, outsider])

    @pytest.mark.parametrize("occurred_at", NAIVE_OCCURRENCES)
    def test_rejects_a_naive_occurrence(self, occurred_at: datetime) -> None:
        with pytest.raises(EventError):
            PartitionAvailable.announcements(
                PARTITION, LOCATION, [FIRST_OBJECT], occurred_at
            )

    @pytest.mark.parametrize(("first", "second"), DUPLICATE_OBJECT_PAIRS)
    def test_rejects_two_objects_with_the_same_identity(
        self, first: RegisteredObject, second: RegisteredObject
    ) -> None:
        with pytest.raises(EventError):
            announced([first, SECOND_OBJECT, second])

    @pytest.mark.parametrize(("count", "index"), DUPLICATE_AT_BATCH_EDGES)
    def test_rejects_a_duplicate_wherever_it_falls_among_the_announcements(
        self, count: int, index: int
    ) -> None:
        objects = numbered_objects(count)

        with pytest.raises(EventError):
            announced([*objects, duplicate_of(objects[index])])

    @pytest.mark.parametrize(("count", "sizes"), SAME_KEY_SPLIT_SIZES)
    def test_announces_every_generation_of_one_key_exactly_once(
        self, count: int, sizes: list[int]
    ) -> None:
        generations = generations_of_one_key(count)

        announcements = announced(list(reversed(generations)))

        assert [len(event.objects) for event in announcements] == sizes
        assert listed_objects(announcements) == generations
        assert {
            sum(event.announces(item.version) for event in announcements)
            for item in generations
        } == {1}


class TestChangeKindConfigName:
    @pytest.mark.parametrize(("kind", "name"), CHANGE_KIND_CONFIG_NAMES)
    def test_is_the_camel_case_name_the_config_uses(
        self, kind: ChangeKind, name: str
    ) -> None:
        assert kind.config_name == name

    def test_covers_exactly_the_names_the_config_accepts(self) -> None:
        names = {kind.config_name for kind in ChangeKind}

        assert names == set(get_args(ChangeKindName))


class TestSchemaChanged:
    def test_detail_describes_the_changes_the_cause_and_both_fingerprints(
        self,
    ) -> None:
        assert SCHEMA_CHANGED.detail() == {
            "changeId": "change-1",
            "changes": CHANGE_DETAILS,
            "previousFingerprint": "fingerprint-0",
            "fingerprint": "fingerprint-1",
            "cause": "ingest",
        }

    @pytest.mark.parametrize("cause", NON_BOOTSTRAP_CAUSES)
    def test_detail_reports_the_cause_by_its_value(
        self, cause: SchemaChangeCause
    ) -> None:
        described = replace(SCHEMA_CHANGED, cause=cause)

        assert described.detail()["cause"] == cause.value

    def test_detail_reports_a_missing_previous_fingerprint_as_null(self) -> None:
        bootstrap = replace(
            SCHEMA_CHANGED,
            changes=(ADDED_COLUMN,),
            previous_fingerprint=None,
            cause=SchemaChangeCause.BOOTSTRAP,
        )

        assert bootstrap.detail()["previousFingerprint"] is None
        assert bootstrap.detail()["cause"] == "bootstrap"

    def test_requires_a_cause(self) -> None:
        cause = signature(SchemaChanged).parameters["cause"]

        assert cause.default is Parameter.empty

    @pytest.mark.parametrize("blank", BLANKS)
    def test_rejects_a_blank_fingerprint(self, blank: str) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_CHANGED, fingerprint=blank)

    def test_rejects_an_empty_change_list(self) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_CHANGED, changes=())

    @pytest.mark.parametrize("cause", NON_BOOTSTRAP_CAUSES)
    def test_accepts_every_change_kind_unless_bootstrapping(
        self, cause: SchemaChangeCause
    ) -> None:
        every_kind = tuple(SchemaChange(kind, "discount") for kind in ChangeKind)

        described = replace(SCHEMA_CHANGED, changes=every_kind, cause=cause)

        assert described.changes == every_kind


class TestSchemaChangedCauseInvariants:
    def test_accepts_a_bootstrap_of_added_columns_without_a_previous_fingerprint(
        self,
    ) -> None:
        bootstrap = replace(
            SCHEMA_CHANGED,
            changes=(ADDED_COLUMN,),
            previous_fingerprint=None,
            cause=SchemaChangeCause.BOOTSTRAP,
        )

        assert bootstrap.cause is SchemaChangeCause.BOOTSTRAP
        assert bootstrap.previous_fingerprint is None

    def test_rejects_a_bootstrap_that_has_a_previous_fingerprint(self) -> None:
        with pytest.raises(EventError):
            replace(
                SCHEMA_CHANGED,
                changes=(ADDED_COLUMN,),
                previous_fingerprint="fingerprint-0",
                cause=SchemaChangeCause.BOOTSTRAP,
            )

    @pytest.mark.parametrize("cause", NON_BOOTSTRAP_CAUSES)
    def test_rejects_a_missing_previous_fingerprint_unless_bootstrapping(
        self, cause: SchemaChangeCause
    ) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_CHANGED, previous_fingerprint=None, cause=cause)

    @pytest.mark.parametrize(
        "kind", [kind for kind in ChangeKind if kind is not ChangeKind.COLUMN_ADDED]
    )
    def test_rejects_a_bootstrap_that_has_a_change_other_than_a_column_added(
        self, kind: ChangeKind
    ) -> None:
        with pytest.raises(EventError):
            replace(
                SCHEMA_CHANGED,
                changes=(ADDED_COLUMN, SchemaChange(kind, "legacy_code")),
                previous_fingerprint=None,
                cause=SchemaChangeCause.BOOTSTRAP,
            )

    def test_rejects_a_bootstrap_without_changes(self) -> None:
        with pytest.raises(EventError):
            replace(
                SCHEMA_CHANGED,
                changes=(),
                previous_fingerprint=None,
                cause=SchemaChangeCause.BOOTSTRAP,
            )


class TestSchemaChangedBootstrap:
    def test_describes_every_column_as_added_in_schema_order(self) -> None:
        assert BOOTSTRAP_SCHEMA_CHANGED.changes == BOOTSTRAP_CHANGES

    def test_follows_the_order_of_the_schema_columns(self) -> None:
        reversed_schema = Schema(tuple(reversed(BOOTSTRAP_SCHEMA.columns)))

        bootstrap = SchemaChanged.bootstrap(
            INVENTORY, "change-1", reversed_schema, "fingerprint-1", OCCURRED_AT
        )

        assert [change.path for change in bootstrap.changes] == [
            "tags",
            "quantity",
            "sku",
        ]

    def test_carries_the_table_change_id_fingerprint_and_occurrence(self) -> None:
        assert BOOTSTRAP_SCHEMA_CHANGED.table == INVENTORY
        assert BOOTSTRAP_SCHEMA_CHANGED.change_id == "change-1"
        assert BOOTSTRAP_SCHEMA_CHANGED.fingerprint == "fingerprint-1"
        assert BOOTSTRAP_SCHEMA_CHANGED.occurred_at == OCCURRED_AT

    def test_has_no_previous_fingerprint_and_the_bootstrap_cause(self) -> None:
        assert BOOTSTRAP_SCHEMA_CHANGED.previous_fingerprint is None
        assert BOOTSTRAP_SCHEMA_CHANGED.cause is SchemaChangeCause.BOOTSTRAP

    def test_detail_reports_added_columns_a_null_previous_fingerprint_and_cause(
        self,
    ) -> None:
        assert BOOTSTRAP_SCHEMA_CHANGED.detail() == {
            "changeId": "change-1",
            "changes": BOOTSTRAP_CHANGE_DETAILS,
            "previousFingerprint": None,
            "fingerprint": "fingerprint-1",
            "cause": "bootstrap",
        }

    def test_event_id_depends_only_on_the_table_and_the_change_id(self) -> None:
        other_schema = Schema((Column("sku", PrimitiveType("string")),))

        same_identity = SchemaChanged.bootstrap(
            INVENTORY, "change-1", other_schema, "fingerprint-2", LATER
        )

        assert same_identity.event_id == BOOTSTRAP_SCHEMA_CHANGED.event_id
        assert same_identity.event_id == SCHEMA_CHANGED.event_id

    def test_event_id_changes_with_the_change_id(self) -> None:
        other_change = SchemaChanged.bootstrap(
            INVENTORY, "change-2", BOOTSTRAP_SCHEMA, "fingerprint-1", OCCURRED_AT
        )

        assert other_change.event_id != BOOTSTRAP_SCHEMA_CHANGED.event_id

    def test_rejects_a_schema_without_columns(self) -> None:
        with pytest.raises(EventError):
            SchemaChanged.bootstrap(
                INVENTORY, "change-1", Schema(()), "fingerprint-1", OCCURRED_AT
            )


class TestChangeDetailKinds:
    @pytest.mark.parametrize(("kind", "name"), CHANGE_KIND_CONFIG_NAMES)
    def test_schema_changed_renders_each_change_kind_as_its_config_name(
        self, kind: ChangeKind, name: str
    ) -> None:
        change = SchemaChange(kind, "discount", None, PrimitiveType("double"))

        described = replace(SCHEMA_CHANGED, changes=(change,))

        assert described.detail()["changes"] == [
            {
                "kind": name,
                "path": "discount",
                "catalogType": None,
                "observedType": "double",
            }
        ]

    @pytest.mark.parametrize(("kind", "name"), CHANGE_KIND_CONFIG_NAMES)
    @pytest.mark.parametrize(("event", "action"), PROPOSAL_ACTIONS)
    def test_proposals_render_each_change_kind_as_its_config_name(
        self,
        event: SchemaChangeProposed | SchemaQuarantined,
        action: EvolutionAction,
        kind: ChangeKind,
        name: str,
    ) -> None:
        change = SchemaChange(kind, "discount", None, PrimitiveType("double"))

        described = replace(event, changes=(ResolvedChange(change, action, action),))

        assert described.detail()["changes"] == [
            {
                "kind": name,
                "path": "discount",
                "catalogType": None,
                "observedType": "double",
                "requested": action.value,
                "effective": action.value,
                "reason": None,
            }
        ]

    @pytest.mark.parametrize("describe", CHANGE_DESCRIBERS)
    def test_renders_exactly_the_kind_names_the_config_accepts(
        self, describe: SchemaEventOver
    ) -> None:
        every_kind = tuple(SchemaChange(kind, "discount") for kind in ChangeKind)

        described = describe(every_kind)

        assert rendered_kinds(described) == set(get_args(ChangeKindName))


class TestSchemaChangeLists:
    @pytest.mark.parametrize(("describe", "event_type"), EMPTY_CHANGE_PARAMS)
    def test_rejects_an_empty_change_list_naming_the_event(
        self, describe: SchemaEventOver, event_type: EventType
    ) -> None:
        with pytest.raises(EventError, match=rf"\b{event_type.value}\b"):
            describe(())


class TestObjectSequencerAsMetadata:
    @pytest.mark.parametrize(
        ("sequenced", "plain"), [*SEQUENCER_VARIANTS, *SEQUENCED_SAMPLE_PAIRS]
    )
    def test_detail_does_not_publish_the_sequencer(
        self, sequenced: DomainEvent, plain: DomainEvent
    ) -> None:
        assert sequenced.detail() == plain.detail()


class TestObjectGenerationAsMetadata:
    @pytest.mark.parametrize(("versioned", "plain"), VERSIONED_PAIRS)
    def test_detail_does_not_publish_the_version_id_or_the_checksum(
        self, versioned: DomainEvent, plain: DomainEvent
    ) -> None:
        assert versioned.detail() == plain.detail()

    @pytest.mark.parametrize("version_id", [None, VERSION_ID])
    @pytest.mark.parametrize("checksum", [SHA256_CHECKSUM, COMPOSITE_CHECKSUM])
    @pytest.mark.parametrize("build", OBJECT_EVENT_BUILDERS)
    def test_detail_never_publishes_a_checksum(
        self,
        build: ObjectEventOver,
        checksum: ObjectChecksum,
        version_id: str | None,
    ) -> None:
        checksummed = build(version_of(version_id=version_id, checksum=checksum))
        unchecksummed = build(version_of(version_id=version_id))

        assert checksummed.detail() == unchecksummed.detail()


class TestWriteOrdinal:
    @pytest.mark.parametrize("carrier", DEFAULT_ORDINAL_CARRIERS)
    def test_defaults_to_zero(self, carrier: RegisteredObject | ObjectRejected) -> None:
        assert carrier.write_ordinal == 0

    @pytest.mark.parametrize("write_ordinal", [0, 1, 2, 10])
    @pytest.mark.parametrize("carry", ORDINAL_CARRIERS)
    def test_keeps_the_ordinal_it_is_given(
        self, carry: OrdinalCarrierAt, write_ordinal: int
    ) -> None:
        assert carry(write_ordinal).write_ordinal == write_ordinal

    @pytest.mark.parametrize("write_ordinal", [-1, -2, -10])
    @pytest.mark.parametrize("carry", ORDINAL_CARRIERS)
    def test_rejects_a_negative_ordinal(
        self, carry: OrdinalCarrierAt, write_ordinal: int
    ) -> None:
        with pytest.raises(EventError):
            carry(write_ordinal)

    @pytest.mark.parametrize("write_ordinal", [True, False])
    @pytest.mark.parametrize("carry", ORDINAL_CARRIERS)
    def test_rejects_a_boolean_ordinal(
        self, carry: OrdinalCarrierAt, write_ordinal: bool
    ) -> None:
        with pytest.raises(EventError):
            carry(write_ordinal)

    @pytest.mark.parametrize("write_ordinal", NON_INTEGER_ORDINALS)
    @pytest.mark.parametrize("carry", ORDINAL_CARRIERS)
    def test_rejects_an_ordinal_that_is_not_an_integer(
        self, carry: OrdinalCarrierAt, write_ordinal: object
    ) -> None:
        with pytest.raises(EventError):
            carry(write_ordinal)


class TestEventIdWithWriteOrdinal:
    @pytest.mark.parametrize("version", GENERATION_KINDS)
    @pytest.mark.parametrize(("plain", "at"), REWRITABLE_EVENT_PAIRS)
    def test_ordinal_zero_keeps_the_id_of_an_object_that_was_never_rewritten(
        self,
        plain: RewritableEventOver,
        at: RewritableEventAt,
        version: ObjectVersion,
    ) -> None:
        assert at(version, 0).event_id == plain(version).event_id

    @pytest.mark.parametrize(
        ("at", "version", "write_ordinal", "expected_id"), PINNED_REWRITE_IDS
    )
    def test_is_stable_across_processes_and_releases(
        self,
        at: RewritableEventAt,
        version: ObjectVersion,
        write_ordinal: int,
        expected_id: str,
    ) -> None:
        assert at(version, write_ordinal).event_id == expected_id

    @pytest.mark.parametrize("version", GENERATION_KINDS)
    @pytest.mark.parametrize("at", REWRITABLE_EVENTS_AT)
    def test_differs_for_every_ordinal(
        self, at: RewritableEventAt, version: ObjectVersion
    ) -> None:
        ordinals = range(12)

        identifiers = {
            at(version, write_ordinal).event_id for write_ordinal in ordinals
        }

        assert len(identifiers) == len(ordinals)

    @pytest.mark.parametrize("version", GENERATION_KINDS)
    @pytest.mark.parametrize("at", REWRITABLE_EVENTS_AT)
    def test_is_the_same_for_the_same_ordinal(
        self, at: RewritableEventAt, version: ObjectVersion
    ) -> None:
        assert at(version, 3).event_id == at(version, 3).event_id

    @pytest.mark.parametrize("write_ordinal", [1, 2, 10])
    @pytest.mark.parametrize("ending_with", GENERATIONS_ENDING_WITH)
    @pytest.mark.parametrize(("plain", "at"), REWRITABLE_EVENT_PAIRS)
    def test_ordinal_is_the_id_of_the_generation_followed_by_hash_w_and_the_ordinal(
        self,
        plain: RewritableEventOver,
        at: RewritableEventAt,
        ending_with: GenerationEndingWith,
        write_ordinal: int,
    ) -> None:
        rewritten = at(ending_with(""), write_ordinal)

        suffixed = plain(ending_with(f"#w{write_ordinal}"))

        assert rewritten.event_id == suffixed.event_id


class TestPartitionAvailableWithRewrittenObjects:
    def test_is_stable_when_no_object_was_rewritten(self) -> None:
        available = available_with(FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT)

        assert available.event_id == UNREWRITTEN_PARTITION_ID

    def test_is_stable_when_one_object_was_rewritten(self) -> None:
        available = available_with(
            FIRST_OBJECT, rewrite(SECOND_OBJECT, 2), THIRD_OBJECT
        )

        assert available.event_id == PARTITION_ID_WITH_SECOND_OBJECT_AT_ORDINAL_TWO

    @pytest.mark.parametrize("index", [0, 1, 2])
    def test_id_changes_with_the_ordinal_of_any_one_object(self, index: int) -> None:
        objects = [FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT]
        original = available_with(*objects)
        objects[index] = rewrite(objects[index], 1)

        rewritten = available_with(*objects)

        assert rewritten.event_id != original.event_id

    def test_id_changes_when_the_ordinal_of_one_object_changes_again(self) -> None:
        once = available_with(FIRST_OBJECT, rewrite(SECOND_OBJECT, 1))
        twice = available_with(FIRST_OBJECT, rewrite(SECOND_OBJECT, 2))

        assert twice.event_id != once.event_id

    def test_id_follows_the_ordinal_to_the_object_it_belongs_to(self) -> None:
        first_rewritten = available_with(rewrite(FIRST_OBJECT, 1), SECOND_OBJECT)
        second_rewritten = available_with(FIRST_OBJECT, rewrite(SECOND_OBJECT, 1))

        assert first_rewritten.event_id != second_rewritten.event_id

    @pytest.mark.parametrize("order", OBJECT_ORDERS)
    def test_id_ignores_the_order_of_objects_with_different_ordinals(
        self, order: tuple[int, int, int]
    ) -> None:
        objects = [FIRST_OBJECT, rewrite(SECOND_OBJECT, 1), rewrite(THIRD_OBJECT, 2)]
        original = available_with(*objects)

        reordered = available_with(*(objects[index] for index in order))

        assert reordered.event_id == original.event_id

    def test_id_ignores_the_order_of_two_generations_of_one_object_with_ordinals(
        self,
    ) -> None:
        older = rewrite(registered(version_of(etag="abc123")), 1)
        newer = registered(version_of(etag="def456"))

        assert available_with(older, newer).event_id == (
            available_with(newer, older).event_id
        )

    @pytest.mark.parametrize(
        ("first_ordinal", "second_ordinal"), ORDINAL_PAIRS_OF_ONE_OBJECT
    )
    def test_rejects_one_object_listed_twice_with_different_ordinals(
        self, first_ordinal: int, second_ordinal: int
    ) -> None:
        first = rewrite(FIRST_OBJECT, first_ordinal)
        second = rewrite(
            registered(version_of(size=1, sequencer="0066")), second_ordinal
        )

        with pytest.raises(EventError):
            available_with(first, SECOND_OBJECT, second)

    @pytest.mark.parametrize(
        ("first_ordinal", "second_ordinal"), ORDINAL_PAIRS_OF_ONE_OBJECT
    )
    def test_announcements_reject_one_object_listed_twice_with_different_ordinals(
        self, first_ordinal: int, second_ordinal: int
    ) -> None:
        first = rewrite(FIRST_OBJECT, first_ordinal)
        second = rewrite(
            registered(version_of(size=1, sequencer="0066")), second_ordinal
        )

        with pytest.raises(EventError):
            announced([first, SECOND_OBJECT, second])


class TestWriteOrdinalAsMetadata:
    @pytest.mark.parametrize("write_ordinal", [1, 2])
    @pytest.mark.parametrize("version", GENERATION_KINDS)
    @pytest.mark.parametrize(("plain", "at"), REWRITABLE_EVENT_PAIRS)
    def test_detail_does_not_publish_the_write_ordinal(
        self,
        plain: RewritableEventOver,
        at: RewritableEventAt,
        version: ObjectVersion,
        write_ordinal: int,
    ) -> None:
        assert at(version, write_ordinal).detail() == plain(version).detail()

    def test_partition_detail_does_not_publish_the_ordinals_of_its_objects(
        self,
    ) -> None:
        rewritten = available_with(
            FIRST_OBJECT, rewrite(SECOND_OBJECT, 2), rewrite(THIRD_OBJECT, 1)
        )
        original = available_with(FIRST_OBJECT, SECOND_OBJECT, THIRD_OBJECT)

        assert rewritten.detail() == original.detail()

    @pytest.mark.parametrize("at", REWRITABLE_EVENTS_AT)
    def test_wrapped_event_carries_the_rewrite_id_and_the_unchanged_detail(
        self, at: RewritableEventAt
    ) -> None:
        rewritten = at(version_of(), 2)

        envelope = FACTORY.wrap(
            rewritten,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.RECONCILE,
            correlation_id="message-1",
        )

        assert envelope.id == rewritten.event_id
        assert envelope.id != at(version_of(), 0).event_id
        assert envelope.detail == at(version_of(), 0).detail()


class TestSchemaProposals:
    def test_a_proposal_detail_describes_the_resolved_changes_and_the_sample(
        self,
    ) -> None:
        assert SCHEMA_CHANGE_PROPOSED.detail() == {
            "changeId": "change-1",
            "changes": RESOLVED_CHANGE_DETAILS,
            "sample": {"uri": DATA_URI, "size": 1024, "etag": "abc123"},
        }

    def test_a_quarantine_detail_describes_the_resolved_changes_and_the_sample(
        self,
    ) -> None:
        assert SCHEMA_QUARANTINED.detail() == {
            "changeId": "change-1",
            "changes": RESOLVED_CHANGE_DETAILS,
            "sample": {"uri": DATA_URI, "size": 1024, "etag": "abc123"},
            "reason": None,
        }

    @pytest.mark.parametrize(("requested", "effective", "reason"), RESOLUTIONS)
    @pytest.mark.parametrize("event", PROPOSAL_PARAMS)
    def test_renders_the_requested_and_effective_action_and_the_reason(
        self,
        event: SchemaChangeProposed | SchemaQuarantined,
        requested: EvolutionAction,
        effective: EvolutionAction,
        reason: str | None,
    ) -> None:
        resolved = ResolvedChange(WIDENED_QUANTITY, requested, effective, reason)

        described = replace(event, changes=(resolved,))

        assert described.detail()["changes"] == [
            {
                "kind": "typeWidened",
                "path": "quantity",
                "catalogType": "int",
                "observedType": "bigint",
                "requested": requested.value,
                "effective": effective.value,
                "reason": reason,
            }
        ]

    def test_a_proposed_and_a_quarantined_event_are_never_equal(self) -> None:
        proposed: DomainEvent = SCHEMA_CHANGE_PROPOSED
        quarantined: DomainEvent = SCHEMA_QUARANTINED

        assert proposed != quarantined
        assert quarantined != proposed
        assert not isinstance(quarantined, SchemaChangeProposed)
        assert not isinstance(proposed, SchemaQuarantined)

    @pytest.mark.parametrize("event", PROPOSAL_PARAMS)
    def test_rejects_an_empty_change_list(
        self, event: SchemaChangeProposed | SchemaQuarantined
    ) -> None:
        with pytest.raises(EventError):
            replace(event, changes=())


class TestSchemaQuarantinedForMissingTable:
    def test_has_no_change_id_and_no_changes(self) -> None:
        assert TABLE_MISSING_QUARANTINED.change_id is None
        assert TABLE_MISSING_QUARANTINED.changes == ()

    def test_has_the_table_missing_reason(self) -> None:
        assert TABLE_MISSING_QUARANTINED.reason is QuarantineReason.TABLE_MISSING

    def test_carries_the_table_the_sample_and_the_occurrence(self) -> None:
        quarantined = SchemaQuarantined.table_missing(
            SHADOW_INVENTORY, version_of(SECOND_KEY), LATER
        )

        assert quarantined.table == SHADOW_INVENTORY
        assert quarantined.sample == version_of(SECOND_KEY)
        assert quarantined.occurred_at == LATER

    def test_equals_the_event_built_with_the_constructor(self) -> None:
        built = SchemaQuarantined(
            table=INVENTORY,
            change_id=None,
            changes=(),
            sample=version_of(),
            occurred_at=OCCURRED_AT,
            reason=QuarantineReason.TABLE_MISSING,
        )

        assert built == TABLE_MISSING_QUARANTINED

    def test_detail_describes_the_sample_and_the_reason_without_changes(self) -> None:
        assert TABLE_MISSING_QUARANTINED.detail() == {
            "changeId": None,
            "changes": [],
            "sample": {"uri": DATA_URI, "size": 1024, "etag": "abc123"},
            "reason": "tableMissing",
        }

    def test_detail_renders_the_sample_like_any_other_quarantine(self) -> None:
        sample = TABLE_MISSING_QUARANTINED.detail()["sample"]

        assert sample == SCHEMA_QUARANTINED.detail()["sample"]

    def test_a_normal_quarantine_has_no_reason(self) -> None:
        assert SCHEMA_QUARANTINED.reason is None
        assert SCHEMA_QUARANTINED.detail()["reason"] is None

    @pytest.mark.parametrize("change_id", ["change-1", *BLANKS])
    def test_rejects_a_change_id_when_the_table_is_missing(
        self, change_id: str
    ) -> None:
        with pytest.raises(EventError):
            replace(TABLE_MISSING_QUARANTINED, change_id=change_id)

    def test_rejects_changes_when_the_table_is_missing(self) -> None:
        with pytest.raises(EventError):
            replace(TABLE_MISSING_QUARANTINED, changes=RESOLVED_CHANGES)

    def test_rejects_a_change_id_and_changes_when_the_table_is_missing(self) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_QUARANTINED, reason=QuarantineReason.TABLE_MISSING)

    def test_rejects_a_quarantine_for_changes_without_a_change_id(self) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_QUARANTINED, change_id=None)

    def test_rejects_a_quarantine_for_a_change_id_without_changes(self) -> None:
        with pytest.raises(EventError):
            replace(SCHEMA_QUARANTINED, changes=())

    def test_rejects_a_quarantine_with_neither_a_change_id_nor_a_reason(self) -> None:
        with pytest.raises(EventError):
            replace(TABLE_MISSING_QUARANTINED, reason=None)

    def test_event_id_is_the_same_for_the_same_table_and_sample(self) -> None:
        again = SchemaQuarantined.table_missing(INVENTORY, version_of(), LATER)

        assert again.event_id == TABLE_MISSING_QUARANTINED.event_id

    @pytest.mark.parametrize(
        "change_id", ["change-1", "tableMissing", DATA_URI, "abc123"]
    )
    def test_event_id_differs_from_a_normal_quarantine_of_the_same_table(
        self, change_id: str
    ) -> None:
        normal = replace(SCHEMA_QUARANTINED, change_id=change_id)

        assert normal.event_id != TABLE_MISSING_QUARANTINED.event_id

    def test_event_id_differs_from_every_other_event_type(self) -> None:
        other_identifiers = {event.event_id for event in EVENTS}

        assert TABLE_MISSING_QUARANTINED.event_id not in other_identifiers


class TestObjectRejected:
    def test_detail_describes_the_object_and_the_reason(self) -> None:
        assert OBJECT_REJECTED.detail() == {
            "object": {"uri": DATA_URI, "size": 1024, "etag": "abc123"},
            "reason": "unreadable footer",
        }


class TestObjectRejectedForMissingChecksum:
    def test_rejects_the_version_with_the_checksum_missing_reason(self) -> None:
        rejected = ObjectRejected.checksum_missing(INVENTORY, version_of(), OCCURRED_AT)

        assert rejected.table == INVENTORY
        assert rejected.version == version_of()
        assert rejected.reason == "checksumMissing"
        assert rejected.occurred_at == OCCURRED_AT

    def test_equals_the_event_built_with_the_constructor(self) -> None:
        built = ObjectRejected(
            INVENTORY, version_of(), RejectionReason.CHECKSUM_MISSING, OCCURRED_AT
        )

        assert ObjectRejected.checksum_missing(
            INVENTORY, version_of(), OCCURRED_AT
        ) == (built)

    def test_has_the_same_event_id_as_the_event_built_with_the_constructor(
        self,
    ) -> None:
        built = ObjectRejected(INVENTORY, version_of(), "checksumMissing", OCCURRED_AT)

        rejected = ObjectRejected.checksum_missing(INVENTORY, version_of(), OCCURRED_AT)

        assert rejected.event_id == built.event_id

    def test_has_no_rewrite_by_default(self) -> None:
        rejected = ObjectRejected.checksum_missing(INVENTORY, version_of(), OCCURRED_AT)

        assert rejected.write_ordinal == 0
        assert rejected.event_id == (
            "adfeb36f2b5745d8965af808ab926672846c46cbce83068f9f951fd6f574ff50"
        )

    @pytest.mark.parametrize("write_ordinal", [1, 2, 10])
    def test_with_an_ordinal_equals_the_event_built_with_the_constructor(
        self, write_ordinal: int
    ) -> None:
        built = ObjectRejected(
            INVENTORY,
            version_of(),
            RejectionReason.CHECKSUM_MISSING,
            OCCURRED_AT,
            write_ordinal=write_ordinal,
        )

        rejected = ObjectRejected.checksum_missing(
            INVENTORY, version_of(), OCCURRED_AT, write_ordinal=write_ordinal
        )

        assert rejected == built

    @pytest.mark.parametrize("write_ordinal", [1, 2, 10])
    def test_with_an_ordinal_has_the_same_event_id_as_the_event_built_with_the_constructor(
        self, write_ordinal: int
    ) -> None:
        built = ObjectRejected(
            INVENTORY,
            version_of(),
            "checksumMissing",
            OCCURRED_AT,
            write_ordinal=write_ordinal,
        )

        rejected = ObjectRejected.checksum_missing(
            INVENTORY, version_of(), OCCURRED_AT, write_ordinal=write_ordinal
        )

        assert rejected.event_id == built.event_id

    def test_with_an_ordinal_has_another_event_id_than_without_one(self) -> None:
        first_write = ObjectRejected.checksum_missing(
            INVENTORY, version_of(), OCCURRED_AT
        )

        rewrite = ObjectRejected.checksum_missing(
            INVENTORY, version_of(), OCCURRED_AT, write_ordinal=1
        )

        assert rewrite.event_id != first_write.event_id

    def test_detail_describes_the_object_and_the_checksum_missing_reason(self) -> None:
        rejected = ObjectRejected.checksum_missing(INVENTORY, version_of(), OCCURRED_AT)

        assert rejected.detail() == {
            "object": {"uri": DATA_URI, "size": 1024, "etag": "abc123"},
            "reason": "checksumMissing",
        }

    @pytest.mark.parametrize("occurred_at", NAIVE_OCCURRENCES)
    def test_rejects_a_naive_occurrence(self, occurred_at: datetime) -> None:
        with pytest.raises(EventError):
            ObjectRejected.checksum_missing(INVENTORY, version_of(), occurred_at)


class TestPartitionEmptyCandidate:
    def test_detail_describes_the_partition_and_when_it_became_empty(self) -> None:
        assert PARTITION_EMPTY_CANDIDATE.detail() == {
            "partition": {"year": "2026", "month": "10"},
            "location": LOCATION_URI,
            "emptySince": "2026-10-27T17:30:00Z",
        }

    @pytest.mark.parametrize("empty_since", NAIVE_OCCURRENCES)
    def test_rejects_a_naive_empty_since(self, empty_since: datetime) -> None:
        with pytest.raises(EventError):
            replace(PARTITION_EMPTY_CANDIDATE, empty_since=empty_since)


class TestPartitionRemoved:
    def test_detail_describes_the_partition_and_the_reason(self) -> None:
        assert PARTITION_REMOVED.detail() == {
            "partition": {"year": "2026", "month": "10"},
            "location": LOCATION_URI,
            "reason": "lifecycle expired",
        }


class TestLayoutViolation:
    def test_detail_describes_the_object_and_the_reason(self) -> None:
        assert LAYOUT_VIOLATION.detail() == {
            "object": {"uri": DATA_URI},
            "reason": "missing month segment",
        }


PROVENANCE = Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, "message-1")
DIFFERING_PROVENANCES = [
    pytest.param(
        Provenance(TableMode.SHADOW, EventOrigin.NOTIFICATION, "message-1"), id="mode"
    ),
    pytest.param(
        Provenance(TableMode.ACTIVE, EventOrigin.RECONCILE, "message-1"), id="origin"
    ),
    pytest.param(
        Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, "message-2"),
        id="correlation-id",
    ),
    pytest.param(
        Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, "Message-1"),
        id="correlation-id-case",
    ),
]
PROVENANCE_FIELDS = ["mode", "origin", "correlation_id"]


class TestProvenance:
    def test_exposes_every_field(self) -> None:
        subject = Provenance(TableMode.SHADOW, EventOrigin.OPERATOR, "run-1")

        assert subject.mode is TableMode.SHADOW
        assert subject.origin is EventOrigin.OPERATOR
        assert subject.correlation_id == "run-1"

    def test_is_the_class_event_delivery_exports(self) -> None:
        assert DeliveredProvenance is Provenance

    def test_equal_provenances_hash_equal(self) -> None:
        twin = Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, "message-1")

        assert twin == PROVENANCE
        assert hash(twin) == hash(PROVENANCE)
        assert len({twin, PROVENANCE}) == 1

    @pytest.mark.parametrize("other", DIFFERING_PROVENANCES)
    def test_differs_from_a_provenance_with_any_single_field_changed(
        self, other: Provenance
    ) -> None:
        assert other != PROVENANCE
        assert len({other, PROVENANCE}) == 2

    @pytest.mark.parametrize("field_name", PROVENANCE_FIELDS)
    def test_cannot_be_modified(self, field_name: str) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(PROVENANCE, field_name, "changed")

    def test_carries_no_instance_dictionary(self) -> None:
        assert not hasattr(PROVENANCE, "__dict__")

    @pytest.mark.parametrize("correlation_id", ["message-1", " message-1 "])
    def test_keeps_a_non_blank_correlation_id_verbatim(
        self, correlation_id: str
    ) -> None:
        subject = Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, correlation_id)

        assert subject.correlation_id == correlation_id

    @pytest.mark.parametrize("blank", BLANKS)
    def test_rejects_a_blank_correlation_id(self, blank: str) -> None:
        with pytest.raises(EventError, match="correlation_id"):
            Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, blank)

    @pytest.mark.parametrize("blank", BLANKS)
    def test_rejects_a_blank_correlation_id_on_replacement(self, blank: str) -> None:
        with pytest.raises(EventError, match="correlation_id"):
            replace(PROVENANCE, correlation_id=blank)


class TestEnvelope:
    def test_exposes_every_field(self) -> None:
        assert ENVELOPE.id == "event-1"
        assert ENVELOPE.type is EventType.PARTITION_AVAILABLE
        assert ENVELOPE.occurred_at == OCCURRED_AT
        assert ENVELOPE.deployment == "example-prod"
        assert ENVELOPE.database == "example_db"
        assert ENVELOPE.table == "inventory"
        assert ENVELOPE.crawlio_version == "0.1.0"
        assert ENVELOPE.mode is TableMode.ACTIVE
        assert ENVELOPE.origin is EventOrigin.NOTIFICATION
        assert ENVELOPE.correlation_id == "message-1"
        assert ENVELOPE.detail == ENVELOPE_DETAIL

    def test_schema_version_defaults_to_one(self) -> None:
        assert ENVELOPE.schema_version == 1

    def test_is_constructed_with_keywords_only(self) -> None:
        kinds = {
            parameter.kind for parameter in signature(Envelope).parameters.values()
        }

        assert kinds == {Parameter.KEYWORD_ONLY}

    def test_normalises_an_offset_occurrence_to_utc(self) -> None:
        offset = replace(ENVELOPE, occurred_at=OCCURRED_AT_MINUS_FIVE)

        assert offset == ENVELOPE
        assert offset.occurred_at.utcoffset() == timedelta(0)

    @pytest.mark.parametrize("occurred_at", NAIVE_OCCURRENCES)
    def test_rejects_a_naive_occurrence(self, occurred_at: datetime) -> None:
        with pytest.raises(EventError):
            replace(ENVELOPE, occurred_at=occurred_at)

    @pytest.mark.parametrize("blank", BLANKS)
    @pytest.mark.parametrize("field_name", ENVELOPE_TEXT_FIELDS)
    def test_rejects_blank_text_fields(self, field_name: str, blank: str) -> None:
        with pytest.raises(EventError):
            envelope_with_text(**{field_name: blank})

    @pytest.mark.parametrize("schema_version", [-1, 0, 2])
    def test_rejects_unsupported_schema_versions(self, schema_version: int) -> None:
        with pytest.raises(EventError):
            replace(ENVELOPE, schema_version=schema_version)

    def test_rejects_a_boolean_schema_version(self) -> None:
        with pytest.raises(EventError):
            replace(ENVELOPE, schema_version=True)

    @pytest.mark.parametrize("schema_version", NON_INTEGER_SCHEMA_VERSIONS)
    def test_rejects_a_schema_version_that_is_not_an_integer(
        self, schema_version: object
    ) -> None:
        with pytest.raises(EventError):
            envelope_with_schema_version(schema_version)

    @pytest.mark.parametrize("schema_version", INTEGER_SUBCLASS_SCHEMA_VERSIONS)
    def test_rejects_a_schema_version_that_is_only_a_subclass_of_integer(
        self, schema_version: object
    ) -> None:
        with pytest.raises(EventError):
            envelope_with_schema_version(schema_version)

    def test_rejects_a_float_schema_version_the_way_the_decoder_does(self) -> None:
        payload = {**ENVELOPE_DICT, "schemaVersion": 1.0}

        with pytest.raises(EventError):
            Envelope.from_dict(payload)
        with pytest.raises(EventError):
            envelope_with_schema_version(1.0)

    def test_publishes_the_schema_version_as_a_plain_integer(self) -> None:
        assert type(ENVELOPE.schema_version) is int
        assert type(ENVELOPE.to_dict()["schemaVersion"]) is int

    def test_copies_detail_so_later_changes_to_the_source_do_not_leak(self) -> None:
        source: dict[str, object] = {"partition": {"year": "2026"}}
        envelope = replace(ENVELOPE, detail=source)

        source["added"] = "later"

        assert envelope.detail == {"partition": {"year": "2026"}}

    def test_detail_is_read_only(self) -> None:
        assert not isinstance(ENVELOPE.detail, MutableMapping)

    def test_equal_envelopes_hash_equal_even_with_nested_detail(self) -> None:
        first = replace(ENVELOPE, detail={"objects": [{"key": DATA_KEY}]})
        second = replace(ENVELOPE, detail={"objects": [{"key": DATA_KEY}]})

        assert first == second
        assert hash(first) == hash(second)
        assert len({first, second}) == 1

    @pytest.mark.parametrize(
        "different",
        [
            pytest.param(replace(ENVELOPE, id="event-2"), id="id"),
            pytest.param(replace(ENVELOPE, mode=TableMode.SHADOW), id="mode"),
            pytest.param(replace(ENVELOPE, detail={}), id="detail"),
        ],
    )
    def test_envelopes_differ_in_any_single_field(self, different: Envelope) -> None:
        assert different != ENVELOPE

    def test_cannot_be_modified(self) -> None:
        with pytest.raises(FrozenInstanceError):
            assign(ENVELOPE, "id", "event-2")

    def test_carries_no_instance_dictionary(self) -> None:
        assert not hasattr(ENVELOPE, "__dict__")

    def test_to_dict_matches_the_published_envelope(self) -> None:
        assert ENVELOPE.to_dict() == ENVELOPE_DICT

    @pytest.mark.parametrize(("occurred_at", "text"), OCCURRED_AT_RENDERINGS)
    def test_to_dict_renders_occurrence_as_utc_iso_text(
        self, occurred_at: datetime, text: str
    ) -> None:
        payload = replace(ENVELOPE, occurred_at=occurred_at).to_dict()

        assert payload["occurredAt"] == text

    @pytest.mark.parametrize(("key", "expected_type"), PLAIN_PAYLOAD_TYPES)
    def test_to_dict_uses_plain_json_types(
        self, key: str, expected_type: type[object]
    ) -> None:
        assert type(ENVELOPE.to_dict()[key]) is expected_type

    def test_to_dict_survives_json(self) -> None:
        payload = ENVELOPE.to_dict()

        assert json.loads(json.dumps(payload)) == payload

    def test_to_dict_detail_changes_do_not_leak_back_into_the_envelope(self) -> None:
        detail = ENVELOPE.to_dict()["detail"]
        assert isinstance(detail, dict)

        detail["added"] = "later"

        assert "added" not in ENVELOPE.detail

    def test_from_dict_rebuilds_the_envelope_from_the_published_dict(self) -> None:
        assert Envelope.from_dict(ENVELOPE_DICT) == ENVELOPE

    def test_round_trips_an_operator_origin_through_a_dict(self) -> None:
        operator_envelope = replace(ENVELOPE, origin=EventOrigin.OPERATOR)

        payload = operator_envelope.to_dict()

        assert payload["origin"] == "operator"
        assert Envelope.from_dict(payload) == operator_envelope
        assert Envelope.from_dict(payload).origin is EventOrigin.OPERATOR

    def test_from_dict_ignores_unknown_keys(self) -> None:
        data = {**ENVELOPE_DICT, "futureField": "ignored"}

        assert Envelope.from_dict(data) == ENVELOPE

    @pytest.mark.parametrize(
        "occurred_at",
        ["2026-10-28T00:35:00+05:30", "2026-10-27T14:05:00-05:00"],
    )
    def test_from_dict_normalises_an_offset_occurrence_to_utc(
        self, occurred_at: str
    ) -> None:
        envelope = Envelope.from_dict({**ENVELOPE_DICT, "occurredAt": occurred_at})

        assert envelope == ENVELOPE
        assert envelope.occurred_at.utcoffset() == timedelta(0)
        assert envelope.to_dict()["occurredAt"] == "2026-10-27T19:05:00Z"

    @pytest.mark.parametrize("key", list(ENVELOPE_DICT))
    def test_from_dict_rejects_a_missing_key(self, key: str) -> None:
        data = {name: value for name, value in ENVELOPE_DICT.items() if name != key}

        with pytest.raises(EventError):
            Envelope.from_dict(data)

    @pytest.mark.parametrize(("key", "value"), WRONG_TYPED_VALUES)
    def test_from_dict_rejects_a_value_of_the_wrong_type(
        self, key: str, value: object
    ) -> None:
        with pytest.raises(EventError):
            Envelope.from_dict({**ENVELOPE_DICT, key: value})

    @pytest.mark.parametrize(("key", "value"), INVALID_VALUES)
    def test_from_dict_rejects_an_invalid_value(self, key: str, value: object) -> None:
        with pytest.raises(EventError):
            Envelope.from_dict({**ENVELOPE_DICT, key: value})

    @given(ENVELOPES)
    def test_round_trips_through_a_dict(self, envelope: Envelope) -> None:
        assert Envelope.from_dict(envelope.to_dict()) == envelope

    @given(ENVELOPES)
    def test_round_trips_through_json(self, envelope: Envelope) -> None:
        payload = json.loads(json.dumps(envelope.to_dict()))

        assert Envelope.from_dict(payload) == envelope


class TestEnvelopeFactory:
    def test_wraps_a_partition_available_event(self) -> None:
        envelope = FACTORY.wrap(
            PARTITION_AVAILABLE,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )

        assert envelope == Envelope(
            id=PARTITION_AVAILABLE.event_id,
            type=EventType.PARTITION_AVAILABLE,
            occurred_at=OCCURRED_AT,
            deployment="example-prod",
            database="example_db",
            table="inventory",
            crawlio_version="0.1.0",
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
            detail=PARTITION_AVAILABLE.detail(),
        )

    def test_wrapped_partition_available_publishes_the_version_id_of_each_object(
        self,
    ) -> None:
        available = available_with(
            registered(version_of(DATA_KEY, version_id=VERSION_ID)),
            registered(version_of(SECOND_KEY)),
        )

        envelope = FACTORY.wrap(
            available,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )
        rebuilt = Envelope.from_dict(json.loads(json.dumps(envelope.to_dict())))

        assert version_ids_in(rebuilt.detail) == [VERSION_ID, None]
        assert rebuilt == envelope

    def test_wraps_a_shadow_schema_change_found_by_reconcile(self) -> None:
        event = replace(
            SCHEMA_CHANGED,
            table=SHADOW_INVENTORY,
            occurred_at=OCCURRED_AT_MINUS_FIVE,
        )

        envelope = FACTORY.wrap(
            event,
            mode=TableMode.SHADOW,
            origin=EventOrigin.RECONCILE,
            correlation_id="run-1",
        )

        assert envelope == Envelope(
            id=event.event_id,
            type=EventType.SCHEMA_CHANGED,
            occurred_at=OCCURRED_AT,
            deployment="example-prod",
            database="example_db_shadow",
            table="inventory",
            crawlio_version="0.1.0",
            mode=TableMode.SHADOW,
            origin=EventOrigin.RECONCILE,
            correlation_id="run-1",
            detail=event.detail(),
        )
        assert envelope.occurred_at.utcoffset() == timedelta(0)

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_carries_the_identity_and_detail_of_every_event_type(
        self, event: DomainEvent
    ) -> None:
        envelope = FACTORY.wrap(
            event,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )

        assert envelope.id == event.event_id
        assert envelope.type is event.type
        assert envelope.database == event.table.database
        assert envelope.table == event.table.name
        assert envelope.detail == event.detail()

    @pytest.mark.parametrize("event", EVENT_PARAMS)
    def test_wrapped_events_survive_a_json_round_trip(self, event: DomainEvent) -> None:
        envelope = FACTORY.wrap(
            event,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )

        payload = json.loads(json.dumps(envelope.to_dict()))

        assert Envelope.from_dict(payload) == envelope

    @pytest.mark.parametrize("describe", CHANGE_DESCRIBERS)
    def test_publishes_change_kinds_as_config_names_after_a_json_round_trip(
        self, describe: SchemaEventOver
    ) -> None:
        every_kind = tuple(
            SchemaChange(kind, "discount") for kind, _ in CHANGE_KIND_CONFIG_NAMES
        )
        envelope = FACTORY.wrap(
            describe(every_kind),
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )

        rebuilt = Envelope.from_dict(json.loads(json.dumps(envelope.to_dict())))

        changes = rebuilt.detail["changes"]
        assert isinstance(changes, list)
        assert [change["kind"] for change in changes] == [
            name for _, name in CHANGE_KIND_CONFIG_NAMES
        ]

    def test_wraps_an_operator_refresh_with_its_cause(self) -> None:
        event = replace(SCHEMA_CHANGED, cause=SchemaChangeCause.REFRESH)

        envelope = FACTORY.wrap(
            event,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.OPERATOR,
            correlation_id="run-1",
        )

        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.detail["cause"] == "refresh"

    def test_stamps_the_deployment_and_crawlio_version_of_the_factory(self) -> None:
        factory = EnvelopeFactory(deployment="example-staging", crawlio_version="0.2.0")

        envelope = factory.wrap(
            PARTITION_AVAILABLE,
            mode=TableMode.ACTIVE,
            origin=EventOrigin.NOTIFICATION,
            correlation_id="message-1",
        )

        assert envelope.deployment == "example-staging"
        assert envelope.crawlio_version == "0.2.0"

    @pytest.mark.parametrize(
        ("deployment", "crawlio_version", "correlation_id"),
        [
            pytest.param(" ", "0.1.0", "message-1", id="deployment"),
            pytest.param("example-prod", "", "message-1", id="crawlio-version"),
            pytest.param("example-prod", "0.1.0", "\t", id="correlation-id"),
        ],
    )
    def test_rejects_blank_labels(
        self, deployment: str, crawlio_version: str, correlation_id: str
    ) -> None:
        with pytest.raises(EventError):
            EnvelopeFactory(
                deployment=deployment, crawlio_version=crawlio_version
            ).wrap(
                PARTITION_AVAILABLE,
                mode=TableMode.ACTIVE,
                origin=EventOrigin.NOTIFICATION,
                correlation_id=correlation_id,
            )


class TestEnvelopeDetailIsolation:
    def test_ignores_a_later_change_to_the_top_level_of_the_input_detail(self) -> None:
        source = nested_detail()
        envelope = envelope_with_detail(source)

        source.clear()

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_ignores_a_later_change_to_a_nested_list_of_the_input_detail(self) -> None:
        source = nested_detail()
        envelope = envelope_with_detail(source)

        nested_list(source, "objects").clear()

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_ignores_a_later_change_to_a_nested_mapping_of_the_input_detail(
        self,
    ) -> None:
        source = nested_detail()
        envelope = envelope_with_detail(source)

        nested_mapping(source, "partition").clear()

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_ignores_later_changes_at_any_depth_of_the_input_detail(self) -> None:
        source = nested_detail()
        envelope = envelope_with_detail(source)

        wipe_mutable_containers(source)

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_from_dict_ignores_later_changes_to_the_input_payload(self) -> None:
        payload = nested_payload()
        envelope = Envelope.from_dict(payload)

        wipe_mutable_containers(payload)

        assert envelope == envelope_with_detail(nested_detail())
        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_to_dict_top_level_changes_do_not_leak_back_into_the_envelope(
        self,
    ) -> None:
        envelope = envelope_with_detail(nested_detail())

        envelope.to_dict().clear()

        assert envelope.to_dict() == nested_payload()

    def test_to_dict_nested_list_changes_do_not_leak_back_into_the_envelope(
        self,
    ) -> None:
        envelope = envelope_with_detail(nested_detail())

        nested_list(nested_mapping(envelope.to_dict(), "detail"), "objects").clear()

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_to_dict_nested_mapping_changes_do_not_leak_back_into_the_envelope(
        self,
    ) -> None:
        envelope = envelope_with_detail(nested_detail())

        nested_mapping(
            nested_mapping(envelope.to_dict(), "detail"), "partition"
        ).clear()

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_to_dict_changes_at_any_depth_do_not_leak_back_into_the_envelope(
        self,
    ) -> None:
        envelope = envelope_with_detail(nested_detail())

        wipe_mutable_containers(envelope.to_dict())

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_changes_to_what_the_detail_exposes_do_not_change_the_envelope(
        self,
    ) -> None:
        envelope = envelope_with_detail(nested_detail())

        wipe_mutable_containers(envelope.detail)

        assert envelope.detail == nested_detail()
        assert envelope.to_dict() == nested_payload()

    def test_round_trips_nested_detail_through_a_dict_and_through_json(self) -> None:
        envelope = envelope_with_detail(nested_detail())

        payload = envelope.to_dict()

        assert payload == nested_payload()
        assert Envelope.from_dict(payload) == envelope
        assert json.loads(json.dumps(payload)) == payload
        assert Envelope.from_dict(json.loads(json.dumps(payload))) == envelope

    def test_envelopes_differing_only_deep_inside_the_detail_are_not_equal(
        self,
    ) -> None:
        deeper = nested_detail()
        first_object = nested_list(deeper, "objects")[0]
        assert isinstance(first_object, dict)
        nested_list(first_object, "tags").append("c")

        assert envelope_with_detail(deeper) != envelope_with_detail(nested_detail())

    def test_replacing_a_field_can_carry_the_detail_of_another_envelope(self) -> None:
        original = envelope_with_detail(nested_detail())

        carrier = replace(ENVELOPE, id="event-2", detail=original.detail)
        wipe_mutable_containers(original.to_dict())

        assert carrier.detail == nested_detail()
        assert replace(carrier, id="event-1") == original

    def test_to_dict_keeps_the_key_order_of_the_detail(self) -> None:
        envelope = envelope_with_detail(nested_detail())

        assert json.dumps(envelope.to_dict()["detail"]) == json.dumps(nested_detail())

    def test_detail_reads_as_a_mapping_of_the_given_keys(self) -> None:
        detail = envelope_with_detail(nested_detail()).detail

        assert list(detail) == list(nested_detail())
        assert len(detail) == len(nested_detail())
        assert "objects" in detail
        assert "missing" not in detail
        assert detail.get("missing") is None

    def test_detail_raises_a_key_error_for_a_missing_key(self) -> None:
        detail = envelope_with_detail(nested_detail()).detail

        with pytest.raises(KeyError):
            detail["missing"]
