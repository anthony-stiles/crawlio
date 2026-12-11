import pytest
from crawlio.application.reconcile import ReconcileScope
from crawlio.domain.catalog import PartitionValues

from .application_fixtures import NOW, Lake
from .reconcile_fixtures import (
    DAY_PREFIX,
    EVERYTHING,
    EXCLUDING,
    HOUR_13,
    HOUR_14,
    HOUR_15,
    HOURLY,
    RECENT,
    REGIONAL,
    add_misfit_partition,
    hour_directory,
    mark_empty,
    plan,
    put_data,
    put_stray,
    register,
    remove,
    save_empty_candidate,
    table_directory,
    violation,
)

STRAY_DIRECTORY_NAMES = [
    pytest.param("arrivalHour=xx", id="hour-that-is-not-a-number"),
    pytest.param("arrivalHour=1", id="hour-without-zero-padding"),
    pytest.param("arrivalHour=14.bak", id="hour-with-a-suffix"),
    pytest.param("tmp", id="unrelated-name"),
]
HIDDEN_DIRECTORY_NAMES = [
    pytest.param("_temporary", id="underscore"),
    pytest.param(".staging", id="dot"),
]
MISFIT_PARTITIONS: dict[str, tuple[PartitionValues, str]] = {
    "too-few-values": (("2026", "10", "28"), DAY_PREFIX),
    "too-many-values": (
        ("2026", "10", "28", "14", "30"),
        f"{DAY_PREFIX}arrivalHour=14/arrivalMinute=30/",
    ),
    "hour-without-zero-padding": (
        ("2026", "10", "28", "5"),
        f"{DAY_PREFIX}arrivalHour=5/",
    ),
    "month-without-zero-padding": (
        ("2026", "1", "28", "05"),
        "arrivalYear=2026/arrivalMonth=1/arrivalDay=28/arrivalHour=05/",
    ),
    "hour-that-is-not-a-number": (
        ("2026", "10", "28", "xx"),
        f"{DAY_PREFIX}arrivalHour=xx/",
    ),
    "value-containing-a-slash": (
        ("2026", "10", "28", "1/2"),
        f"{DAY_PREFIX}arrivalHour=1/2/",
    ),
    "blank-value": (("2026", "10", "28", ""), f"{DAY_PREFIX}arrivalHour=/"),
    "location-outside-the-layout": (("2026", "10", "28", "7"), "legacy/hour-7/"),
}
MISFIT_CASES = [
    pytest.param(values, relative, id=name)
    for name, (values, relative) in MISFIT_PARTITIONS.items()
]
REGION_MISFIT_CASES = [
    pytest.param(("eu", "west"), "region=eu/west/", id="too-many-values"),
    pytest.param(("eu/west",), "region=eu/west/", id="value-containing-a-slash"),
    pytest.param(("",), "region=/", id="blank-value"),
]
STRAY_DIRECTORIES_THAT_ARE_ALSO_MISFITS = [
    pytest.param(
        f"{DAY_PREFIX}arrivalHour=xx/",
        ("2026", "10", "28", "xx"),
        id="stray-hour-directory",
    ),
    pytest.param("tmp/", ("2026", "10", "28"), id="stray-top-level-directory"),
]


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


