from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.reconcile import ReconcileError, ReconcileScope
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import TableRef
from crawlio.domain.layout import PartitionKey, PartitionLayout, S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem

from .application_fixtures import DEPLOYMENT, NOW, Lake, table_contract
from .reconcile_fixtures import (
    DAILY,
    DAY_PREFIX,
    EVERYTHING,
    HOUR_13,
    HOUR_14,
    HOUR_15,
    HOURLY,
    INVENTORY_REF,
    KOLKATA,
    NEW_YORK,
    ONE_SECOND,
    RECENT,
    REGIONAL,
    UNPARTITIONED,
    YEARLY,
    CountingObjectStore,
    add_misfit_partition,
    by_uri,
    hour_directory,
    hour_values,
    mark_empty,
    moment,
    plan,
    planner_for,
    put_data,
    put_stray,
    reconcile_item,
    register,
    remove,
    save_empty_candidate,
    seed_a_busy_table,
    seed_every_action,
    table_directory,
    violation,
)

THREE_HOURS = timedelta(hours=3)
NOON = moment(2026, 10, 28, 12)
YESTERDAY_PREFIX = "arrivalYear=2026/arrivalMonth=10/arrivalDay=27/"
SINCE_THREE_HOURS_AGO = ReconcileScope.since(NOW - THREE_HOURS)
FUTURE_SCOPE = ReconcileScope.since(NOW + ONE_SECOND)
NEW_YORK_ZONE = ZoneInfo("America/New_York")
KOLKATA_ZONE = ZoneInfo("Asia/Kolkata")
UNPADDED_MONTH_LAYOUT = PartitionLayout(
    (
        PartitionKey.hive("year", pattern=r"\d{4}"),
        PartitionKey.hive("month", pattern=r"\d{1}"),
    )
)


def october(day: str, hour: str) -> PartitionValues:
    return ("2026", "10", day, hour)


def hours_from(first: datetime, count: int) -> list[PartitionValues]:
    hours = (first + timedelta(hours=offset) for offset in range(count))

    return [tuple(f"{hour:%Y %m %d %H}".split()) for hour in hours]


