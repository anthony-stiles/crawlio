import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence, Sized
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from itertools import batched
from typing import ClassVar

from crawlio.domain.contract import TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.evolution import ChangeKind, ResolvedChange, SchemaChange
from crawlio.domain.hive_types import HiveType
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema

SCHEMA_VERSION = 1
UTC_OFFSET_SUFFIX = "+00:00"
UTC_DESIGNATOR = "Z"
COMPACT_JSON_SEPARATORS = (",", ":")


class EventError(ValueError):
    pass


class EventType(StrEnum):
    PARTITION_AVAILABLE = "PartitionAvailable"
    SCHEMA_CHANGED = "SchemaChanged"
    SCHEMA_CHANGE_PROPOSED = "SchemaChangeProposed"
    SCHEMA_QUARANTINED = "SchemaQuarantined"
    OBJECT_REJECTED = "ObjectRejected"
    PARTITION_EMPTY_CANDIDATE = "PartitionEmptyCandidate"
    PARTITION_REMOVED = "PartitionRemoved"
    LAYOUT_VIOLATION = "LayoutViolation"


class EventOrigin(StrEnum):
    NOTIFICATION = "notification"
    RECONCILE = "reconcile"
    OPERATOR = "operator"


class SchemaChangeCause(StrEnum):
    INGEST = "ingest"
    BOOTSTRAP = "bootstrap"
    REFRESH = "refresh"
    ROLLBACK = "rollback"


class QuarantineReason(StrEnum):
    TABLE_MISSING = "tableMissing"


class RejectionReason(StrEnum):
    CHECKSUM_MISSING = "checksumMissing"


def _require_aware(label: str, moment: datetime) -> None:
    if moment.utcoffset() is None:
        raise EventError(f"{label} must be timezone aware, got {moment!r}")


def _require_not_blank(label: str, text: str) -> None:
    if not text.strip():
        raise EventError(f"{label} must not be blank, got {text!r}")


def _require_changes(event_type: EventType, changes: Sized) -> None:
    if not changes:
        raise EventError(f"{event_type.value} needs at least one change")


def _require_objects(objects: Sized) -> None:
    if not objects:
        raise EventError("a partition becomes available with at least one object")


def _require_write_ordinal(write_ordinal: object) -> None:
    if type(write_ordinal) is not int or write_ordinal < 0:
        raise EventError(
            f"write_ordinal must be a whole number of at least 0, got {write_ordinal!r}"
        )


def _iso_utc(moment: datetime) -> str:
    utc_text = moment.astimezone(UTC).isoformat()

    return utc_text.removesuffix(UTC_OFFSET_SUFFIX) + UTC_DESIGNATOR


def _identity_hash(
    event_type: EventType, table: TableRef, *identifying_fields: object
) -> str:
    identity = [event_type.value, table.qualified_name, *identifying_fields]
    encoded = json.dumps(identity, separators=COMPACT_JSON_SEPARATORS)

    return hashlib.sha256(encoded.encode()).hexdigest()


def _object_identity(version: ObjectVersion) -> tuple[str, str]:
    return (version.key.uri, version.generation)


def _written_object_identity(
    version: ObjectVersion, write_ordinal: int
) -> tuple[str, str]:
    uri, generation = _object_identity(version)
    if write_ordinal == 0:
        return (uri, generation)

    return (uri, f"{generation}#w{write_ordinal}")


def _object_detail(version: ObjectVersion) -> dict[str, object]:
    return {"uri": version.key.uri, "size": version.size, "etag": version.etag}


def _type_text(hive_type: HiveType | None) -> str | None:
    if hive_type is None:
        return None

    return hive_type.render()


def _change_detail(change: SchemaChange) -> dict[str, object]:
    return {
        "kind": change.kind.config_name,
        "path": change.path,
        "catalogType": _type_text(change.catalog_type),
        "observedType": _type_text(change.observed_type),
    }


def _changes_detail(changes: tuple[SchemaChange, ...]) -> list[dict[str, object]]:
    return [_change_detail(change) for change in changes]


def _resolved_change_detail(resolved: ResolvedChange) -> dict[str, object]:
    return {
        **_change_detail(resolved.change),
        "requested": resolved.requested.value,
        "effective": resolved.effective.value,
        "reason": resolved.reason,
    }


