from dataclasses import dataclass
from datetime import UTC, datetime

from crawlio.domain.identity import etag_generation
from crawlio.ports.byte_source import InvalidByteRange, ObjectGenerationChanged

UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def whole_seconds_in_utc(key: str, moment: datetime) -> datetime:
    if moment.utcoffset() is None:
        raise ValueError(f"last modified {moment.isoformat()} of {key} has no timezone")

    return moment.astimezone(UTC).replace(microsecond=0)


@dataclass(frozen=True, slots=True)
class RangeRead:
    offset: int
    length: int


@dataclass(frozen=True, slots=True)
class ObjectGeneration:
    data: bytes
    etag: str
    last_modified: datetime


class InMemoryByteSource:
    def __init__(
        self,
        key: str,
        data: bytes,
        etag: str,
        last_modified: datetime = UNIX_EPOCH,
    ) -> None:
        self._key = key
        self._first_generation = ObjectGeneration(
            bytes(data), etag, whole_seconds_in_utc(key, last_modified)
        )
        self._current_generation = self._first_generation
        self._reads: list[RangeRead] = []
        self._last_modified: datetime | None = None

    @property
    def key(self) -> str:
        return self._key

    @property
    def size(self) -> int:
        return len(self._first_generation.data)

    @property
    def etag(self) -> str:
        return self._first_generation.etag

    @property
    def reads(self) -> tuple[RangeRead, ...]:
        return tuple(self._reads)

    @property
    def bytes_read(self) -> int:
        return sum(read.length for read in self._reads)

    @property
    def last_modified(self) -> datetime | None:
        return self._last_modified

    def overwrite(
        self, data: bytes, etag: str, last_modified: datetime | None = None
    ) -> None:
        self._current_generation = ObjectGeneration(
            bytes(data), etag, self._overwriting_last_modified(last_modified)
        )

    def read_range(self, offset: int, length: int) -> bytes:
        self._require_range_within_object(offset, length)
        self._require_matching_etag()
        self._require_range_within_current_generation(offset, length)
        self._reads.append(RangeRead(offset, length))
        self._remember_first_last_modified()

        return self._current_generation.data[offset : offset + length]

    def _overwriting_last_modified(self, last_modified: datetime | None) -> datetime:
        if last_modified is None:
            return self._current_generation.last_modified

        return whole_seconds_in_utc(self._key, last_modified)

    def _remember_first_last_modified(self) -> None:
        if self._last_modified is not None:
            return
        self._last_modified = self._current_generation.last_modified

    def _require_range_within_object(self, offset: int, length: int) -> None:
        if offset < 0 or length < 1 or offset + length > self.size:
            raise InvalidByteRange(
                f"cannot read {length} bytes at offset {offset} "
                f"of {self.size} byte object {self._key}"
            )

    def _require_range_within_current_generation(
        self, offset: int, length: int
    ) -> None:
        current_size = len(self._current_generation.data)
        if offset + length > current_size:
            raise InvalidByteRange(
                f"cannot read {length} bytes at offset {offset} "
                f"of {current_size} byte object {self._key}"
            )

    def _require_matching_etag(self) -> None:
        first_generation = etag_generation(self.etag)
        current_generation = etag_generation(self._current_generation.etag)
        if current_generation != first_generation:
            raise ObjectGenerationChanged(self._key, first_generation)
