from datetime import timedelta

import pytest
from crawlio.application.reconcile import ReconcileScope
from crawlio.domain.layout import PartitionKey, PartitionLayout
from crawlio.domain.reconcile_plan import ReconcileAction

from .application_fixtures import Lake, table_contract
from .reconcile_fixtures import (
    DAILY,
    DAY_PREFIX,
    EVERYTHING,
    HOUR_14,
    HOURLY,
    KOLKATA,
    NEW_YORK,
    NEXT_DAY_PREFIX,
    RECENT,
    REGIONAL,
    YEARLY,
    CountingObjectStore,
    by_uri,
    hour_directory,
    hour_values,
    mark_empty,
    moment,
    plan,
    put_data,
    put_stray,
    reconcile_item,
    register,
    seed_a_busy_table,
    table_directory,
    violation,
)


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


class TestReconcilePlannerListingBounds:
    def test_lists_one_parent_per_day_of_a_seventy_two_hour_window(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, ReconcileScope.recent(timedelta(hours=72)), objects=objects)

        assert by_uri(objects.prefix_listings) == [
            table_directory(f"arrivalYear=2026/arrivalMonth=10/arrivalDay={day}/")
            for day in ("25", "26", "27", "28")
        ]

    def test_lists_objects_only_in_the_window_directories_that_exist(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, ReconcileScope.recent(timedelta(hours=72)), objects=objects)

        assert by_uri(objects.object_listings) == [
            hour_directory(("2026", "10", "25", "16")),
            hour_directory(("2026", "10", "26", "16")),
            hour_directory(("2026", "10", "27", "16")),
            hour_directory(HOUR_14),
        ]

    def test_registers_only_the_window_directories_of_a_busy_table(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)

        items = plan(lake, HOURLY, ReconcileScope.recent(timedelta(hours=72)))

        assert items == [
            register(("2026", "10", "25", "16")),
            register(("2026", "10", "26", "16")),
            register(("2026", "10", "27", "16")),
            register(HOUR_14),
        ]

    def test_lists_a_single_parent_for_a_window_inside_one_day(
        self, lake: Lake
    ) -> None:
        seed_a_busy_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, RECENT, objects=objects)

        assert objects.prefix_listings == [table_directory(DAY_PREFIX)]

    def test_lists_two_parents_for_a_window_crossing_midnight(self, lake: Lake) -> None:
        seed_a_busy_table(lake)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, ReconcileScope.recent(timedelta(hours=18)), objects=objects)

        assert by_uri(objects.prefix_listings) == [
            table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=27/"),
            table_directory(DAY_PREFIX),
        ]

    def test_lists_each_parent_once_even_when_it_holds_no_directories(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, RECENT, objects=objects)

        assert objects.prefix_listings == [table_directory(DAY_PREFIX)]
        assert objects.object_listings == []

    def test_lists_one_month_directory_for_a_daily_window_inside_one_month(
        self, lake: Lake
    ) -> None:
        lake.create_table(DAILY)
        objects = CountingObjectStore(lake.objects)

        plan(lake, DAILY, ReconcileScope.recent(timedelta(hours=72)), objects=objects)

        assert objects.prefix_listings == [
            table_directory("arrivalYear=2026/arrivalMonth=10/")
        ]

    def test_lists_one_month_directory_per_month_a_daily_window_touches(self) -> None:
        lake = Lake.create(start=moment(2026, 11, 1, 10))
        lake.create_table(DAILY)
        for values in (
            ("2026", "10", "20"),
            ("2026", "10", "30"),
            ("2026", "11", "01"),
        ):
            put_data(lake, values, DAILY)
        objects = CountingObjectStore(lake.objects)

        items = plan(
            lake, DAILY, ReconcileScope.recent(timedelta(hours=72)), objects=objects
        )

        assert by_uri(objects.prefix_listings) == [
            table_directory("arrivalYear=2026/arrivalMonth=10/"),
            table_directory("arrivalYear=2026/arrivalMonth=11/"),
        ]
        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2026", "10", "30"),
                table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=30/"),
            ),
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2026", "11", "01"),
                table_directory("arrivalYear=2026/arrivalMonth=11/arrivalDay=01/"),
            ),
        ]

    def test_lists_the_table_location_once_for_a_year_only_window(
        self, lake: Lake
    ) -> None:
        lake.create_table(YEARLY)
        put_data(lake, ("2026",), YEARLY)
        objects = CountingObjectStore(lake.objects)

        plan(lake, YEARLY, RECENT, objects=objects)

        assert objects.prefix_listings == [YEARLY.location]
        assert objects.object_listings == [table_directory("year=2026/")]

    def test_walks_each_directory_once_and_never_lists_the_leaf_level_for_prefixes(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, ("2025", "12", "31", "23"))
        put_data(lake, ("2026", "10", "27", "14"))
        put_data(lake, HOUR_14)
        objects = CountingObjectStore(lake.objects)

        plan(lake, HOURLY, EVERYTHING, objects=objects)

        assert by_uri(objects.prefix_listings) == [
            HOURLY.location,
            table_directory("arrivalYear=2025/"),
            table_directory("arrivalYear=2025/arrivalMonth=12/"),
            table_directory("arrivalYear=2025/arrivalMonth=12/arrivalDay=31/"),
            table_directory("arrivalYear=2026/"),
            table_directory("arrivalYear=2026/arrivalMonth=10/"),
            table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=27/"),
            table_directory(DAY_PREFIX),
        ]
        assert by_uri(objects.object_listings) == [
            hour_directory(("2025", "12", "31", "23")),
            hour_directory(("2026", "10", "27", "14")),
            hour_directory(HOUR_14),
        ]

    def test_walks_a_non_time_layout_with_one_listing_of_the_location(
        self, lake: Lake
    ) -> None:
        lake.create_table(REGIONAL)
        put_data(lake, ("eu",), REGIONAL)
        put_data(lake, ("us",), REGIONAL)
        objects = CountingObjectStore(lake.objects)

        plan(lake, REGIONAL, RECENT, objects=objects)

        assert objects.prefix_listings == [REGIONAL.location]
        assert by_uri(objects.object_listings) == [
            table_directory("region=eu/"),
            table_directory("region=us/"),
        ]