def _resolved_changes_detail(
    changes: tuple[ResolvedChange, ...],
) -> list[dict[str, object]]:
    return [_resolved_change_detail(resolved) for resolved in changes]


@dataclass(frozen=True, slots=True)
class RegisteredObject:
    version: ObjectVersion
    record_count: RecordCount
    write_ordinal: int = 0

    def __post_init__(self) -> None:
        _require_write_ordinal(self.write_ordinal)


def _registered_generation_identity(registered: RegisteredObject) -> tuple[str, str]:
    return _object_identity(registered.version)


def _registered_write_identity(registered: RegisteredObject) -> tuple[str, str]:
    return _written_object_identity(registered.version, registered.write_ordinal)


def _require_distinct_objects(objects: Iterable[RegisteredObject]) -> None:
    seen: set[tuple[str, str]] = set()
    for registered in objects:
        identity = _registered_generation_identity(registered)
        if identity in seen:
            uri, generation = identity
            raise EventError(
                f"object {uri!r} with generation {generation!r} is listed more "
                f"than once"
            )
        seen.add(identity)


def _registered_object_detail(registered: RegisteredObject) -> dict[str, object]:
    return {
        "key": registered.version.key.key,
        "size": registered.version.size,
        "etag": registered.version.etag,
        "versionId": registered.version.version_id,
        "recordCount": registered.record_count.value,
        "recordCountQuality": registered.record_count.quality.value,
    }