OFFSET_STARTS_AT_NOON_UTC = [
    pytest.param(datetime(2026, 10, 28, 12, tzinfo=ZoneInfo("UTC")), id="utc-zone"),
    pytest.param(
        datetime(2026, 10, 28, 8, tzinfo=NEW_YORK_ZONE), id="behind-utc-in-summer"
    ),
    pytest.param(
        datetime(2026, 10, 28, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        id="half-hour-ahead-of-utc",
    ),
    pytest.param(
        datetime(2026, 10, 29, 1, tzinfo=ZoneInfo("Pacific/Auckland")),
        id="a-day-ahead-of-utc",
    ),
]
FIRST_HOUR_BY_START = [
    pytest.param(moment(2026, 10, 28, 12, 30), 12, id="mid-hour"),
    pytest.param(moment(2026, 10, 28, 12), 12, id="exactly-on-the-hour"),
    pytest.param(moment(2026, 10, 28, 11, 59), 11, id="a-minute-before-the-hour"),
    pytest.param(moment(2026, 10, 28, 15), 15, id="top-of-the-current-hour"),
    pytest.param(
        moment(2026, 10, 28, 14, 59), 14, id="a-minute-before-the-current-hour"
    ),
]
CALENDAR_CROSSINGS = [
    pytest.param(
        moment(2026, 10, 29, 0, 10),
        moment(2026, 10, 28, 23, 50),
        hours_from(moment(2026, 10, 28, 22), 4),
        hours_from(moment(2026, 10, 28, 23), 2),
        id="midnight",
    ),
    pytest.param(
        moment(2026, 11, 1, 1, 10),
        moment(2026, 10, 31, 23, 50),
        hours_from(moment(2026, 10, 31, 22), 5),
        hours_from(moment(2026, 10, 31, 23), 3),
        id="month-end",
    ),
    pytest.param(
        moment(2027, 1, 1, 0, 40),
        moment(2026, 12, 31, 22, 10),
        hours_from(moment(2026, 12, 31, 21), 5),
        hours_from(moment(2026, 12, 31, 22), 3),
        id="year-end",
    ),
]
EQUIVALENT_LOOKBACKS = [
    pytest.param(timedelta(hours=1), id="an-hour"),
    pytest.param(THREE_HOURS, id="three-hours"),
    pytest.param(timedelta(hours=18), id="across-midnight"),
    pytest.param(timedelta(hours=72), id="the-default-lookback"),
    pytest.param(timedelta(days=8), id="over-a-week"),
]
EVERY_KIND_OF_LAYOUT = [
    pytest.param(HOURLY, id="hourly"),
    pytest.param(DAILY, id="daily"),
    pytest.param(YEARLY, id="year-only"),
    pytest.param(REGIONAL, id="non-time"),
    pytest.param(UNPARTITIONED, id="unpartitioned"),
]


class UnknownOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


class RecordingCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self.reads.append("get_table")

        return super().get_table(ref)

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        self.reads.append("get_partitions")

        return super().get_partitions(table, values)

    def list_partitions(self, table: CatalogTable) -> Iterator[CatalogPartition]:
        self.reads.append("list_partitions")

        return super().list_partitions(table)


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


def lake_with_recording_catalog() -> tuple[Lake, RecordingCatalog]:
    catalog = RecordingCatalog()
    lake = replace(
        Lake.create(), catalog=catalog, owned=OwnedCatalog(catalog, DEPLOYMENT)
    )

    return lake, catalog


def start_of(scope: ReconcileScope) -> datetime:
    assert scope.start is not None

    return scope.start


def day_directory(day: str, month: str = "10") -> S3Location:
    return table_directory(f"arrivalYear=2026/arrivalMonth={month}/arrivalDay={day}/")


def put_all(
    lake: Lake, all_values: Sequence[PartitionValues], contract: TableContract = HOURLY
) -> None:
    for values in all_values:
        put_data(lake, values, contract)


def registrations(all_values: Sequence[PartitionValues]) -> list[ReconcileItem]:
    return [register(values) for values in all_values]


def rejection_message(
    lake: Lake, contract: TableContract, scope: ReconcileScope
) -> str:
    with pytest.raises(ReconcileError) as rejection:
        plan(lake, contract, scope)

    return str(rejection.value)


def seed_mixed_table(lake: Lake) -> None:
    seed_a_busy_table(lake)
    lake.add_catalog_partition(HOURLY, HOUR_13)
    save_empty_candidate(lake, HOUR_13, NOW - HOURLY.removal_grace)
    lake.add_catalog_partition(HOURLY, october("27", "10"))
    put_stray(lake, f"{DAY_PREFIX}tmp/part-0.parquet")
    put_stray(lake, f"{YESTERDAY_PREFIX}tmp/part-0.parquet")


class TestReconcileScopeSince:
    def test_keeps_a_utc_start_and_has_no_lookback(self) -> None:
        scope = ReconcileScope.since(NOON)

        assert start_of(scope) == NOON
        assert scope.lookback is None

    @pytest.mark.parametrize("start", OFFSET_STARTS_AT_NOON_UTC)
    def test_normalises_an_offset_aware_start_to_utc(self, start: datetime) -> None:
        scope = ReconcileScope.since(start)

        assert start_of(scope).isoformat() == "2026-10-28T12:00:00+00:00"

    def test_rejects_a_start_without_a_timezone(self) -> None:
        with pytest.raises(ReconcileError):
            ReconcileScope.since(datetime(2026, 10, 28, 12))

    def test_rejects_a_start_whose_timezone_reports_no_offset(self) -> None:
        start = datetime(2026, 10, 28, 12, tzinfo=UnknownOffset())

        with pytest.raises(ReconcileError):
            ReconcileScope.since(start)

    def test_accepts_a_start_in_the_far_future_because_it_cannot_know_the_clock(
        self,
    ) -> None:
        scope = ReconcileScope.since(moment(2099, 1, 1))

        assert start_of(scope) == moment(2099, 1, 1)

    def test_recent_and_all_scopes_have_no_start(self) -> None:
        assert ReconcileScope.recent(THREE_HOURS).start is None
        assert ReconcileScope.all().start is None

    def test_rejects_a_scope_built_with_both_a_lookback_and_a_start(self) -> None:
        with pytest.raises(ReconcileError):
            ReconcileScope(lookback=THREE_HOURS, start=NOON)


class TestReconcileScopeIdentity:
    @pytest.mark.parametrize(
        ("first", "second"),
        [
            (ReconcileScope.recent(THREE_HOURS), ReconcileScope.recent(THREE_HOURS)),
            (ReconcileScope.all(), ReconcileScope.all()),
            (
                ReconcileScope.since(NOON),
                ReconcileScope.since(datetime(2026, 10, 28, 8, tzinfo=NEW_YORK_ZONE)),
            ),
        ],
        ids=["recent", "all", "since-in-another-timezone"],
    )
    def test_scopes_over_the_same_window_are_equal_and_hash_alike(
        self, first: ReconcileScope, second: ReconcileScope
    ) -> None:
        assert first == second
        assert hash(first) == hash(second)

    def test_scopes_of_different_kinds_or_windows_stay_distinct(self) -> None:
        scopes = {
            ReconcileScope.recent(THREE_HOURS),
            ReconcileScope.recent(timedelta(hours=4)),
            ReconcileScope.all(),
            ReconcileScope.since(NOON),
            ReconcileScope.since(NOON + ONE_SECOND),
        }

        assert len(scopes) == 5


class TestReconcileScopeWindowStart:
    def test_a_recent_scope_starts_its_lookback_before_the_moment_it_is_given(
        self,
    ) -> None:
        scope = ReconcileScope.recent(THREE_HOURS)

        assert scope.window_start(moment(2026, 11, 2)) == moment(2026, 11, 1, 21)

    @pytest.mark.parametrize(
        "now",
        [NOW, moment(2026, 11, 4), moment(2026, 10, 1), NOW.astimezone(KOLKATA_ZONE)],
        ids=["today", "a-week-later", "before-the-start", "read-in-another-timezone"],
    )
    def test_a_since_scope_starts_at_its_start_whatever_now_is(
        self, now: datetime
    ) -> None:
        scope = ReconcileScope.since(NOON)

        assert scope.window_start(now) == NOON

    def test_a_since_scope_built_from_an_offset_start_starts_at_the_same_instant(
        self,
    ) -> None:
        scope = ReconcileScope.since(datetime(2026, 10, 28, 8, tzinfo=NEW_YORK_ZONE))

        assert scope.window_start(NOW) == NOON

    def test_an_all_scope_has_no_window(self) -> None:
        assert ReconcileScope.all().window_start(NOW) is None


class TestReconcileSinceMatchesRecent:
    def test_plans_the_same_items_in_the_same_order_as_recent(self, lake: Lake) -> None:
        seed_mixed_table(lake)

        items = plan(lake, HOURLY, SINCE_THREE_HOURS_AGO)

        assert items == [
            register(HOUR_14),
            remove(HOUR_13),
            violation(table_directory(f"{DAY_PREFIX}tmp/")),
        ]

    @pytest.mark.parametrize("lookback", EQUIVALENT_LOOKBACKS)
    def test_plans_exactly_what_recent_plans_for_the_equivalent_lookback(
        self, lake: Lake, lookback: timedelta
    ) -> None:
        seed_mixed_table(lake)

        items = plan(lake, HOURLY, ReconcileScope.since(NOW - lookback))

        assert items
        assert items == plan(lake, HOURLY, ReconcileScope.recent(lookback))

    def test_plans_what_recent_plans_for_a_start_given_in_another_timezone(
        self, lake: Lake
    ) -> None:
        seed_mixed_table(lake)
        start = datetime(2026, 10, 28, 8, 30, tzinfo=NEW_YORK_ZONE)

        items = plan(lake, HOURLY, ReconcileScope.since(start))

        assert items == plan(lake, HOURLY, ReconcileScope.recent(THREE_HOURS))

    def test_lists_only_the_directories_recent_lists(self, lake: Lake) -> None:
        seed_mixed_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, SINCE_THREE_HOURS_AGO, objects=objects)

        assert objects.prefix_listings == [table_directory(DAY_PREFIX)]
        assert objects.object_listings == [hour_directory(HOUR_14)]

    def test_plans_what_recent_plans_in_a_non_utc_contract_timezone(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 2, 30))
        lake.create_table(NEW_YORK)
        put_all(lake, hours_from(moment(2026, 10, 28, 18), 6), NEW_YORK)

        items = plan(lake, NEW_YORK, ReconcileScope.since(moment(2026, 10, 28, 23, 30)))

        assert items == registrations(hours_from(moment(2026, 10, 28, 19), 4))
        assert items == plan(lake, NEW_YORK, RECENT)


