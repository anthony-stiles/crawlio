from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, StrEnum, auto
from fnmatch import fnmatchcase

from crawlio.domain.evolution import EvolutionPolicy, ResolutionMode, SchemaComparator
from crawlio.domain.file_format import (
    CsvFormat,
    FileFormat,
    InspectionLimits,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.layout import PartitionLayout, S3Location
from crawlio.domain.schema import Schema, is_blank

KEY_SEPARATOR = "/"
RECURSIVE_SEGMENT = "**"
WILDCARD_SEGMENT = "*"


class ContractError(ValueError):
    pass


class TableMode(StrEnum):
    ACTIVE = "active"
    SHADOW = "shadow"


class IntegrityMode(StrEnum):
    ETAG = "etag"
    SHA256 = "sha256"


DEFAULT_INTEGRITY_MODE = IntegrityMode.ETAG


class AnyNameSegment(Enum):
    INSTANCE = auto()


GlobSegment = str | AnyNameSegment


def is_star_run(segment: str) -> bool:
    return bool(segment) and set(segment) == {WILDCARD_SEGMENT}


def name_matches_segment(segment: GlobSegment, name: str) -> bool:
    if isinstance(segment, AnyNameSegment):
        return True
    if is_star_run(segment):
        return bool(name)

    return fnmatchcase(name, segment)


def glob_segments(pattern: str) -> list[GlobSegment]:
    segments: list[GlobSegment] = list(pattern.split(KEY_SEPARATOR))
    if segments[-1] == RECURSIVE_SEGMENT:
        segments.append(AnyNameSegment.INSTANCE)

    return segments


def skip_recursive_segments(
    segments: Sequence[GlobSegment], positions: set[int]
) -> set[int]:
    reachable = set(positions)
    for index, segment in enumerate(segments):
        if index in reachable and segment == RECURSIVE_SEGMENT:
            reachable.add(index + 1)

    return reachable


def consume_name(
    segments: Sequence[GlobSegment], positions: set[int], name: str
) -> set[int]:
    consumed: set[int] = set()
    for index in skip_recursive_segments(segments, positions):
        if index == len(segments):
            continue
        if segments[index] == RECURSIVE_SEGMENT:
            consumed.add(index)
        elif name_matches_segment(segments[index], name):
            consumed.add(index + 1)

    return consumed


def glob_matches(pattern: str, relative: str) -> bool:
    segments = glob_segments(pattern)
    positions = {0}
    for name in relative.split(KEY_SEPARATOR):
        positions = consume_name(segments, positions, name)

    return len(segments) in skip_recursive_segments(segments, positions)


@dataclass(frozen=True, slots=True, kw_only=True)
class TableContract:
    deployment: str
    database: str
    name: str
    location: S3Location
    layout: PartitionLayout
    file_format: FileFormat
    baseline: Schema | None
    evolution: EvolutionPolicy
    mode: TableMode
    timezone: str
    inspection: InspectionLimits
    removal_grace: timedelta
    reconcile_lookback: timedelta
    exclude: tuple[str, ...]
    partition_index_name: str | None
    integrity: IntegrityMode = DEFAULT_INTEGRITY_MODE

    def __post_init__(self) -> None:
        self._require_identity()
        self._require_baseline_for_csv()
        self._require_baseline_apart_from_partition_keys()
        self._require_non_negative_removal_grace()
        self._require_positive_reconcile_lookback()

    @property
    def qualified_name(self) -> str:
        return f"{self.database}.{self.name}"

    def comparator(self) -> SchemaComparator:
        match self.file_format:
            case CsvFormat():
                return SchemaComparator(ResolutionMode.BY_POSITION)
            case JsonFormat():
                return SchemaComparator(ResolutionMode.BY_NAME, lenient_string=True)
            case ParquetFormat():
                return SchemaComparator(ResolutionMode.BY_NAME)

    def excludes(self, relative: str) -> bool:
        return any(glob_matches(pattern, relative) for pattern in self.exclude)

    def contains(self, bucket: str, key: str) -> bool:
        return self.location.contains(bucket, key)

    def _require_identity(self) -> None:
        for field_name in ("deployment", "database", "name"):
            if is_blank(getattr(self, field_name)):
                raise ContractError(f"{field_name} must not be blank")

    def _require_baseline_for_csv(self) -> None:
        if isinstance(self.file_format, CsvFormat) and self.baseline is None:
            raise ContractError(
                f"csv table {self.qualified_name} needs a baseline for its columns"
            )

    def _require_baseline_apart_from_partition_keys(self) -> None:
        if self.baseline is None:
            return
        partition_names = {name.lower() for name in self.layout.names}
        collisions = sorted(partition_names.intersection(self.baseline.names))
        if collisions:
            raise ContractError(
                f"baseline columns of {self.qualified_name} collide with "
                f"partition keys: {collisions}"
            )

    def _require_non_negative_removal_grace(self) -> None:
        if self.removal_grace < timedelta(0):
            raise ContractError(
                f"removal_grace must not be negative: {self.removal_grace}"
            )

    def _require_positive_reconcile_lookback(self) -> None:
        if self.reconcile_lookback <= timedelta(0):
            raise ContractError(
                f"reconcile_lookback must be positive: {self.reconcile_lookback}"
            )
