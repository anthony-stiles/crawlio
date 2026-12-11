from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

TABLE_SEPARATOR = "."
PARTITION_PATH_SEPARATOR = "/"
BUCKET_KEY_SEPARATOR = "/"
ETAG_QUOTE = '"'
NULL_VERSION_ID = "null"
VERSION_ID_GENERATION_PREFIX = "v:"
SHA256_GENERATION_PREFIX = "s:sha256:"
ETAG_GENERATION_PREFIX = "e:"
SHA256_DIGEST_SIZE = 32
PART_COUNT_SEPARATOR = "-"
PART_COUNT_PATTERN = re.compile(r"[1-9][0-9]*")
LAST_MODIFIED_LABEL = "last modified"
SEQUENCER_WIDTH = 32
HEX_DIGITS_PATTERN = re.compile(r"[0-9A-Fa-f]+")


class IdentityError(ValueError):
    pass


def _is_canonical_base64_sha256(text: str) -> bool:
    try:
        digest = base64.b64decode(text, validate=True)
    except ValueError:
        return False

    return (
        len(digest) == SHA256_DIGEST_SIZE and base64.b64encode(digest).decode() == text
    )


def _unquoted_etag(etag: str) -> str:
    return etag.strip(ETAG_QUOTE)


def etag_generation(etag: str) -> str:
    return f"{ETAG_GENERATION_PREFIX}{_unquoted_etag(etag)}"


def _require_not_blank(label: str, text: str) -> None:
    if not text.strip():
        raise IdentityError(f"{label} must not be blank, got {text!r}")


def _utc_when_given(label: str, moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.utcoffset() is None:
        raise IdentityError(f"{label} must be timezone-aware, got {moment!r}")
    try:
        return moment.astimezone(UTC)
    except OverflowError as error:
        raise IdentityError(
            f"{label} cannot be expressed in UTC, got {moment!r}"
        ) from error


def _require_table_part(label: str, part: str) -> None:
    _require_not_blank(label, part)
    if TABLE_SEPARATOR in part:
        raise IdentityError(
            f"{label} must not contain {TABLE_SEPARATOR!r}, got {part!r}"
        )


def _require_partition_value(value: str) -> None:
    if not value:
        raise IdentityError("partition value must not be empty")
    if PARTITION_PATH_SEPARATOR in value:
        raise IdentityError(
            f"partition value must not contain {PARTITION_PATH_SEPARATOR!r}, "
            f"got {value!r}"
        )


@dataclass(frozen=True, slots=True)
class TableRef:
    database: str
    name: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "database", self.database.lower())
        object.__setattr__(self, "name", self.name.lower())
        _require_table_part("database", self.database)
        _require_table_part("table name", self.name)

    @classmethod
    def parse(cls, text: str) -> TableRef:
        if text.count(TABLE_SEPARATOR) != 1:
            raise IdentityError(
                f"table reference must look like 'database.name', got {text!r}"
            )
        database, name = text.split(TABLE_SEPARATOR)

        return cls(database, name)

    @property
    def qualified_name(self) -> str:
        return f"{self.database}{TABLE_SEPARATOR}{self.name}"


@dataclass(frozen=True, slots=True)
class ObjectKey:
    bucket: str
    key: str

    def __post_init__(self) -> None:
        _require_not_blank("bucket", self.bucket)
        _require_not_blank("object key", self.key)
        self._require_bucket_without_separator()

    def _require_bucket_without_separator(self) -> None:
        if BUCKET_KEY_SEPARATOR in self.bucket:
            raise IdentityError(
                f"bucket must not contain {BUCKET_KEY_SEPARATOR!r}, got {self.bucket!r}"
            )

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.key}"


class ChecksumType(StrEnum):
    FULL_OBJECT = "FULL_OBJECT"
    COMPOSITE = "COMPOSITE"


