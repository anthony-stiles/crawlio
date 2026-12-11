from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from operator import attrgetter

from crawlio.application.partition_contents import PartitionContents
from crawlio.application.reconcile import ReconcilePlanner, ReconcileScope
from crawlio.domain.catalog import CatalogPartition, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import PartitionKey, PartitionLayout, S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import PartitionState, PartitionStatus
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.object_store import ObjectStore

from .application_fixtures import (
    BUCKET,
    DAILY_LAYOUT,
    DATABASE,
    NOW,
    REGION_LAYOUT,
    UNPARTITIONED_LAYOUT,
    Lake,
    table_contract,
)

YEAR_LAYOUT = PartitionLayout((PartitionKey.hive("year", pattern=r"\d{4}"),))
HOURLY = table_contract()
DAILY = table_contract(layout=DAILY_LAYOUT)
REGIONAL = table_contract(layout=REGION_LAYOUT)
YEARLY = table_contract(layout=YEAR_LAYOUT)
UNPARTITIONED = table_contract(layout=UNPARTITIONED_LAYOUT)
NEW_YORK = table_contract(timezone="America/New_York")
KOLKATA = table_contract(timezone="Asia/Kolkata")
EXCLUDING = table_contract(exclude=("**/archive/", "**/arrivalHour=13/"))
LONG_GRACE = timedelta(hours=2)
LONG_GRACE_CONTRACT = table_contract(removal_grace=LONG_GRACE)
INVENTORY_REF = TableRef(DATABASE, "inventory")
RECENT = ReconcileScope.recent(timedelta(hours=3))
EVERYTHING = ReconcileScope.all()
ONE_SECOND = timedelta(seconds=1)
DAY_PREFIX = "arrivalYear=2026/arrivalMonth=10/arrivalDay=28/"
NEXT_DAY_PREFIX = "arrivalYear=2026/arrivalMonth=10/arrivalDay=29/"

HOUR_12 = ("2026", "10", "28", "12")
HOUR_13 = ("2026", "10", "28", "13")
HOUR_14 = ("2026", "10", "28", "14")
HOUR_15 = ("2026", "10", "28", "15")


def hour_values(hour: str) -> PartitionValues:
    return ("2026", "10", "28", hour)


def moment(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def table_directory(relative: str) -> S3Location:
    return S3Location(BUCKET, f"lake/inventory/{relative}")


def hour_directory(values: PartitionValues) -> S3Location:
    year, month, day, hour = values

    return table_directory(
        f"arrivalYear={year}/arrivalMonth={month}/arrivalDay={day}/arrivalHour={hour}/"
    )


def reconcile_item(
    action: ReconcileAction,
    values: PartitionValues,
    location: S3Location,
    apply: bool = False,
) -> ReconcileItem:
    return ReconcileItem(INVENTORY_REF, values, action, location, apply)


def register(values: PartitionValues, apply: bool = False) -> ReconcileItem:
    return reconcile_item(
        ReconcileAction.REGISTER, values, hour_directory(values), apply
    )


def mark_empty(values: PartitionValues, apply: bool = False) -> ReconcileItem:
    return reconcile_item(
        ReconcileAction.MARK_EMPTY, values, hour_directory(values), apply
    )


def remove(values: PartitionValues, apply: bool = False) -> ReconcileItem:
    return reconcile_item(ReconcileAction.REMOVE, values, hour_directory(values), apply)


def violation(location: S3Location, apply: bool = False) -> ReconcileItem:
    return reconcile_item(ReconcileAction.REPORT_VIOLATION, (), location, apply)


def put_data(
    lake: Lake, values: PartitionValues, contract: TableContract = HOURLY
) -> None:
    lake.put_in_partition(contract, values, "part-0.parquet", b"data")


def put_stray(lake: Lake, relative: str) -> None:
    lake.put(ObjectKey(BUCKET, f"lake/inventory/{relative}"), b"stray")


def add_misfit_partition(
    lake: Lake,
    contract: TableContract,
    values: PartitionValues,
    location: S3Location,
) -> None:
    table = lake.table(contract)
    assert table is not None
    lake.catalog.create_partitions(table, [CatalogPartition(values, location)])


def partition_ref(values: PartitionValues) -> PartitionRef:
    return PartitionRef(INVENTORY_REF, HOURLY.layout.names, values)


def save_empty_candidate(
    lake: Lake, values: PartitionValues, empty_since: datetime
) -> PartitionState:
    state = PartitionState(
        partition_ref(values),
        PartitionStatus.EMPTY_CANDIDATE,
        hour_directory(values),
        empty_since,
        empty_since,
    )
    lake.state.save_partition(state)

    return state


def save_status(lake: Lake, values: PartitionValues, status: PartitionStatus) -> None:
    lake.state.save_partition(
        PartitionState(partition_ref(values), status, hour_directory(values), None, NOW)
    )


def planner_for(
    lake: Lake, contract: TableContract, objects: ObjectStore | None = None
) -> ReconcilePlanner:
    store: ObjectStore = lake.objects if objects is None else objects
    contents = PartitionContents(store, lake.registry(contract))

    return ReconcilePlanner(lake.owned, store, contents, lake.state, lake.clock)


def plan(
    lake: Lake,
    contract: TableContract,
    scope: ReconcileScope,
    apply: bool = False,
    objects: ObjectStore | None = None,
) -> list[ReconcileItem]:
    return list(planner_for(lake, contract, objects).plan(contract, scope, apply))


def by_uri(locations: list[S3Location]) -> list[S3Location]:
    return sorted(locations, key=attrgetter("uri"))


def seed_every_action(lake: Lake) -> None:
    lake.create_table(HOURLY)
    put_data(lake, HOUR_15)
    lake.add_catalog_partition(HOURLY, HOUR_13)
    save_empty_candidate(lake, HOUR_13, NOW - HOURLY.removal_grace)
    lake.add_catalog_partition(HOURLY, HOUR_14)
    put_stray(lake, f"{DAY_PREFIX}tmp/part-0.parquet")


def seed_a_busy_table(lake: Lake) -> None:
    lake.create_table(HOURLY)
    for values in (
        ("2026", "10", "01", "16"),
        ("2026", "10", "10", "16"),
        ("2026", "10", "24", "16"),
        ("2026", "10", "25", "16"),
        ("2026", "10", "26", "16"),
        ("2026", "10", "27", "16"),
        ("2026", "10", "28", "14"),
        ("2026", "09", "28", "16"),
        ("2025", "10", "28", "16"),
    ):
        put_data(lake, values)


class CountingObjectStore:
    def __init__(self, delegate: ObjectStore) -> None:
        self._delegate = delegate
        self.prefix_listings: list[S3Location] = []
        self.object_listings: list[S3Location] = []

    def open(self, version: ObjectVersion) -> ByteSource:
        return self._delegate.open(version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        return self._delegate.head(version, with_checksum)

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        self.prefix_listings.append(location)

        return self._delegate.list_prefixes(location)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        self.object_listings.append(location)

        return self._delegate.list_objects(location)
