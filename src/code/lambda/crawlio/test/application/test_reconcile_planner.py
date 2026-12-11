from collections.abc import Iterator
from datetime import timedelta

import pytest
from crawlio.application.reconcile import (
    ReconcileError,
    ReconcileScope,
)
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.state import PartitionStatus

from .application_fixtures import NOW, Lake, table_contract
from .reconcile_fixtures import (
    DAILY,
    DAY_PREFIX,
    EVERYTHING,
    HOUR_12,
    HOUR_13,
    HOUR_14,
    HOUR_15,
    HOURLY,
    INVENTORY_REF,
    LONG_GRACE,
    LONG_GRACE_CONTRACT,
    ONE_SECOND,
    RECENT,
    UNPARTITIONED,
    YEARLY,
    hour_directory,
    hour_values,
    mark_empty,
    plan,
    planner_for,
    put_data,
    put_stray,
    reconcile_item,
    register,
    remove,
    save_empty_candidate,
    save_status,
    seed_every_action,
    table_directory,
    violation,
)

LOOKBACK_WINDOWS = [
    pytest.param(timedelta(hours=3), ("12", "13", "14", "15"), id="starting-mid-hour"),
    pytest.param(
        timedelta(hours=3, minutes=30),
        ("12", "13", "14", "15"),
        id="starting-exactly-on-the-hour",
    ),
    pytest.param(
        timedelta(hours=3, minutes=31),
        ("11", "12", "13", "14", "15"),
        id="starting-in-the-previous-hour",
    ),
    pytest.param(
        timedelta(minutes=30), ("15",), id="reaching-back-to-the-top-of-the-hour"
    ),
    pytest.param(
        timedelta(minutes=31), ("14", "15"), id="reaching-back-before-the-current-hour"
    ),
    pytest.param(timedelta(minutes=5), ("15",), id="inside-the-current-hour"),
]
OUTSIDE_THE_WINDOW = [
    pytest.param(("2026", "10", "28", "09"), id="earlier-today"),
    pytest.param(("2026", "10", "27", "14"), id="yesterday"),
    pytest.param(("2026", "09", "28", "14"), id="last-month"),
    pytest.param(("2025", "10", "28", "14"), id="last-year"),
    pytest.param(("2026", "10", "28", "16"), id="after-now"),
]
EMPTY_FOR = [
    pytest.param(
        LONG_GRACE_CONTRACT,
        LONG_GRACE,
        ReconcileAction.REMOVE,
        id="exactly-the-grace",
    ),
    pytest.param(
        LONG_GRACE_CONTRACT,
        LONG_GRACE + ONE_SECOND,
        ReconcileAction.REMOVE,
        id="one-second-beyond-the-grace",
    ),
    pytest.param(
        LONG_GRACE_CONTRACT,
        timedelta(hours=3),
        ReconcileAction.REMOVE,
        id="well-beyond-the-grace",
    ),
    pytest.param(
        LONG_GRACE_CONTRACT,
        LONG_GRACE - ONE_SECOND,
        ReconcileAction.MARK_EMPTY,
        id="one-second-short-of-the-grace",
    ),
    pytest.param(
        LONG_GRACE_CONTRACT,
        timedelta(hours=1),
        ReconcileAction.MARK_EMPTY,
        id="beyond-the-default-grace-but-inside-the-contract-grace",
    ),
    pytest.param(
        LONG_GRACE_CONTRACT,
        timedelta(0),
        ReconcileAction.MARK_EMPTY,
        id="empty-just-now",
    ),
    pytest.param(
        HOURLY,
        HOURLY.removal_grace,
        ReconcileAction.REMOVE,
        id="exactly-the-default-grace",
    ),
    pytest.param(
        HOURLY,
        HOURLY.removal_grace - ONE_SECOND,
        ReconcileAction.MARK_EMPTY,
        id="one-second-short-of-the-default-grace",
    ),
]
STATUSES_WITHOUT_AN_EMPTY_SPELL = [
    pytest.param(PartitionStatus.REGISTERED, id="registered"),
    pytest.param(PartitionStatus.QUARANTINED, id="quarantined"),
    pytest.param(PartitionStatus.REMOVED, id="removed"),
]
NON_DATA_FILE_NAMES = [
    pytest.param("_SUCCESS", id="success-marker"),
    pytest.param("", id="directory-marker"),
    pytest.param(".staging/part-0.parquet", id="hidden-directory"),
    pytest.param("part-0.parquet_$folder$", id="folder-marker"),
]


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