@dataclass(frozen=True, slots=True)
class ObjectChecksum:
    sha256: str
    checksum_type: ChecksumType

    def __post_init__(self) -> None:
        digest, separator, part_count = self.sha256.partition(PART_COUNT_SEPARATOR)
        self._require_canonical_digest(digest)
        if separator:
            self._require_composite_when_part_count_given()
            self._require_positive_part_count(part_count)
        else:
            self._require_part_count_when_composite()

    def _require_canonical_digest(self, digest: str) -> None:
        if not _is_canonical_base64_sha256(digest):
            raise IdentityError(
                f"sha256 must be the canonical base64 of a {SHA256_DIGEST_SIZE}-byte "
                f"digest, got {self.sha256!r}"
            )

    def _require_composite_when_part_count_given(self) -> None:
        if self.checksum_type is not ChecksumType.COMPOSITE:
            raise IdentityError(
                f"only a {ChecksumType.COMPOSITE.value} checksum carries a part "
                f"count, got {self.sha256!r} as {self.checksum_type.value}"
            )

    def _require_part_count_when_composite(self) -> None:
        if self.checksum_type is ChecksumType.COMPOSITE:
            raise IdentityError(
                f"a {ChecksumType.COMPOSITE.value} checksum needs a part count "
                f"after {PART_COUNT_SEPARATOR!r}, got {self.sha256!r}"
            )

    def _require_positive_part_count(self, part_count: str) -> None:
        if PART_COUNT_PATTERN.fullmatch(part_count) is None:
            raise IdentityError(
                f"the part count after {PART_COUNT_SEPARATOR!r} must be a positive "
                f"integer without leading zeros, got {self.sha256!r}"
            )


@dataclass(frozen=True, slots=True, order=True)
class Sequencer:
    value: str

    def __post_init__(self) -> None:
        _require_not_blank("sequencer", self.value)
        self._require_hex_digits()
        significant_digits = self.value.upper().lstrip("0")
        self._require_within_width(significant_digits)
        object.__setattr__(
            self, "value", significant_digits.rjust(SEQUENCER_WIDTH, "0")
        )

    def _require_hex_digits(self) -> None:
        if HEX_DIGITS_PATTERN.fullmatch(self.value) is None:
            raise IdentityError(f"sequencer must be hex digits, got {self.value!r}")

    def _require_within_width(self, significant_digits: str) -> None:
        if len(significant_digits) > SEQUENCER_WIDTH:
            raise IdentityError(
                f"sequencer must have at most {SEQUENCER_WIDTH} significant digits, "
                f"got {self.value!r}"
            )


@dataclass(frozen=True, slots=True, eq=False)
class ObjectVersion:
    key: ObjectKey
    size: int
    etag: str
    sequencer: str | None = None
    version_id: str | None = None
    checksum: ObjectChecksum | None = None
    last_modified: datetime | None = None

    def __post_init__(self) -> None:
        self._strip_etag_quotes()
        self._ignore_null_version_id()
        self._normalise_last_modified()
        self._require_size_of_zero_or_more()
        self._require_etag()
        self._require_sequencer_when_given()
        self._require_version_id_when_given()

    def _strip_etag_quotes(self) -> None:
        object.__setattr__(self, "etag", _unquoted_etag(self.etag))

    def _normalise_last_modified(self) -> None:
        object.__setattr__(
            self,
            "last_modified",
            _utc_when_given(LAST_MODIFIED_LABEL, self.last_modified),
        )

    def _ignore_null_version_id(self) -> None:
        if self.version_id == NULL_VERSION_ID:
            object.__setattr__(self, "version_id", None)

    def _require_size_of_zero_or_more(self) -> None:
        if self.size < 0:
            raise IdentityError(f"size must be zero or more, got {self.size!r}")

    def _require_etag(self) -> None:
        _require_not_blank("etag", self.etag)

    def _require_sequencer_when_given(self) -> None:
        if self.sequencer is not None:
            _require_not_blank("sequencer", self.sequencer)

    def _require_version_id_when_given(self) -> None:
        if self.version_id is not None:
            _require_not_blank("version id", self.version_id)

    @property
    def generation(self) -> str:
        if self.version_id is not None:
            return f"{VERSION_ID_GENERATION_PREFIX}{self.version_id}"
        if self.checksum is not None:
            return f"{SHA256_GENERATION_PREFIX}{self.checksum.sha256}"

        return etag_generation(self.etag)

    @property
    def generation_can_repeat(self) -> bool:
        return self.version_id is None

    @property
    def identity(self) -> tuple[ObjectKey, str]:
        return (self.key, self.generation)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ObjectVersion):
            return NotImplemented

        return self.identity == other.identity

    def __hash__(self) -> int:
        return hash(self.identity)