class TestReconcileSinceWidening:
    def test_registers_a_directory_older_than_the_table_lookback_that_recent_skips(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, october("20", "09"))

        within_lookback = plan(
            lake, HOURLY, ReconcileScope.recent(HOURLY.reconcile_lookback)
        )
        widened = plan(lake, HOURLY, ReconcileScope.since(NOW - timedelta(days=10)))

        assert within_lookback == []
        assert widened == [register(october("20", "09"))]

    def test_registers_every_data_directory_from_the_start_and_none_before_it(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)

        items = plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)))

        assert items == registrations(
            [
                october("10", "16"),
                october("24", "16"),
                october("25", "16"),
                october("26", "16"),
                october("27", "16"),
                HOUR_14,
            ]
        )

    def test_lists_one_parent_per_day_and_only_the_directories_that_exist(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)), objects=objects)

        assert by_uri(objects.prefix_listings) == [
            day_directory(f"{day:02d}") for day in range(9, 29)
        ]
        assert by_uri(objects.object_listings) == [
            hour_directory(values)
            for values in (
                october("10", "16"),
                october("24", "16"),
                october("25", "16"),
                october("26", "16"),
                october("27", "16"),
                HOUR_14,
            )
        ]

    def test_plans_what_a_full_walk_plans_when_the_start_precedes_every_directory(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)

        everything = plan(lake, HOURLY, EVERYTHING)
        items = plan(lake, HOURLY, ReconcileScope.since(moment(2025, 10, 28, 16)))

        assert len(everything) == 9
        assert items == everything

    def test_plans_nothing_for_widened_partitions_the_catalog_already_has(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, october("10", "16"))
        lake.add_catalog_partition(HOURLY, october("10", "16"))

        items = plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)))

        assert items == []

    def test_marks_empty_the_catalog_partitions_inside_the_window_and_skips_earlier_ones(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, october("10", "16"))
        lake.add_catalog_partition(HOURLY, october("08", "16"))

        items = plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)))

        assert items == [mark_empty(october("10", "16"))]

    def test_removes_a_widened_partition_that_stayed_empty_beyond_the_grace(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        for values in (october("10", "16"), october("08", "16")):
            lake.add_catalog_partition(HOURLY, values)
            save_empty_candidate(lake, values, NOW - 2 * HOURLY.removal_grace)

        items = plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)))

        assert items == [remove(october("10", "16"))]

    def test_reports_violations_only_in_the_days_the_window_covers(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_stray(lake, "arrivalYear=2026/arrivalMonth=10/arrivalDay=24/tmp/a")
        put_stray(lake, "arrivalYear=2026/arrivalMonth=10/arrivalDay=20/tmp/a")

        items = plan(lake, HOURLY, ReconcileScope.since(NOW - timedelta(days=5)))

        assert items == [
            violation(
                table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=24/tmp/")
            )
        ]

    def test_registers_the_directories_of_a_daily_layout_from_the_start(
        self, lake: Lake
    ) -> None:
        lake.create_table(DAILY)
        daily = [("2026", "10", day) for day in ("15", "20", "28")]
        put_all(lake, daily, DAILY)

        items = plan(lake, DAILY, ReconcileScope.since(moment(2026, 10, 19, 12)))

        assert items == [
            reconcile_item(ReconcileAction.REGISTER, values, day_directory(values[2]))
            for values in daily[1:]
        ]

    def test_registers_the_years_a_year_only_window_touches(self, lake: Lake) -> None:
        lake.create_table(YEARLY)
        put_all(lake, [("2024",), ("2025",), ("2026",)], YEARLY)
        objects = CountingObjectStore(lake.objects)

        items = plan(
            lake, YEARLY, ReconcileScope.since(moment(2025, 6, 1)), objects=objects
        )

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER, (year,), table_directory(f"year={year}/")
            )
            for year in ("2025", "2026")
        ]
        assert objects.prefix_listings == [YEARLY.location]

    def test_registers_a_directory_when_the_table_does_not_exist_and_creates_nothing(
        self, lake: Lake
    ) -> None:
        put_all(lake, [october("10", "16"), october("08", "16")])

        items = plan(lake, HOURLY, ReconcileScope.since(moment(2026, 10, 9)))

        assert items == [register(october("10", "16"))]
        assert lake.table(HOURLY) is None