@dataclass(frozen=True, slots=True)
class PartitionAvailable:
    type: ClassVar[EventType] = EventType.PARTITION_AVAILABLE
    MAX_OBJECTS: ClassVar[int] = 50

    partition: PartitionRef
    location: S3Location
    objects: tuple[RegisteredObject, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_objects(self.objects)
        _require_distinct_objects(self.objects)
        self._require_at_most_max_objects()
        self._require_objects_inside_location()
        _require_aware("occurred_at", self.occurred_at)

    @classmethod
    def announcements(
        cls,
        partition: PartitionRef,
        location: S3Location,
        objects: Sequence[RegisteredObject],
        occurred_at: datetime,
    ) -> tuple[PartitionAvailable, ...]:
        _require_objects(objects)
        _require_distinct_objects(objects)
        ordered = sorted(objects, key=_registered_generation_identity)

        return tuple(
            cls(partition, location, batch, occurred_at)
            for batch in batched(ordered, cls.MAX_OBJECTS, strict=False)
        )

    def _require_at_most_max_objects(self) -> None:
        if len(self.objects) > self.MAX_OBJECTS:
            raise EventError(
                f"a partition announcement lists at most {self.MAX_OBJECTS} objects, "
                f"got {len(self.objects)}"
            )

    def _require_objects_inside_location(self) -> None:
        for registered in self.objects:
            key = registered.version.key
            if not self.location.contains(key.bucket, key.key):
                raise EventError(f"object {key.uri!r} is outside {self.location.uri!r}")

    @property
    def table(self) -> TableRef:
        return self.partition.table

    @property
    def event_id(self) -> str:
        objects = sorted(map(_registered_write_identity, self.objects))

        return _identity_hash(self.type, self.table, self.partition.values, objects)

    def announces(self, version: ObjectVersion) -> bool:
        return any(item.version == version for item in self.objects)

    def detail(self) -> dict[str, object]:
        return {
            "partition": self.partition.as_dict(),
            "location": self.location.uri,
            "objects": [_registered_object_detail(item) for item in self.objects],
        }


@dataclass(frozen=True, slots=True)
class SchemaChanged:
    type: ClassVar[EventType] = EventType.SCHEMA_CHANGED

    table: TableRef
    change_id: str
    changes: tuple[SchemaChange, ...]
    previous_fingerprint: str | None
    fingerprint: str
    occurred_at: datetime
    cause: SchemaChangeCause

    def __post_init__(self) -> None:
        _require_not_blank("change_id", self.change_id)
        _require_changes(self.type, self.changes)
        _require_not_blank("fingerprint", self.fingerprint)
        _require_aware("occurred_at", self.occurred_at)
        self._require_previous_fingerprint_unless_bootstrapping()
        self._require_bootstrap_to_add_columns_only()

    @classmethod
    def bootstrap(
        cls,
        table: TableRef,
        change_id: str,
        schema: Schema,
        fingerprint: str,
        occurred_at: datetime,
    ) -> SchemaChanged:
        return cls(
            table=table,
            change_id=change_id,
            changes=tuple(
                SchemaChange(ChangeKind.COLUMN_ADDED, column.name, None, column.type)
                for column in schema.columns
            ),
            previous_fingerprint=None,
            fingerprint=fingerprint,
            occurred_at=occurred_at,
            cause=SchemaChangeCause.BOOTSTRAP,
        )

    @property
    def _is_bootstrap(self) -> bool:
        return self.cause is SchemaChangeCause.BOOTSTRAP

    def _require_previous_fingerprint_unless_bootstrapping(self) -> None:
        if self._is_bootstrap != (self.previous_fingerprint is None):
            raise EventError(
                f"only a bootstrap has no previous fingerprint, got cause "
                f"{self.cause.value!r} with previous fingerprint "
                f"{self.previous_fingerprint!r}"
            )

    def _require_bootstrap_to_add_columns_only(self) -> None:
        if not self._is_bootstrap:
            return
        if any(change.kind is not ChangeKind.COLUMN_ADDED for change in self.changes):
            raise EventError("a bootstrap only adds columns")

    @property
    def event_id(self) -> str:
        return _identity_hash(self.type, self.table, self.change_id)

    def detail(self) -> dict[str, object]:
        return {
            "changeId": self.change_id,
            "changes": _changes_detail(self.changes),
            "previousFingerprint": self.previous_fingerprint,
            "fingerprint": self.fingerprint,
            "cause": self.cause.value,
        }


@dataclass(frozen=True, slots=True)
class SchemaChangeProposed:
    type: ClassVar[EventType] = EventType.SCHEMA_CHANGE_PROPOSED

    table: TableRef
    change_id: str
    changes: tuple[ResolvedChange, ...]
    sample: ObjectVersion
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_not_blank("change_id", self.change_id)
        _require_changes(self.type, self.changes)
        _require_aware("occurred_at", self.occurred_at)

    @property
    def event_id(self) -> str:
        return _identity_hash(self.type, self.table, self.change_id)

    def detail(self) -> dict[str, object]:
        return {
            "changeId": self.change_id,
            "changes": _resolved_changes_detail(self.changes),
            "sample": _object_detail(self.sample),
        }


@dataclass(frozen=True, slots=True)
class SchemaQuarantined:
    type: ClassVar[EventType] = EventType.SCHEMA_QUARANTINED

    table: TableRef
    change_id: str | None
    changes: tuple[ResolvedChange, ...]
    sample: ObjectVersion
    occurred_at: datetime
    reason: QuarantineReason | None = None

    def __post_init__(self) -> None:
        _require_aware("occurred_at", self.occurred_at)
        if self.reason is QuarantineReason.TABLE_MISSING:
            self._require_no_change_id_and_no_changes()
        else:
            self._require_change_id_and_changes()

    @classmethod
    def table_missing(
        cls, table: TableRef, sample: ObjectVersion, occurred_at: datetime
    ) -> SchemaQuarantined:
        return cls(
            table=table,
            change_id=None,
            changes=(),
            sample=sample,
            occurred_at=occurred_at,
            reason=QuarantineReason.TABLE_MISSING,
        )

    def _require_no_change_id_and_no_changes(self) -> None:
        if self.change_id is not None or self.changes:
            raise EventError(
                f"a {QuarantineReason.TABLE_MISSING.value} quarantine has no "
                f"change_id and no changes"
            )

    def _require_change_id_and_changes(self) -> None:
        if self.change_id is None:
            raise EventError("a quarantine of changes needs a change_id")
        _require_not_blank("change_id", self.change_id)
        _require_changes(self.type, self.changes)

    @property
    def event_id(self) -> str:
        if self.reason is QuarantineReason.TABLE_MISSING:
            return _identity_hash(
                self.type, self.table, self.reason.value, _object_identity(self.sample)
            )

        return _identity_hash(self.type, self.table, self.change_id)

    def detail(self) -> dict[str, object]:
        return {
            "changeId": self.change_id,
            "changes": _resolved_changes_detail(self.changes),
            "sample": _object_detail(self.sample),
            "reason": None if self.reason is None else self.reason.value,
        }


@dataclass(frozen=True, slots=True)
class ObjectRejected:
    type: ClassVar[EventType] = EventType.OBJECT_REJECTED

    table: TableRef
    version: ObjectVersion
    reason: str
    occurred_at: datetime
    write_ordinal: int = 0

    def __post_init__(self) -> None:
        _require_not_blank("reason", self.reason)
        _require_aware("occurred_at", self.occurred_at)
        _require_write_ordinal(self.write_ordinal)

    @classmethod
    def checksum_missing(
        cls,
        table: TableRef,
        version: ObjectVersion,
        occurred_at: datetime,
        write_ordinal: int = 0,
    ) -> ObjectRejected:
        return cls(
            table=table,
            version=version,
            reason=RejectionReason.CHECKSUM_MISSING.value,
            occurred_at=occurred_at,
            write_ordinal=write_ordinal,
        )

    @property
    def event_id(self) -> str:
        return _identity_hash(
            self.type,
            self.table,
            _written_object_identity(self.version, self.write_ordinal),
        )

    def detail(self) -> dict[str, object]:
        return {"object": _object_detail(self.version), "reason": self.reason}


@dataclass(frozen=True, slots=True)
class PartitionEmptyCandidate:
    type: ClassVar[EventType] = EventType.PARTITION_EMPTY_CANDIDATE

    partition: PartitionRef
    location: S3Location
    empty_since: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_aware("empty_since", self.empty_since)
        _require_aware("occurred_at", self.occurred_at)

    @property
    def table(self) -> TableRef:
        return self.partition.table

    @property
    def event_id(self) -> str:
        return _identity_hash(
            self.type, self.table, self.partition.values, _iso_utc(self.occurred_at)
        )

    def detail(self) -> dict[str, object]:
        return {
            "partition": self.partition.as_dict(),
            "location": self.location.uri,
            "emptySince": _iso_utc(self.empty_since),
        }


@dataclass(frozen=True, slots=True)
class PartitionRemoved:
    type: ClassVar[EventType] = EventType.PARTITION_REMOVED

    partition: PartitionRef
    location: S3Location
    reason: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_not_blank("reason", self.reason)
        _require_aware("occurred_at", self.occurred_at)

    @property
    def table(self) -> TableRef:
        return self.partition.table

    @property
    def event_id(self) -> str:
        return _identity_hash(
            self.type, self.table, self.partition.values, _iso_utc(self.occurred_at)
        )

    def detail(self) -> dict[str, object]:
        return {
            "partition": self.partition.as_dict(),
            "location": self.location.uri,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class LayoutViolation:
    type: ClassVar[EventType] = EventType.LAYOUT_VIOLATION

    table: TableRef
    key: ObjectKey
    reason: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        _require_not_blank("reason", self.reason)
        _require_aware("occurred_at", self.occurred_at)

    @property
    def event_id(self) -> str:
        return _identity_hash(self.type, self.table, self.key.uri)

    def detail(self) -> dict[str, object]:
        return {"object": {"uri": self.key.uri}, "reason": self.reason}


DomainEvent = (
    PartitionAvailable
    | SchemaChanged
    | SchemaChangeProposed
    | SchemaQuarantined
    | ObjectRejected
    | PartitionEmptyCandidate
    | PartitionRemoved
    | LayoutViolation
)


def _read_required(data: Mapping[str, object], key: str) -> object:
    if key not in data:
        raise EventError(f"envelope is missing {key!r}")

    return data[key]


def _read_text(data: Mapping[str, object], key: str) -> str:
    value = _read_required(data, key)
    if not isinstance(value, str):
        raise EventError(f"{key!r} must be text, got {value!r}")

    return value


def _read_integer(data: Mapping[str, object], key: str) -> int:
    value = _read_required(data, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise EventError(f"{key!r} must be an integer, got {value!r}")

    return value


def _read_mapping(data: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = _read_required(data, key)
    if not isinstance(value, Mapping):
        raise EventError(f"{key!r} must be an object, got {value!r}")

    return value


def _read_enum[MemberT: StrEnum](
    kind: type[MemberT], data: Mapping[str, object], key: str
) -> MemberT:
    text = _read_text(data, key)
    try:
        return kind(text)
    except ValueError as error:
        raise EventError(f"{key!r} is not a {kind.__name__}: {text!r}") from error


def _read_moment(data: Mapping[str, object], key: str) -> datetime:
    text = _read_text(data, key)
    try:
        return datetime.fromisoformat(text)
    except ValueError as error:
        raise EventError(f"{key!r} is not an ISO-8601 timestamp: {text!r}") from error


class _IsolatedDetail(Mapping[str, object]):
    __slots__ = ("_snapshot",)

    def __init__(self, detail: Mapping[str, object]) -> None:
        self._snapshot = deepcopy(dict(detail))

    def __getitem__(self, key: str) -> object:
        return deepcopy(self._snapshot[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._snapshot)

    def __len__(self) -> int:
        return len(self._snapshot)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._snapshot!r})"


@dataclass(frozen=True, slots=True)
class Provenance:
    mode: TableMode
    origin: EventOrigin
    correlation_id: str

    def __post_init__(self) -> None:
        _require_not_blank("correlation_id", self.correlation_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class Envelope:
    id: str
    type: EventType
    schema_version: int = SCHEMA_VERSION
    occurred_at: datetime
    deployment: str
    database: str
    table: str
    crawlio_version: str
    mode: TableMode
    origin: EventOrigin
    correlation_id: str
    detail: Mapping[str, object] = field(hash=False)

    def __post_init__(self) -> None:
        self._require_supported_schema_version()
        self._require_text_fields()
        self._require_aware_occurrence()
        self._normalise_occurrence_to_utc()
        self._isolate_detail()

    def _require_supported_schema_version(self) -> None:
        if type(self.schema_version) is not int or (
            self.schema_version != SCHEMA_VERSION
        ):
            raise EventError(
                f"schema version must be {SCHEMA_VERSION}, got {self.schema_version!r}"
            )

    def _require_text_fields(self) -> None:
        text_fields = {
            "id": self.id,
            "deployment": self.deployment,
            "database": self.database,
            "table": self.table,
            "crawlio_version": self.crawlio_version,
            "correlation_id": self.correlation_id,
        }
        for label, text in text_fields.items():
            _require_not_blank(label, text)

    def _require_aware_occurrence(self) -> None:
        _require_aware("occurred_at", self.occurred_at)

    def _normalise_occurrence_to_utc(self) -> None:
        object.__setattr__(self, "occurred_at", self.occurred_at.astimezone(UTC))

    def _isolate_detail(self) -> None:
        object.__setattr__(self, "detail", _IsolatedDetail(self.detail))

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "type": self.type.value,
            "schemaVersion": self.schema_version,
            "occurredAt": _iso_utc(self.occurred_at),
            "deployment": self.deployment,
            "database": self.database,
            "table": self.table,
            "crawlioVersion": self.crawlio_version,
            "mode": self.mode.value,
            "origin": self.origin.value,
            "correlationId": self.correlation_id,
            "detail": deepcopy(dict(self.detail)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Envelope:
        return cls(
            id=_read_text(data, "id"),
            type=_read_enum(EventType, data, "type"),
            schema_version=_read_integer(data, "schemaVersion"),
            occurred_at=_read_moment(data, "occurredAt"),
            deployment=_read_text(data, "deployment"),
            database=_read_text(data, "database"),
            table=_read_text(data, "table"),
            crawlio_version=_read_text(data, "crawlioVersion"),
            mode=_read_enum(TableMode, data, "mode"),
            origin=_read_enum(EventOrigin, data, "origin"),
            correlation_id=_read_text(data, "correlationId"),
            detail=_read_mapping(data, "detail"),
        )


@dataclass(frozen=True, slots=True)
class EnvelopeFactory:
    deployment: str
    crawlio_version: str

    def wrap(
        self,
        event: DomainEvent,
        mode: TableMode,
        origin: EventOrigin,
        correlation_id: str,
    ) -> Envelope:
        return Envelope(
            id=event.event_id,
            type=event.type,
            occurred_at=event.occurred_at,
            deployment=self.deployment,
            database=event.table.database,
            table=event.table.name,
            crawlio_version=self.crawlio_version,
            mode=mode,
            origin=origin,
            correlation_id=correlation_id,
            detail=event.detail(),
        )