class TestReconcileScope:
    def test_a_recent_scope_keeps_its_lookback(self) -> None:
        scope = ReconcileScope.recent(timedelta(hours=72))

        assert scope.lookback == timedelta(hours=72)

    def test_an_all_scope_has_no_lookback(self) -> None:
        scope = ReconcileScope.all()

        assert scope.lookback is None

    @pytest.mark.parametrize(
        "lookback",
        [timedelta(0), timedelta(seconds=-1), timedelta(hours=-72)],
        ids=["zero", "one-second-negative", "negative-days"],
    )
    def test_rejects_a_recent_scope_whose_lookback_is_not_positive(
        self, lookback: timedelta
    ) -> None:
        with pytest.raises(ReconcileError):
            ReconcileScope.recent(lookback)


class TestReconcilePlannerWindowedRegistration:
    def test_registers_a_directory_with_data_that_the_catalog_lacks(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)

        items = plan(lake, HOURLY, RECENT)

        assert items == [register(HOUR_14)]

    def test_registers_every_missing_directory_of_the_window_in_value_order(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_15)
        put_data(lake, HOUR_12)
        put_data(lake, HOUR_14)

        items = plan(lake, HOURLY, RECENT)

        assert items == [register(HOUR_12), register(HOUR_14), register(HOUR_15)]

    def test_plans_nothing_when_the_catalog_already_has_the_partition(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        lake.add_catalog_partition(HOURLY, HOUR_14)

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    def test_plans_nothing_for_an_empty_lake_and_an_empty_catalog(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    @pytest.mark.parametrize("values", OUTSIDE_THE_WINDOW)
    def test_ignores_a_directory_outside_the_window(
        self, lake: Lake, values: PartitionValues
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, values)

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    @pytest.mark.parametrize(("lookback", "hours"), LOOKBACK_WINDOWS)
    def test_includes_the_hour_holding_the_start_of_the_lookback_and_nothing_earlier(
        self, lake: Lake, lookback: timedelta, hours: tuple[str, ...]
    ) -> None:
        lake.create_table(HOURLY)
        for hour in ("09", "10", "11", "12", "13", "14", "15", "16"):
            put_data(lake, hour_values(hour))

        items = plan(lake, HOURLY, ReconcileScope.recent(lookback))

        assert items == [register(hour_values(hour)) for hour in hours]

    def test_uses_the_scope_lookback_rather_than_the_contract_lookback(
        self, lake: Lake
    ) -> None:
        contract = table_contract(reconcile_lookback=timedelta(hours=72))
        lake.create_table(contract)
        put_data(lake, ("2026", "10", "26", "16"), contract)
        put_data(lake, HOUR_15, contract)

        items = plan(lake, contract, ReconcileScope.recent(timedelta(hours=1)))

        assert items == [register(HOUR_15)]

    @pytest.mark.parametrize("file_name", NON_DATA_FILE_NAMES)
    def test_treats_a_directory_holding_only_non_data_as_absent(
        self, lake: Lake, file_name: str
    ) -> None:
        lake.create_table(HOURLY)
        lake.put_in_partition(HOURLY, HOUR_14, file_name, b"not data")

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    def test_registers_a_directory_whose_data_sits_beside_a_success_marker(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        lake.put_in_partition(HOURLY, HOUR_14, "_SUCCESS", b"")

        items = plan(lake, HOURLY, RECENT)

        assert items == [register(HOUR_14)]

    def test_windows_a_year_only_layout_by_listing_the_table_location(
        self, lake: Lake
    ) -> None:
        lake.create_table(YEARLY)
        put_data(lake, ("2026",), YEARLY)
        put_data(lake, ("2025",), YEARLY)

        items = plan(lake, YEARLY, RECENT)

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER, ("2026",), table_directory("year=2026/")
            )
        ]

    def test_windows_a_daily_layout_to_the_days_touched_by_the_lookback(
        self, lake: Lake
    ) -> None:
        lake.create_table(DAILY)
        put_data(lake, ("2026", "10", "24"), DAILY)
        put_data(lake, ("2026", "10", "25"), DAILY)
        put_data(lake, ("2026", "10", "28"), DAILY)

        items = plan(lake, DAILY, ReconcileScope.recent(timedelta(hours=72)))

        assert items == [
            reconcile_item(
                ReconcileAction.REGISTER,
                ("2026", "10", day),
                table_directory(f"arrivalYear=2026/arrivalMonth=10/arrivalDay={day}/"),
            )
            for day in ("25", "28")
        ]


class TestReconcilePlannerWindowedEmptiness:
    def test_marks_a_catalog_partition_without_a_directory_as_empty(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_14)

        items = plan(lake, HOURLY, RECENT)

        assert items == [mark_empty(HOUR_14)]

    @pytest.mark.parametrize(("contract", "age", "action"), EMPTY_FOR)
    def test_removes_a_partition_only_once_it_stayed_empty_for_the_contract_grace(
        self,
        lake: Lake,
        contract: TableContract,
        age: timedelta,
        action: ReconcileAction,
    ) -> None:
        lake.create_table(contract)
        lake.add_catalog_partition(contract, HOUR_14)
        save_empty_candidate(lake, HOUR_14, NOW - age)

        items = plan(lake, contract, RECENT)

        assert items == [reconcile_item(action, HOUR_14, hour_directory(HOUR_14))]

    @pytest.mark.parametrize("status", STATUSES_WITHOUT_AN_EMPTY_SPELL)
    def test_marks_empty_a_partition_whose_state_is_not_an_empty_candidate(
        self, lake: Lake, status: PartitionStatus
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        save_status(lake, HOUR_14, status)

        items = plan(lake, HOURLY, RECENT)

        assert items == [mark_empty(HOUR_14)]

    def test_judges_each_empty_partition_by_its_own_state(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_13)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        save_empty_candidate(lake, HOUR_13, NOW - HOURLY.removal_grace)
        save_empty_candidate(lake, HOUR_14, NOW - ONE_SECOND)

        items = plan(lake, HOURLY, RECENT)

        assert items == [remove(HOUR_13), mark_empty(HOUR_14)]

    def test_treats_a_directory_holding_only_a_success_marker_as_empty(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        lake.put_in_partition(HOURLY, HOUR_14, "_SUCCESS", b"")

        items = plan(lake, HOURLY, RECENT)

        assert items == [mark_empty(HOUR_14)]

    def test_keeps_a_partition_whose_directory_has_data_again_despite_an_old_empty_state(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        put_data(lake, HOUR_14)
        save_empty_candidate(lake, HOUR_14, NOW - timedelta(days=1))

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    def test_ignores_a_catalog_partition_outside_the_window(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        lake.add_catalog_partition(HOURLY, hour_values("09"))

        items = plan(lake, HOURLY, RECENT)

        assert items == []


class TestReconcilePlannerMissingTable:
    @pytest.mark.parametrize("scope", [RECENT, EVERYTHING], ids=["recent", "all"])
    def test_registers_every_data_directory_and_creates_nothing(
        self, lake: Lake, scope: ReconcileScope
    ) -> None:
        put_data(lake, HOUR_14)
        put_data(lake, HOUR_15)

        items = plan(lake, HOURLY, scope)

        assert items == [register(HOUR_14), register(HOUR_15)]
        assert lake.table(HOURLY) is None

    @pytest.mark.parametrize("scope", [RECENT, EVERYTHING], ids=["recent", "all"])
    def test_plans_nothing_when_there_is_neither_a_table_nor_data(
        self, lake: Lake, scope: ReconcileScope
    ) -> None:
        items = plan(lake, HOURLY, scope)

        assert items == []

    def test_still_reports_violations_without_a_table(self, lake: Lake) -> None:
        put_stray(lake, f"{DAY_PREFIX}tmp/part-0.parquet")

        items = plan(lake, HOURLY, RECENT)

        assert items == [violation(table_directory(f"{DAY_PREFIX}tmp/"))]


class TestReconcilePlannerUnpartitionedTable:
    @pytest.mark.parametrize("scope", [RECENT, EVERYTHING], ids=["recent", "all"])
    def test_plans_nothing_whatever_the_table_holds(
        self, lake: Lake, scope: ReconcileScope
    ) -> None:
        lake.create_table(UNPARTITIONED)
        lake.put_in_partition(UNPARTITIONED, (), "part-0.parquet", b"data")
        put_stray(lake, "tmp/part-0.parquet")

        items = plan(lake, UNPARTITIONED, scope)

        assert items == []


class TestReconcilePlannerApplyFlag:
    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_carries_the_apply_flag_on_every_item(
        self, lake: Lake, apply: bool
    ) -> None:
        seed_every_action(lake)

        items = plan(lake, HOURLY, RECENT, apply)

        assert items == [
            register(HOUR_15, apply),
            remove(HOUR_13, apply),
            mark_empty(HOUR_14, apply),
            violation(table_directory(f"{DAY_PREFIX}tmp/"), apply),
        ]

    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_carries_the_apply_flag_through_a_full_walk(
        self, lake: Lake, apply: bool
    ) -> None:
        seed_every_action(lake)

        items = plan(lake, HOURLY, EVERYTHING, apply)

        assert [item.apply for item in items] == [apply] * 4


class TestReconcilePlannerOrdering:
    def test_lists_registrations_before_emptiness_items_before_violations(
        self, lake: Lake
    ) -> None:
        seed_every_action(lake)

        items = plan(lake, HOURLY, RECENT)

        assert [item.action for item in items] == [
            ReconcileAction.REGISTER,
            ReconcileAction.REMOVE,
            ReconcileAction.MARK_EMPTY,
            ReconcileAction.REPORT_VIOLATION,
        ]

    def test_orders_empty_partitions_by_values_whatever_the_catalog_order(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        for values in (HOUR_15, HOUR_13, HOUR_14):
            lake.add_catalog_partition(HOURLY, values)
        save_empty_candidate(lake, HOUR_14, NOW - HOURLY.removal_grace)

        items = plan(lake, HOURLY, RECENT)

        assert items == [mark_empty(HOUR_13), remove(HOUR_14), mark_empty(HOUR_15)]

    def test_orders_a_full_walk_by_values_then_by_location(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        lake.add_catalog_partition(HOURLY, ("2024", "01", "05", "03"))
        lake.add_catalog_partition(HOURLY, ("2025", "06", "01", "00"))
        put_stray(lake, "zzz/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}arrivalHour=xx/part-0.parquet")

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [
            register(HOUR_14),
            mark_empty(("2024", "01", "05", "03")),
            mark_empty(("2025", "06", "01", "00")),
            violation(table_directory(f"{DAY_PREFIX}arrivalHour=xx/")),
            violation(table_directory("zzz/")),
        ]


class TestReconcilePlannerReadOnly:
    @pytest.mark.parametrize("scope", [RECENT, EVERYTHING], ids=["recent", "all"])
    def test_writes_nothing_to_the_catalog_or_the_state_store(
        self, lake: Lake, scope: ReconcileScope
    ) -> None:
        seed_every_action(lake)
        table_before = lake.table(HOURLY)
        partitions_before = lake.catalog_partition_values(HOURLY)
        empty_candidate = lake.state.find_partition(INVENTORY_REF, HOUR_13)

        plan(lake, HOURLY, scope, apply=True)

        assert lake.table(HOURLY) == table_before
        assert lake.catalog_partition_values(HOURLY) == partitions_before
        assert lake.state.find_partition(INVENTORY_REF, HOUR_13) == empty_candidate
        assert lake.state.find_partition(INVENTORY_REF, HOUR_14) is None
        assert lake.state.find_partition(INVENTORY_REF, HOUR_15) is None

    def test_does_not_create_a_missing_table(self, lake: Lake) -> None:
        put_data(lake, HOUR_14)

        plan(lake, HOURLY, RECENT, apply=True)

        assert lake.table(HOURLY) is None


class TestReconcilePlannerIteration:
    def test_returns_an_iterator_of_items(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)

        planned = planner_for(lake, HOURLY).plan(HOURLY, RECENT, False)

        assert isinstance(planned, Iterator)
        assert list(planned) == [register(HOUR_14)]