class TestReconcilePlannerWindowedViolations:
    @pytest.mark.parametrize("name", STRAY_DIRECTORY_NAMES)
    def test_reports_a_directory_beside_the_window_hours_that_breaks_the_layout(
        self, lake: Lake, name: str
    ) -> None:
        lake.create_table(HOURLY)
        put_data(lake, HOUR_14)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        put_stray(lake, f"{DAY_PREFIX}{name}/part-0.parquet")

        items = plan(lake, HOURLY, RECENT)

        assert items == [violation(table_directory(f"{DAY_PREFIX}{name}/"))]

    def test_reports_a_stray_directory_even_when_it_holds_a_valid_looking_hour(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_stray(lake, f"{DAY_PREFIX}tmp/arrivalHour=14/part-0.parquet")

        items = plan(lake, HOURLY, RECENT)

        assert items == [violation(table_directory(f"{DAY_PREFIX}tmp/"))]

    def test_reports_violations_ordered_by_location(self, lake: Lake) -> None:
        lake.create_table(HOURLY)
        put_stray(lake, f"{DAY_PREFIX}tmp/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}arrivalHour=xx/part-0.parquet")

        items = plan(lake, HOURLY, RECENT)

        assert items == [
            violation(table_directory(f"{DAY_PREFIX}arrivalHour=xx/")),
            violation(table_directory(f"{DAY_PREFIX}tmp/")),
        ]

    @pytest.mark.parametrize("name", HIDDEN_DIRECTORY_NAMES)
    def test_skips_a_hidden_directory_silently(self, lake: Lake, name: str) -> None:
        lake.create_table(HOURLY)
        put_stray(lake, f"{DAY_PREFIX}{name}/part-0.parquet")

        items = plan(lake, HOURLY, RECENT)

        assert items == []

    def test_skips_a_directory_excluded_by_the_contract_and_still_reports_the_rest(
        self, lake: Lake
    ) -> None:
        lake.create_table(EXCLUDING)
        put_data(lake, HOUR_14, EXCLUDING)
        put_data(lake, HOUR_13, EXCLUDING)
        put_stray(lake, f"{DAY_PREFIX}archive/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}tmp/part-0.parquet")

        items = plan(lake, EXCLUDING, RECENT)

        assert items == [
            register(HOUR_14),
            violation(table_directory(f"{DAY_PREFIX}tmp/")),
        ]

    def test_does_not_look_for_violations_in_days_outside_the_window(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        put_stray(
            lake,
            "arrivalYear=2026/arrivalMonth=10/arrivalDay=20/tmp/part-0.parquet",
        )

        items = plan(lake, HOURLY, RECENT)

        assert items == []


class TestReconcilePlannerMisfitCatalogPartitions:
    @pytest.mark.parametrize(("values", "relative"), MISFIT_CASES)
    def test_reports_a_catalog_partition_that_does_not_fit_the_layout_as_a_violation(
        self, lake: Lake, values: PartitionValues, relative: str
    ) -> None:
        location = table_directory(relative)
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, values, location)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [violation(location)]

    @pytest.mark.parametrize("scope", [RECENT, EVERYTHING], ids=["recent", "all"])
    @pytest.mark.parametrize(("values", "relative"), REGION_MISFIT_CASES)
    def test_reports_a_misfit_partition_of_a_non_time_layout_whatever_the_scope(
        self,
        lake: Lake,
        values: PartitionValues,
        relative: str,
        scope: ReconcileScope,
    ) -> None:
        location = table_directory(relative)
        lake.create_table(REGIONAL)
        add_misfit_partition(lake, REGIONAL, values, location)

        items = plan(lake, REGIONAL, scope)

        assert items == [violation(location)]

    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_carries_the_apply_flag_on_the_violation(
        self, lake: Lake, apply: bool
    ) -> None:
        location = table_directory(f"{DAY_PREFIX}arrivalHour=5/")
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, ("2026", "10", "28", "5"), location)

        items = plan(lake, HOURLY, EVERYTHING, apply)

        assert items == [violation(location, apply)]

    def test_never_removes_a_misfit_partition_whose_state_stayed_empty_beyond_the_grace(
        self, lake: Lake
    ) -> None:
        values = ("2026", "10", "28", "5")
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, values, hour_directory(values))
        save_empty_candidate(lake, values, NOW - HOURLY.removal_grace)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [violation(hour_directory(values))]

    def test_reports_every_kind_of_misfit_at_once_ordered_by_location(
        self, lake: Lake
    ) -> None:
        lake.create_table(HOURLY)
        for values, relative in MISFIT_PARTITIONS.values():
            add_misfit_partition(lake, HOURLY, values, table_directory(relative))

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [
            violation(table_directory(relative))
            for relative in sorted(
                relative for _, relative in MISFIT_PARTITIONS.values()
            )
        ]

    def test_keeps_planning_the_valid_partitions_and_orders_misfits_among_stray_directories(
        self, lake: Lake
    ) -> None:
        misfit_hour = ("2026", "10", "28", "5")
        lake.create_table(HOURLY)
        put_data(lake, HOUR_15)
        lake.add_catalog_partition(HOURLY, HOUR_13)
        save_empty_candidate(lake, HOUR_13, NOW - HOURLY.removal_grace)
        lake.add_catalog_partition(HOURLY, HOUR_14)
        add_misfit_partition(lake, HOURLY, misfit_hour, hour_directory(misfit_hour))
        add_misfit_partition(
            lake, HOURLY, ("2026", "10", "28"), table_directory(DAY_PREFIX)
        )
        add_misfit_partition(
            lake,
            HOURLY,
            ("2026", "10", "28", "7"),
            table_directory("unknown/hour-7/"),
        )
        put_stray(lake, "tmp/part-0.parquet")
        put_stray(lake, f"{DAY_PREFIX}arrivalHour=xx/part-0.parquet")

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [
            register(HOUR_15),
            remove(HOUR_13),
            mark_empty(HOUR_14),
            violation(table_directory(DAY_PREFIX)),
            violation(hour_directory(misfit_hour)),
            violation(table_directory(f"{DAY_PREFIX}arrivalHour=xx/")),
            violation(table_directory("tmp/")),
            violation(table_directory("unknown/hour-7/")),
        ]

    def test_leaves_a_misfit_partition_alone_when_the_scope_is_a_recent_window(
        self, lake: Lake
    ) -> None:
        values = ("2026", "10", "28", "5")
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, values, hour_directory(values))

        items = plan(lake, HOURLY, RECENT)

        assert items == []


class TestReconcilePlannerMisfitViolationUniqueness:
    @pytest.mark.parametrize(
        ("relative", "values"), STRAY_DIRECTORIES_THAT_ARE_ALSO_MISFITS
    )
    def test_reports_a_location_once_when_a_stray_directory_is_also_a_misfit_partition(
        self, lake: Lake, relative: str, values: PartitionValues
    ) -> None:
        location = table_directory(relative)
        lake.create_table(HOURLY)
        put_stray(lake, f"{relative}part-0.parquet")
        add_misfit_partition(lake, HOURLY, values, location)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [violation(location)]

    def test_reports_a_location_once_when_several_misfit_partitions_share_it(
        self, lake: Lake
    ) -> None:
        location = table_directory(f"{DAY_PREFIX}arrivalHour=5/")
        lake.create_table(HOURLY)
        add_misfit_partition(lake, HOURLY, ("2026", "10", "28", "5"), location)
        add_misfit_partition(lake, HOURLY, ("2026", "10", "28", "5", "x"), location)
        add_misfit_partition(lake, HOURLY, ("2026", "10", "28"), location)

        items = plan(lake, HOURLY, EVERYTHING)

        assert items == [violation(location)]