class TestReconcileSinceWindowEdges:
    @pytest.mark.parametrize(("start", "first_hour"), FIRST_HOUR_BY_START)
    def test_includes_the_hour_holding_the_start_and_nothing_earlier(
        self, lake: Lake, start: datetime, first_hour: int
    ) -> None:
        lake.create_table(HOURLY)
        put_all(lake, hours_from(moment(2026, 10, 28, 9), 8))

        items = plan(lake, HOURLY, ReconcileScope.since(start))

        expected = hours_from(moment(2026, 10, 28, first_hour), 16 - first_hour)
        assert items == registrations(expected)

    @pytest.mark.parametrize(
        ("now", "start", "present", "expected"), CALENDAR_CROSSINGS
    )
    def test_follows_the_window_across_a_calendar_boundary(
        self,
        now: datetime,
        start: datetime,
        present: list[PartitionValues],
        expected: list[PartitionValues],
    ) -> None:
        lake = Lake.create(start=now)
        lake.create_table(HOURLY)
        put_all(lake, present)

        items = plan(lake, HOURLY, ReconcileScope.since(start))

        assert items == registrations(expected)

    def test_lists_both_days_of_a_window_crossing_midnight(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 0, 10))
        lake.create_table(HOURLY)
        objects = CountingObjectStore(lake.objects)

        plan(
            lake,
            HOURLY,
            ReconcileScope.since(moment(2026, 10, 28, 23, 50)),
            objects=objects,
        )

        assert by_uri(objects.prefix_listings) == [
            day_directory("28"),
            day_directory("29"),
        ]

    def test_widens_with_each_plan_as_the_clock_moves_on_from_the_same_start(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_all(lake, hours_from(NOON, 6))
        planner = planner_for(lake, HOURLY)
        scope = ReconcileScope.since(NOON)

        before = list(planner.plan(HOURLY, scope, False))
        lake.clock.advance(timedelta(hours=2))
        after = list(planner.plan(HOURLY, scope, False))

        assert before == registrations(hours_from(NOON, 4))
        assert after == registrations(hours_from(NOON, 6))


class TestReconcileSinceMisfitCatalogPartitions:
    def test_reports_a_misfit_partition_of_a_non_time_layout(self, lake: Lake) -> None:
        location = table_directory("region=eu/west/")
        lake.create_table(REGIONAL)
        add_misfit_partition(lake, REGIONAL, ("eu", "west"), location)

        items = plan(lake, REGIONAL, ReconcileScope.since(NOON))

        assert items == [violation(location)]

    def test_leaves_a_misfit_partition_of_a_time_layout_alone_as_recent_does(
        self, lake: Lake
    ) -> None:
        values = ("2026", "10", "28", "5")
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, values, hour_directory(values))

        items = plan(lake, HOURLY, ReconcileScope.since(NOON - timedelta(days=2)))

        assert items == []


