from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock


class CrashPointError(ValueError):
    pass


class PortCall(StrEnum):
    CATALOG_GET_TABLE = "catalog.get_table"
    CATALOG_CREATE_TABLE = "catalog.create_table"
    CATALOG_UPDATE_SCHEMA = "catalog.update_schema"
    CATALOG_RESTORE = "catalog.restore"
    CATALOG_GET_PARTITIONS = "catalog.get_partitions"
    CATALOG_LIST_PARTITIONS = "catalog.list_partitions"
    CATALOG_CREATE_PARTITIONS = "catalog.create_partitions"
    CATALOG_DELETE_PARTITIONS = "catalog.delete_partitions"
    STATE_REMEMBER_SCHEMA = "state.remember_schema"
    STATE_REMEMBERED_SCHEMA = "state.remembered_schema"
    STATE_RECORD_CHANGE = "state.record_change"
    STATE_ADD_CHANGE = "state.add_change"
    STATE_FIND_CHANGE = "state.find_change"
    STATE_CHANGES = "state.changes"
    STATE_FIND_PARTITION = "state.find_partition"
    STATE_SAVE_PARTITION = "state.save_partition"
    STATE_PARTITIONS_WITH_STATUS = "state.partitions_with_status"
    STATE_RECORD_RUN = "state.record_run"
    STATE_FIND_RUN = "state.find_run"
    RECEIPTS_CLAIM = "receipts.claim"
    RECEIPTS_STAGE = "receipts.stage"
    RECEIPTS_COMPLETE = "receipts.complete"
    RECEIPTS_RELEASE = "receipts.release"
    RECEIPTS_RECEIPTS_FOR_TABLE = "receipts.receipts_for_table"
    RECEIPTS_RECEIPTS_FOR_OBJECT = "receipts.receipts_for_object"
    RECEIPTS_REOPEN = "receipts.reopen"
    RECEIPTS_REOPENED_FOR_TABLE = "receipts.reopened_for_table"
    RECEIPTS_REOPEN_REWRITTEN = "receipts.reopen_rewritten"
    SINK_PUBLISH = "sink.publish"
    ARCHIVE_PUT = "archive.put"
    ARCHIVE_GET = "archive.get"
    TABLE_VERSIONS_LIST_VERSIONS = "table_versions.list_versions"
    TABLE_VERSIONS_DELETE_VERSIONS = "table_versions.delete_versions"
    OBJECTS_OPEN = "objects.open"
    OBJECTS_HEAD = "objects.head"
    OBJECTS_LIST_PREFIXES = "objects.list_prefixes"
    OBJECTS_LIST_OBJECTS = "objects.list_objects"

    @property
    def is_write(self) -> bool:
        return self in WRITE_CALLS


WRITE_CALLS = frozenset(
    {
        PortCall.CATALOG_CREATE_TABLE,
        PortCall.CATALOG_UPDATE_SCHEMA,
        PortCall.CATALOG_RESTORE,
        PortCall.CATALOG_CREATE_PARTITIONS,
        PortCall.CATALOG_DELETE_PARTITIONS,
        PortCall.STATE_REMEMBER_SCHEMA,
        PortCall.STATE_RECORD_CHANGE,
        PortCall.STATE_ADD_CHANGE,
        PortCall.STATE_SAVE_PARTITION,
        PortCall.STATE_RECORD_RUN,
        PortCall.RECEIPTS_CLAIM,
        PortCall.RECEIPTS_STAGE,
        PortCall.RECEIPTS_COMPLETE,
        PortCall.RECEIPTS_RELEASE,
        PortCall.RECEIPTS_REOPEN,
        PortCall.RECEIPTS_REOPEN_REWRITTEN,
        PortCall.SINK_PUBLISH,
        PortCall.ARCHIVE_PUT,
        PortCall.TABLE_VERSIONS_DELETE_VERSIONS,
    }
)


class CrashTiming(StrEnum):
    BEFORE = "before"
    AFTER = "after"


@dataclass(frozen=True, slots=True)
class CrashPoint:
    call: PortCall
    timing: CrashTiming
    occurrence: int = 1

    def __post_init__(self) -> None:
        require_occurrence(self.occurrence)

    @classmethod
    def around(cls, calls: Iterable[PortCall]) -> tuple[CrashPoint, ...]:
        return tuple(cls(call, timing) for call in calls for timing in CrashTiming)

    def __str__(self) -> str:
        return f"{self.timing} {self.call} #{self.occurrence}"


@dataclass(frozen=True, slots=True)
class FailurePoint:
    call: PortCall
    timing: CrashTiming
    error: Exception
    occurrence: int = 1

    def __post_init__(self) -> None:
        require_occurrence(self.occurrence)

    @property
    def point(self) -> CrashPoint:
        return CrashPoint(self.call, self.timing, self.occurrence)

    def __str__(self) -> str:
        return (
            f"{self.timing} {self.call} #{self.occurrence} "
            f"raises {type(self.error).__name__}"
        )


type Point = CrashPoint | FailurePoint


def require_occurrence(occurrence: int) -> None:
    if type(occurrence) is not int or occurrence < 1:
        raise CrashPointError(
            f"occurrence must be a whole number of at least 1, got {occurrence!r}"
        )


def site_of(point: Point) -> CrashPoint:
    return point if isinstance(point, CrashPoint) else point.point


class SimulatedCrash(BaseException):
    def __init__(self, point: CrashPoint) -> None:
        super().__init__(f"simulated crash {point}")
        self.point = point


class CrashPlan:
    def __init__(self, *points: Point) -> None:
        self._lock = Lock()
        self._pending = self._index_by_site(points)
        self._fired: list[Point] = []
        self._calls: Counter[PortCall] = Counter()

    @property
    def fired(self) -> tuple[Point, ...]:
        with self._lock:
            return tuple(self._fired)

    @property
    def pending(self) -> tuple[Point, ...]:
        with self._lock:
            return tuple(self._pending.values())

    def calls_to(self, call: PortCall) -> int:
        with self._lock:
            return self._calls[call]

    def run[T](self, call: PortCall, operation: Callable[[], T]) -> T:
        occurrence = self._count(call)
        self._raise_if_armed(CrashPoint(call, CrashTiming.BEFORE, occurrence))
        result = operation()
        self._raise_if_armed(CrashPoint(call, CrashTiming.AFTER, occurrence))

        return result

    @staticmethod
    def _index_by_site(points: tuple[Point, ...]) -> dict[CrashPoint, Point]:
        by_site: dict[CrashPoint, Point] = {}
        for point in points:
            site = site_of(point)
            if site in by_site:
                raise CrashPointError(f"crash point given twice: {point}")
            by_site[site] = point

        return by_site

    def _count(self, call: PortCall) -> int:
        with self._lock:
            self._calls[call] += 1

            return self._calls[call]

    def _raise_if_armed(self, site: CrashPoint) -> None:
        point = self._disarm(site)
        if isinstance(point, FailurePoint):
            raise point.error
        if point is not None:
            raise SimulatedCrash(point)

    def _disarm(self, site: CrashPoint) -> Point | None:
        with self._lock:
            point = self._pending.pop(site, None)
            if point is not None:
                self._fired.append(point)

            return point
