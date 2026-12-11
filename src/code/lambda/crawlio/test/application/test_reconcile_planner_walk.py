import pytest
from crawlio.domain.reconcile_plan import ReconcileAction

from .application_fixtures import NOW, Lake
from .reconcile_fixtures import (
    DAILY,
    DAY_PREFIX,
    EVERYTHING,
    EXCLUDING,
    HOUR_13,
    HOUR_14,
    HOUR_15,
    HOURLY,
    REGIONAL,
    mark_empty,
    plan,
    put_data,
    put_stray,
    reconcile_item,
    register,
    remove,
    save_empty_candidate,
    table_directory,
    violation,
)


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


class TestReconcilePlannerFullWalk:
    def test_registers_directories_of_every_age_in_value_order(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        put_data(lake, ("2024", "01", "05", "03"))

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [register(("2024", "01", "05", "03")), register(HOUR_14)]

    def test_plans_nothing_when_every_directory_is_registered(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        for values in (HOUR_14, ("2024", "01", "05", "03")):
            put_data(lake, values)
            lake.add_catalog_partition(HOURLY, values)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == []

    def test_marks_empty_a_catalog_partition_far_outside_the_lookback(
        self, lake: Lake
    ) -> None:
        old = ("2024", "01", "05", "03")
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, old)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [mark_empty(old)]

    def test_removes_an_old_catalog_partition_that_stayed_empty_beyond_the_grace(
        self, lake: Lake
    ) -> None:
        old = ("2024", "01", "05", "03")
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, old)
        save_empty_candidate(lake, old, NOW - HOURLY.removal_grace)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [remove(old)]

    def test_treats_a_directory_holding_only_a_success_marker_as_absent(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        lake.put_in_partition(HOURLY, HOUR_14, "_SUCCESS", b"")
        lake.put_in_partition(HOURLY, HOUR_15, "_SUCCESS", b"")

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [mark_empty(HOUR_14)]

    def test_reports_a_violation_at_every_level_without_descending_into_it(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        put_stray(lake, "tmp/arrivalMonth=10/arrivalDay=28/arrivalHour=14/a.parquet")
        put_stray(lake, "arrivalYear=2026/arrivalMonth=oct/part-0.parquet")
        put_stray(lake, "arrivalYear=2026/arrivalMonth=10/backup/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}arrivalHour=xx/part-0.parquet")

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [
            register(HOUR_14),
            violation(table_directory(f"{DAY_PREFIX}arrivalHour=xx/")),
            violation(table_directory("arrivalYear=2026/arrivalMonth=10/backup/")),
            violation(table_directory("arrivalYear=2026/arrivalMonth=oct/")),
            violation(table_directory("tmp/")),
        ]

    def test_skips_hidden_directories_at_every_level(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        put_stray(lake, "_temporary/part-0.parquet")
        put_stray(lake, "arrivalYear=2026/.staging/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}_temporary/part-0.parquet")

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == []

    def test_skips_excluded_directories_at_every_level(self, lake: Lake) -> None:
        lake.create_table(EXCLUDING)
        put_data(lake, HOUR_14, EXCLUDING)
        lake.add_catalog_partition(EXCLUDING, HOUR_14)
        put_stray(lake, "archive/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}archive/part-0.parquet")

        items = plan(lake, EXCLUDING, EVERYTHING)

        assert items == []

    def test_skips_an_excluded_directory_that_matches_the_layout(
        self, lake: Lake
    ) -> None:
        lake.create_table(EXCLUDING)
        put_data(lake, HOUR_13, EXCLUDING)

        items = plan(lake, EXCLUDING, EVERYTHING)

        assert items == []

    def test_walks_a_daily_layout_and_reports_a_stray_day(self, lake: Lake) -> None:
        lake.create_table(DAILY)
        put_data(lake, ("2026", "10", "27"), DAILY)
        put_data(lake, ("2026", "10", "28"), DAILY)
        lake.add_catalog_partition(DAILY, ("2026", "10", "28"))
        put_stray(lake, "arrivalYear=2026/arrivalMonth=10/arrivalDay=xx/a.parquet")

        items = plan(lake, DAILY, EVERYTHING)

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2026", "10", "27"),
                table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=27/"),
            ),
            violation(
                table_directory("arrivalYear=2026/arrivalMonth=10/arrivalDay=xx/")
            ),
        ]

    def test_walks_a_non_time_layout_and_plans_every_action(self, lake: Lake) -> None:
        lake.create_table(REGIONAL)
        put_data(lake, ("eu",), REGIONAL)
        put_data(lake, ("us",), REGIONAL)
        lake.add_catalog_partition(REGIONAL, ("us",))
        lake.add_catalog_partition(REGIONAL, ("ap",))
        put_stray(lake, "_temporary/part-0.parquet")
        put_stray(lake, "unknown/part-0.parquet")

        items = plan(lake, REGIONAL, EVERYTHING)

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER, ("eu",), table_directory("region=eu/")
            ),
            reconcile_item(
                ReconcileAction.MARK_EMPTY, ("ap",), table_directory("region=ap/")
            ),
            violation(table_directory("unknown/")),
        ]