class TestReconcilePlannerRecentScopeWithoutTimeKeys:
    def test_falls_back_to_walking_the_whole_table_for_a_non_time_layout(
        self, lake: Lake
    ) -> None:
        lake.create_table(REGIONAL)
        put_data(lake, ("eu",), REGIONAL)
        put_data(lake, ("us",), REGIONAL)
        lake.add_catalog_partition(REGIONAL, ("ap",))
        put_stray(lake, "unknown/part-0.parquet")

        items = plan(lake, REGIONAL, ReconcileScope.recent(timedelta(seconds=1)))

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

    def test_falls_back_to_walking_when_a_time_key_pattern_rejects_zero_padding(
        self, lake: Lake
    ) -> None:
        unpadded = PartitionLayout(
            (
                PartitionKey.hive("year", pattern=r"\d{4}"),
                PartitionKey.hive("month", pattern=r"\d{1}"),
            )
        )
        contract = table_contract(layout=unpadded)
        lake.create_table(contract)
        put_data(lake, ("2024", "1"), contract)

        items = plan(lake, contract, RECENT)

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2024", "1"),
                table_directory("year=2024/month=1/"),
            )
        ]


class TestReconcilePlannerTimezones:
    def test_windows_by_the_local_hours_of_the_contract_timezone(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 2, 30))
        lake.create_table(NEW_YORK)
        for hour in ("18", "19", "22", "23"):
            put_data(lake, hour_values(hour), NEW_YORK)
        put_data(lake, ("2026", "10", "29", "02"), NEW_YORK)

        items = plan(lake, NEW_YORK, RECENT)

        assert items == [register(hour_values("19")), register(hour_values("22"))]

    def test_lists_the_local_day_parent_when_utc_is_already_on_the_next_day(
        self,
    ) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 2, 30))
        lake.create_table(NEW_YORK)
        objects = CountingObjectStore(lake.objects)

        plan(lake, NEW_YORK, RECENT, objects=objects)

        assert objects.prefix_listings == [table_directory(DAY_PREFIX)]

    def test_marks_empty_a_catalog_partition_labelled_with_a_local_hour(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 29, 2, 30))
        lake.create_table(NEW_YORK)
        lake.add_catalog_partition(NEW_YORK, hour_values("21"))

        items = plan(lake, NEW_YORK, RECENT)

        assert items == [mark_empty(hour_values("21"))]


class TestReconcilePlannerHalfHourOffsetTimezone:
    def test_registers_the_directory_holding_the_window_end_and_ignores_the_hour_before_the_window_start(
        self,
    ) -> None:
        lake = Lake.create(start=moment(2026, 10, 28, 18, 50))
        lake.create_table(KOLKATA)
        for values in (
            ("2026", "10", "28", "20"),
            ("2026", "10", "28", "21"),
            ("2026", "10", "28", "23"),
            ("2026", "10", "29", "00"),
            ("2026", "10", "29", "01"),
        ):
            put_data(lake, values, KOLKATA)

        items = plan(lake, KOLKATA, RECENT)

        assert items == [
            register(("2026", "10", "28", "21")),
            register(("2026", "10", "28", "23")),
            register(("2026", "10", "29", "00")),
        ]

    def test_marks_empty_a_catalog_partition_holding_the_window_end(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 28, 18, 50))
        lake.create_table(KOLKATA)
        lake.add_catalog_partition(KOLKATA, ("2026", "10", "29", "00"))

        items = plan(lake, KOLKATA, RECENT)

        assert items == [mark_empty(("2026", "10", "29", "00"))]

    def test_lists_the_parent_of_the_local_day_holding_the_window_end(self) -> None:
        lake = Lake.create(start=moment(2026, 10, 28, 18, 50))
        lake.create_table(KOLKATA)
        objects = CountingObjectStore(lake.objects)

        plan(lake, KOLKATA, RECENT, objects=objects)

        assert by_uri(objects.prefix_listings) == [
            table_directory(DAY_PREFIX),
            table_directory(NEXT_DAY_PREFIX),
        ]