def _later[Moment: (Sequencer, datetime)](
    first: Moment | None, second: Moment | None
) -> Moment | None:
    if first is None:
        return second
    if second is None:
        return first

    return max(first, second)


@dataclass(frozen=True, slots=True)
class WriteEvidence:
    sequencer: Sequencer | None = None
    last_modified: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "last_modified",
            _utc_when_given(LAST_MODIFIED_LABEL, self.last_modified),
        )
        self._require_some_evidence()

    def _require_some_evidence(self) -> None:
        if self.sequencer is None and self.last_modified is None:
            raise IdentityError("write evidence needs a sequencer or a last modified")

    def describes_a_newer_write_than(self, other: WriteEvidence) -> bool:
        if self.sequencer is not None and other.sequencer is not None:
            return self.sequencer > other.sequencer
        if self.last_modified is not None and other.last_modified is not None:
            return self.last_modified > other.last_modified

        return False

    def describes_the_same_write_as(self, other: WriteEvidence) -> bool:
        if self.sequencer is not None and other.sequencer is not None:
            return self.sequencer == other.sequencer
        if self.last_modified is not None and other.last_modified is not None:
            return self.last_modified == other.last_modified

        return False

    def merged_with(self, seen: WriteEvidence) -> WriteEvidence:
        if self.sequencer is None:
            return self._merged_with_a_time_alone(seen)
        if seen.describes_a_newer_write_than(self):
            return seen
        if self.describes_the_same_write_as(seen):
            return WriteEvidence(
                _later(self.sequencer, seen.sequencer),
                _later(self.last_modified, seen.last_modified),
            )

        return self

    def _merged_with_a_time_alone(self, seen: WriteEvidence) -> WriteEvidence:
        if seen.describes_a_newer_write_than(self):
            return WriteEvidence(last_modified=seen.last_modified)

        return self


@dataclass(frozen=True, slots=True)
class PartitionRef:
    table: TableRef
    keys: tuple[str, ...]
    values: tuple[str, ...]

    def __post_init__(self) -> None:
        self._require_keys()
        self._require_one_value_per_key()
        self._require_named_keys()
        self._require_unique_keys()
        self._require_usable_values()

    def _require_keys(self) -> None:
        if not self.keys:
            raise IdentityError("partition keys must not be empty")

    def _require_one_value_per_key(self) -> None:
        if len(self.keys) != len(self.values):
            raise IdentityError(
                f"expected {len(self.keys)} partition values but got {len(self.values)}"
            )

    def _require_named_keys(self) -> None:
        for key in self.keys:
            _require_not_blank("partition key", key)

    def _require_unique_keys(self) -> None:
        if len(set(self.keys)) != len(self.keys):
            raise IdentityError(f"partition keys must be unique, got {self.keys!r}")

    def _require_usable_values(self) -> None:
        for value in self.values:
            _require_partition_value(value)

    @property
    def path(self) -> str:
        return PARTITION_PATH_SEPARATOR.join(self.values)

    def as_dict(self) -> dict[str, str]:
        return dict(zip(self.keys, self.values, strict=True))