class TestReconcileSinceInTheFuture:
    @pytest.mark.parametrize("fragment", ["2026-10-29", "09:45", "2026-10-28", "15:30"])
    def test_names_the_start_and_now_in_the_error(
        self, lake: Lake, fragment: str
    ) -> None:
        lake.create_table(HOURLY)

        message = rejection_message(
            lake, HOURLY, ReconcileScope.since(moment(2026, 10, 29, 9, 45))
        )

        assert fragment in message

    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_rejects_a_start_one_second_after_now_whether_or_not_it_would_apply(
        self, lake: Lake, apply: bool
    ) -> None:
        lake.create_table(HOURLY)

        with pytest.raises(ReconcileError):
            plan(lake, HOURLY, FUTURE_SCOPE, apply)

    @pytest.mark.parametrize("contract", EVERY_KIND_OF_LAYOUT)
    def test_rejects_a_future_start_whatever_the_layout(
        self, lake: Lake, contract: TableContract
    ) -> None:
        lake.create_table(contract)

        with pytest.raises(ReconcileError):
            plan(lake, contract, FUTURE_SCOPE)

    def test_rejects_a_future_start_when_the_table_does_not_exist(
        self, lake: Lake
    ) -> None:
        put_data(lake, HOUR_15)

        with pytest.raises(ReconcileError):
            plan(lake, HOURLY, FUTURE_SCOPE)

    def test_raises_only_once_the_plan_is_iterated(self, lake: Lake) -> None:
        lake.create_table(HOURLY)

        planned = planner_for(lake, HOURLY).plan(HOURLY, FUTURE_SCOPE, False)

        with pytest.raises(ReconcileError):
            next(planned)

    @pytest.mark.parametrize(
        "contract", [HOURLY, UNPARTITIONED], ids=["hourly", "flat"]
    )
    def test_touches_neither_the_object_store_nor_the_catalog(
        self, contract: TableContract
    ) -> None:
        lake, catalog = lake_with_recording_catalog()
        lake.create_table(contract)
        objects = CountingObjectStore(lake.objects)
        catalog.reads.clear()

        with pytest.raises(ReconcileError):
            plan(lake, contract, FUTURE_SCOPE, objects=objects)

        assert objects.prefix_listings == []
        assert objects.object_listings == []
        assert catalog.reads == []

    def test_plans_a_start_equal_to_now(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        put_all(lake, [HOUR_14, HOUR_15])

        items = plan(lake, HOURLY, ReconcileScope.since(NOW))

        assert items == [register(HOUR_15)]

    def test_rejects_a_later_instant_than_a_clock_reading_a_later_hour(self) -> None:
        lake = Lake.create(start=NOW.astimezone(KOLKATA_ZONE))
        lake.create_table(HOURLY)
        noon_in_new_york = datetime(2026, 10, 28, 12, tzinfo=NEW_YORK_ZONE)

        with pytest.raises(ReconcileError):
            plan(lake, HOURLY, ReconcileScope.since(noon_in_new_york))

    def test_plans_an_earlier_instant_than_a_clock_reading_an_earlier_hour(
        self,
    ) -> None:
        lake = Lake.create(start=NOW.astimezone(NEW_YORK_ZONE))
        lake.create_table(HOURLY)
        put_all(lake, hours_from(NOON, 4))
        evening_in_kolkata = datetime(2026, 10, 28, 17, 30, tzinfo=KOLKATA_ZONE)

        items = plan(lake, HOURLY, ReconcileScope.since(evening_in_kolkata))

        assert items == registrations(hours_from(NOON, 4))
        assert items == plan(lake, HOURLY, ReconcileScope.recent(THREE_HOURS))


class TestReconcileSinceWithoutATimeWindow:
    @pytest.mark.parametrize(
        "start",
        [NOW - ONE_SECOND, moment(2000, 1, 1)],
        ids=["a-second-ago", "decades-ago"],
    )
    def test_walks_the_whole_table_for_a_non_time_layout(
        self, lake: Lake, start: datetime
    ) -> None:
        lake.create_table(REGIONAL)
        put_data(lake, ("eu",), REGIONAL)
        put_data(lake, ("us",), REGIONAL)
        lake.add_catalog_partition(REGIONAL, ("ap",))
        put_stray(lake, "unknown/part-0.parquet")
        objects = CountingObjectStore(lake.objects)

        items = plan(lake, REGIONAL, ReconcileScope.since(start), objects=objects)

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER, ("eu",), table_directory("region=eu/")
            ),
            reconcile_item(
                ReconcileAction.REGISTER, ("us",), table_directory("region=us/")
            ),
            reconcile_item(
                ReconcileAction.MARK_EMPTY, ("ap",), table_directory("region=ap/")
            ),
            violation(table_directory("unknown/")),
        ]
        assert objects.prefix_listings == [REGIONAL.location]

    def test_walks_the_whole_table_when_a_time_key_pattern_rejects_zero_padding(
        self, lake: Lake
    ) -> None:
        contract = table_contract(layout=UNPADDED_MONTH_LAYOUT)
        lake.create_table(contract)
        put_data(lake, ("2024", "1"), contract)

        items = plan(lake, contract, ReconcileScope.since(NOW - ONE_SECOND))

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2024", "1"),
                table_directory("year=2024/month=1/"),
            )
        ]

    def test_plans_nothing_for_an_unpartitioned_table_whatever_it_holds(
        self, lake: Lake
    ) -> None:
        lake.create_table(UNPARTITIONED)
        lake.put_in_partition(UNPARTITIONED, (), "part-0.parquet", b"data")
        put_stray(lake, "tmp/part-0.parquet")

        items = plan(lake, UNPARTITIONED, ReconcileScope.since(NOON))

        assert items == []


