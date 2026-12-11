import base64
import hashlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from threading import Lock

from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import (
    ByteSource,
    InvalidByteRange,
    ObjectGenerationChanged,
    ObjectRemoved,
)
from crawlio.ports.clock import Clock

PREFIX_DELIMITER = "/"
UNCLOCKED_LAST_MODIFIED = datetime(1970, 1, 1, tzinfo=UTC)


def etag_of(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def sha256_checksum_of(data: bytes) -> ObjectChecksum:
    digest = base64.b64encode(hashlib.sha256(data).digest()).decode()

    return ObjectChecksum(digest, ChecksumType.FULL_OBJECT)


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: ObjectKey
    data: bytes
    version_id: str | None
    checksum: ObjectChecksum | None
    last_modified: datetime

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def etag(self) -> str:
        return etag_of(self.data)

    def as_listed(self) -> ObjectVersion:
        return ObjectVersion(
            self.key, self.size, self.etag, last_modified=self.last_modified
        )

    def as_written(self) -> ObjectVersion:
        return self.as_described(sequencer=None, with_checksum=True)

    def as_described(self, sequencer: str | None, with_checksum: bool) -> ObjectVersion:
        return ObjectVersion(
            self.key,
            self.size,
            self.etag,
            sequencer,
            self.version_id,
            self.checksum if with_checksum else None,
            last_modified=self.last_modified,
        )


StoredObjectLookup = Callable[[ObjectVersion], StoredObject]


@dataclass(frozen=True, slots=True)
class DeleteMarker:
    pass


ObjectRecord = StoredObject | DeleteMarker


def generation_change_of(version: ObjectVersion) -> ObjectGenerationChanged:
    return ObjectGenerationChanged(version.key.key, version.generation)


def removal_of(version: ObjectVersion) -> ObjectRemoved:
    return ObjectRemoved(version.key.key, version.generation)


def child_prefixes(location: S3Location, keys: Iterable[str]) -> list[S3Location]:
    below_location = (
        location.relative(key).partition(PREFIX_DELIMITER) for key in keys
    )
    child_segments = {
        head + PREFIX_DELIMITER for head, delimiter, _ in below_location if delimiter
    }

    return [
        S3Location(location.bucket, location.key_for(segment))
        for segment in sorted(child_segments)
    ]


class StoredObjectSource:
    def __init__(self, lookup: StoredObjectLookup, version: ObjectVersion) -> None:
        self._lookup = lookup
        self._version = version
        self._last_modified: datetime | None = None
        self._last_modified_lock = Lock()

    @property
    def key(self) -> str:
        return self._version.key.key

    @property
    def last_modified(self) -> datetime | None:
        return self._last_modified

    @property
    def size(self) -> int:
        return self._lookup(self._version).size

    @property
    def etag(self) -> str:
        return self._version.etag

    def read_range(self, offset: int, length: int) -> bytes:
        stored = self._lookup(self._version)
        self._require_range_within(stored, offset, length)
        data = stored.data[offset : offset + length]
        self._latch_last_modified(stored.last_modified)

        return data

    def _latch_last_modified(self, last_modified: datetime) -> None:
        with self._last_modified_lock:
            if self._last_modified is None:
                self._last_modified = last_modified

    def _require_range_within(
        self, stored: StoredObject, offset: int, length: int
    ) -> None:
        if offset < 0 or length < 1 or offset + length > stored.size:
            raise InvalidByteRange(
                f"cannot read {length} bytes at offset {offset} "
                f"of {stored.size} byte object {self.key}"
            )


class InMemoryObjectStore:
    def __init__(self, versioned: bool = False, clock: Clock | None = None) -> None:
        self._is_versioned = versioned
        self._clock = clock or ManualClock(UNCLOCKED_LAST_MODIFIED)
        self._histories: dict[ObjectKey, list[ObjectRecord]] = {}
        self._version_numbers = count(1)

    def put(
        self, key: ObjectKey, data: bytes, checksum: ObjectChecksum | None = None
    ) -> ObjectVersion:
        stored = StoredObject(
            key, data, self._next_version_id(), checksum, self._written_at()
        )
        self._record(key, stored)

        return stored.as_written()

    def delete(self, key: ObjectKey) -> None:
        if self._is_versioned:
            self._record(key, DeleteMarker())
        else:
            self._histories.pop(key, None)

    def delete_version(self, key: ObjectKey, version_id: str) -> None:
        retained = self._retained_version(key, version_id)
        if retained is None:
            return
        history = self._histories[key]
        history.remove(retained)
        if not history:
            del self._histories[key]

    def open(self, version: ObjectVersion) -> ByteSource:
        return StoredObjectSource(self._pinned_object, version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        stored = self._pinned_object(version)

        return stored.as_described(version.sequencer, with_checksum)

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        keys = [stored.key.key for stored in self._stored_under(location)]

        yield from child_prefixes(location, keys)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        versions = [stored.as_listed() for stored in self._stored_under(location)]

        yield from versions

    def _next_version_id(self) -> str | None:
        if not self._is_versioned:
            return None

        return f"version-{next(self._version_numbers):06d}"

    def _written_at(self) -> datetime:
        return self._clock.now().astimezone(UTC).replace(microsecond=0)

    def _record(self, key: ObjectKey, record: ObjectRecord) -> None:
        if self._is_versioned:
            self._histories.setdefault(key, []).append(record)
        else:
            self._histories[key] = [record]

    def _current_of(self, key: ObjectKey) -> StoredObject | None:
        history = self._histories.get(key)
        if history is None:
            return None
        newest = history[-1]
        if isinstance(newest, DeleteMarker):
            return None

        return newest

    def _retained_version(self, key: ObjectKey, version_id: str) -> StoredObject | None:
        for record in self._histories.get(key, []):
            if isinstance(record, StoredObject) and record.version_id == version_id:
                return record

        return None

    def _stored_under(self, location: S3Location) -> list[StoredObject]:
        current = (
            self._current_of(key)
            for key in self._histories
            if location.contains(key.bucket, key.key)
        )
        stored = [item for item in current if item is not None]

        return sorted(stored, key=lambda item: item.key.key)

    def _pinned_object(self, version: ObjectVersion) -> StoredObject:
        if version.version_id is None:
            return self._pinned_by_etag(version)
        if not self._is_versioned:
            raise generation_change_of(version)
        retained = self._retained_version(version.key, version.version_id)
        if retained is None:
            raise removal_of(version)

        return retained

    def _pinned_by_etag(self, version: ObjectVersion) -> StoredObject:
        current = self._current_of(version.key)
        if current is None:
            raise removal_of(version)
        if current.etag != version.etag:
            raise generation_change_of(version)

        return current