class TestReconcileSinceTimezones:
    def test_registers_the_repeated_local_hour_of_a_clock_change_once(self) -> None:
        lake = Lake.create(start=moment(2026, 11, 1, 8))
        lake.create_table(NEW_YORK)
        put_all(lake, hours_from(moment(2026, 10, 31, 22), 7), NEW_YORK)
        objects = CountingObjectStore(lake.objects)
        start = datetime(2026, 10, 31, 23, 30, tzinfo=NEW_YORK_ZONE)

        items = plan(lake, NEW_YORK, ReconcileScope.since(start), objects=objects)

        assert items == registrations(hours_from(moment(2026, 10, 31, 23), 5))
        assert by_uri(objects.prefix_listings) == [
            day_directory("31"),
            day_directory("01", "11"),
        ]

    def test_skips_the_local_hour_that_never_happens_when_clocks_spring_forward(
        self,
    ) -> None:
        lake = Lake.create(start=moment(2026, 3, 8, 9))
        lake.create_table(NEW_YORK)
        present = [
            *hours_from(moment(2026, 3, 7, 23), 3),
            *hours_from(moment(2026, 3, 8, 3), 4),
        ]
        put_all(lake, present, NEW_YORK)
        start = datetime(2026, 3, 8, 0, 30, tzinfo=NEW_YORK_ZONE)

        items = plan(lake, NEW_YORK, ReconcileScope.since(start))

        assert items == registrations(
            [
                *hours_from(moment(2026, 3, 8, 0), 2),
                *hours_from(moment(2026, 3, 8, 3), 3),
            ]
        )

    def test_marks_empty_a_catalog_partition_labelled_with_a_local_hour(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 2, 30))
        lake.create_table(NEW_YORK)
        lake.add_catalog_partition(NEW_YORK, hour_values("21"))

        items = plan(lake, NEW_YORK, ReconcileScope.since(moment(2026, 10, 29, 0, 30)))

        assert items == [mark_empty(hour_values("21"))]

    def test_windows_a_half_hour_offset_zone_from_a_start_given_in_that_zone(
        self,
    ) -> None:
        lake = Lake.create(start=moment(2026, 10, 28, 18, 50))
        lake.create_table(KOLKATA)
        put_all(lake, hours_from(moment(2026, 10, 28, 20), 6), KOLKATA)
        objects = CountingObjectStore(lake.objects)
        start = datetime(2026, 10, 28, 21, 20, tzinfo=KOLKATA_ZONE)

        items = plan(lake, KOLKATA, ReconcileScope.since(start), objects=objects)

        assert items == registrations(hours_from(moment(2026, 10, 28, 21), 4))
        assert by_uri(objects.prefix_listings) == [
            day_directory("28"),
            day_directory("29"),
        ]


class TestReconcileSinceApplyFlag:
    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_carries_the_apply_flag_on_every_item(
        self, lake: Lake, apply: bool
    ) -> None:
        seed_every_action(lake)

        items = plan(lake, HOURLY, SINCE_THREE_HOURS_AGO, apply)

        assert items == [
            register(HOUR_15, apply),
            remove(HOUR_13, apply),
            mark_empty(HOUR_14, apply),
            violation(table_directory(f"{DAY_PREFIX}tmp/"), apply),
        ]

    def test_writes_nothing_to_the_catalog_or_the_state_store(self, lake: Lake) -> None:
        seed_every_action(lake)
        table_before = lake.table(HOURLY)
        partitions_before = lake.catalog_partition_values(HOURLY)
        empty_candidate = lake.state.find_partition(INVENTORY_REF, HOUR_13)

        plan(lake, HOURLY, SINCE_THREE_HOURS_AGO, apply=True)

        assert lake.table(HOURLY) == table_before
        assert lake.catalog_partition_values(HOURLY) == partitions_before
        assert lake.state.find_partition(INVENTORY_REF, HOUR_13) == empty_candidate
        assert lake.state.find_partition(INVENTORY_REF, HOUR_14) is None
        assert lake.state.find_partition(INVENTORY_REF, HOUR_15) is None

    def test_does_not_create_a_missing_table(self, lake: Lake) -> None:
        put_data(lake, HOUR_14)

        plan(lake, HOURLY, SINCE_THREE_HOURS_AGO, apply=True)

        assert lake.table(HOURLY) is None
