from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairError,
    RepairOutcome,
)
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileItem
from crawlio.domain.state import PartitionStatus
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)
from crawlio.ports.errors import TransientError

from ..handlers.aws_fixtures import OBJECTS_TABLE, STATE_TABLE
from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    UnreachableSink,
    config_document,
    contract_named,
    create_inventory_table,
    event_bus_sink,
    inventory_config,
    log_sink,
    new_memory_ports,
    parse_config,
    put_daily_inventory_object,
    put_inventory_object,
    table_entry,
    with_event_bus_sink,
)
from .cli_fixtures import (
    DAY_20_LINE,
    DAY_28_LINE,
    EU_LINE,
    RESOURCE_ENVIRONMENT,
    STRAY_LINE,
    TABLE_ARGUMENT,
    US_LINE,
    CliRun,
    ResourceRecordingEnvironment,
    catalog_partition_without_data,
    daily_inventory_document,
    memory_environment,
    put_stray_object,
    region_directory,
    resourced_environment,
    run_cli,
    save_empty_candidate,
    write_config,
)

ONE_DAY = [DAY_28_LINE, "1 items: register=1"]
BOTH_DAYS = [DAY_20_LINE, DAY_28_LINE, "2 items: register=2"]
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"
RESOURCES_HEADER = "invalid crawlio resources:"
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
STRAY_URI_PREFIX = f"s3://{BUCKET}/lake/inventory"
ALPHA_STRAY_URI = f"{STRAY_URI_PREFIX}/alpha/"
ZETA_STRAY_URI = f"{STRAY_URI_PREFIX}/zeta/"
LEGACY_URI = f"{STRAY_URI_PREFIX}/legacy/"
ENVIRONMENT_VARIABLES = (
    STATE_TABLE_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    ARCHIVE_URI_VARIABLE,
)


class BusOutageEnvironment(MemoryCliEnvironment):
    def full_ports(self, resources: CliResources) -> RuntimePorts:
        unreachable = UnreachableSink(BUS_SINK_NAME, "bus unreachable")

        return with_event_bus_sink(super().full_ports(resources), unreachable)


class CorrelationCountingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts, environment: Mapping[str, str]) -> None:
        super().__init__(ports, environment)
        self.issued = 0

    def correlation_id(self) -> str:
        self.issued += 1

        return super().correlation_id()


class ThrottledSecondPartitionWrite(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self._writes = 0

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._writes += 1
        if self._writes == 2:
            raise TransientError("create_partitions", "ThrottlingException")
        super().create_partitions(table, partitions)


class InterceptedRepairs:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        intercept: Callable[[int, ReconcileItem], RepairOutcome | None],
    ) -> None:
        self.applied: list[ReconcileItem] = []
        original = PartitionRepair.apply

        def apply(
            repair: PartitionRepair, item: ReconcileItem, correlation_id: str
        ) -> RepairOutcome:
            self.applied.append(item)
            replacement = intercept(len(self.applied), item)
            if replacement is None:
                return original(repair, item, correlation_id)

            return replacement

        monkeypatch.setattr(PartitionRepair, "apply", apply)


def watch_repairs(monkeypatch: pytest.MonkeyPatch) -> InterceptedRepairs:
    return InterceptedRepairs(monkeypatch, lambda _number, _item: None)


def refuse_second_repair(monkeypatch: pytest.MonkeyPatch) -> InterceptedRepairs:
    def intercept(number: int, item: ReconcileItem) -> RepairOutcome | None:
        if number == 2:
            raise RepairError(f"no contract for table {item.table.qualified_name}")

        return None

    return InterceptedRepairs(monkeypatch, intercept)


def skip_second_repair(monkeypatch: pytest.MonkeyPatch) -> InterceptedRepairs:
    def intercept(number: int, _item: ReconcileItem) -> RepairOutcome | None:
        return RepairOutcome.SKIPPED if number == 2 else None

    return InterceptedRepairs(monkeypatch, intercept)


def reconcile(
    config: str, *options: str, environment: MemoryCliEnvironment | None = None
) -> CliRun:
    return run_cli(
        "reconcile",
        config,
        "--table",
        TABLE_ARGUMENT,
        *options,
        environment=environment,
    )


def plan(
    config: str, *options: str, environment: MemoryCliEnvironment | None = None
) -> CliRun:
    return run_cli(
        "plan", config, "--table", TABLE_ARGUMENT, *options, environment=environment
    )


def registered_among(
    memory: InMemoryPorts, *candidates: PartitionValues
) -> set[PartitionValues]:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return set(memory.catalog.get_partitions(table, list(candidates)))


def put_stray_object_in(
    memory: InMemoryPorts, directory: str, file_name: str = "part-0.parquet"
) -> None:
    memory.objects.put(
        ObjectKey(BUCKET, f"lake/inventory/{directory}/{file_name}"), b"stray"
    )


def reported_items(run: CliRun) -> list[dict[str, object]]:
    items = run.report()["items"]
    assert isinstance(items, list)
    assert all(isinstance(item, dict) for item in items)

    return items


def reported_lines(run: CliRun) -> list[str]:
    lines = run.report()["lines"]
    assert isinstance(lines, list)
    assert all(isinstance(line, str) for line in lines)

    return lines


def seed_two_of_every_action(memory: InMemoryPorts) -> None:
    config = inventory_config()
    create_inventory_table(memory, config)
    put_inventory_object(memory, region="us")
    put_inventory_object(memory, region="eu")
    removal_grace = contract_named(config, INVENTORY).removal_grace
    for region in ("fr", "ca", "de", "be"):
        catalog_partition_without_data(memory, region)
    for region in ("de", "be"):
        save_empty_candidate(memory, region, NOW - removal_grace)
    put_stray_object_in(memory, "zeta")
    put_stray_object_in(memory, "alpha")


@pytest.fixture
def memory() -> InMemoryPorts:
    memory = new_memory_ports()
    create_inventory_table(memory, inventory_config())
    put_inventory_object(memory, region="eu")
    put_inventory_object(memory)

    return memory


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, config_document(sinks=[log_sink()])))


@pytest.fixture
def daily_environment() -> MemoryCliEnvironment:
    memory = new_memory_ports()
    put_daily_inventory_object(memory, "2026", "10", "28")
    put_daily_inventory_object(memory, "2026", "10", "20")

    return resourced_environment(memory)


@pytest.fixture
def daily_config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, daily_inventory_document(24)))


@pytest.fixture
def many_actions() -> InMemoryPorts:
    memory = new_memory_ports()
    seed_two_of_every_action(memory)

    return memory


class TestSinceOffsets:
    @pytest.mark.parametrize(
        ("since", "expected_lines"),
        [
            pytest.param("2026-10-28T05:30:00+05:30", ONE_DAY, id="midnight-ahead"),
            pytest.param("2026-10-19T16:00:00-08:00", BOTH_DAYS, id="midnight-behind"),
            pytest.param("2026-10-27T16:00:00-08:00", ONE_DAY, id="behind-into-today"),
            pytest.param(
                "2026-10-19T15:59:59.999999-08:00", BOTH_DAYS, id="fraction-behind"
            ),
            pytest.param("2026-10-28T15:29:59.999999Z", ONE_DAY, id="fraction-zulu"),
            pytest.param("2026-10-28T15:30:00Z", ONE_DAY, id="exactly-now"),
            pytest.param("2026-10-28T21:00:00+05:30", ONE_DAY, id="now-ahead"),
            pytest.param("2026-10-28T07:30:00-08:00", ONE_DAY, id="now-behind"),
            pytest.param("2026-10-28T20:00:00+05:30", ONE_DAY, id="wall-clock-later"),
            pytest.param("2026-10-20 00:00:00+00:00", BOTH_DAYS, id="space-separator"),
        ],
    )
    def test_converts_the_offset_before_choosing_the_partitions(
        self,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
        since: str,
        expected_lines: list[str],
    ) -> None:
        run = plan(daily_config_path, "--since", since, environment=daily_environment)

        assert run.exit_code == 0
        assert run.stdout_lines == expected_lines

    @pytest.mark.parametrize(
        "since",
        [
            "2026-10-28T15:30:00.000001Z",
            "2026-10-28T15:30:01+00:00",
            "2026-10-28T20:00:00-08:00",
            "2026-10-29T05:00:00+05:30",
        ],
    )
    def test_refuses_an_instant_after_now_in_any_offset(
        self,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
        since: str,
    ) -> None:
        run = plan(daily_config_path, "--since", since, environment=daily_environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")
        assert "is later than now" in run.stderr

    @pytest.mark.parametrize(
        "since", ["2026-10-20", "2026-10-20T00:00:00.500", "2026-10-20 00:00"]
    )
    def test_refuses_an_instant_without_a_timezone_whatever_its_precision(
        self,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
        since: str,
    ) -> None:
        run = plan(daily_config_path, "--since", since, environment=daily_environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")
        assert "timezone" in run.stderr

    @pytest.mark.parametrize(
        "since", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]
    )
    def test_refuses_an_instant_outside_the_range_of_dates_instead_of_crashing(
        self,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
        since: str,
    ) -> None:
        run = plan(daily_config_path, "--since", since, environment=daily_environment)

        assert run.exit_code in (1, 2)
        assert run.stdout == ""

    def test_reports_an_instant_after_now_as_a_json_error(
        self, daily_environment: MemoryCliEnvironment, daily_config_path: str
    ) -> None:
        run = plan(
            daily_config_path,
            "--since",
            "2026-10-28T20:00:00-08:00",
            "--json",
            environment=daily_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.reported_error()["type"] == "ReconcileError"
        assert "is later than now" in str(run.reported_error()["message"])

    def test_applies_the_repairs_of_an_instant_exactly_now(
        self, daily_environment: MemoryCliEnvironment, daily_config_path: str
    ) -> None:
        run = reconcile(
            daily_config_path,
            "--since",
            "2026-10-28T15:30:00Z",
            "--apply",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{DAY_28_LINE} -> quarantined",
            "1 items: quarantined=1",
        ]

    def test_leaves_a_table_without_time_windowed_keys_whole(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = plan(
            config_path, "--since", "2026-10-28T00:00:00Z", environment=environment
        )

        assert run.stdout_lines == [EU_LINE, US_LINE, "2 items: register=2"]


class TestTableArgument:
    def test_lower_cases_an_upper_case_table_before_choosing_it(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            config_path,
            "--table",
            "EXAMPLE_DB.INVENTORY",
            "--json",
            environment=environment,
        )

        assert run.exit_code == 0
        assert [(item["database"], item["table"]) for item in reported_items(run)] == [
            ("example_db", "inventory"),
            ("example_db", "inventory"),
        ]

    def test_refuses_an_upper_case_table_that_is_not_configured(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            config_path,
            "--table",
            "EXAMPLE_DB.MISSING",
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.lower() == (
            "crawlio plan: table example_db.missing is not configured\n"
        )

    @pytest.mark.parametrize(
        "table",
        [".", "..", "example_db..inventory", "example_db.inventory.", " .inventory"],
    )
    def test_rejects_a_table_with_extra_or_empty_parts(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = run_cli("plan", config_path, "--table", table, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr

    @pytest.mark.parametrize(
        "options",
        [("--table", "inventory"), ("--table", TABLE_ARGUMENT, "--since", "yesterday")],
    )
    def test_keeps_a_usage_error_as_text_on_stderr_in_json_mode(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        run = run_cli(
            "reconcile", config_path, *options, "--json", environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith("usage: crawlio reconcile")

    def test_requires_a_config(self, environment: MemoryCliEnvironment) -> None:
        run = run_cli("plan", "--table", TABLE_ARGUMENT, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "config" in run.stderr

    def test_rejects_a_second_config(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            config_path,
            config_path,
            "--table",
            TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 2
        assert "unrecognized arguments" in run.stderr


class TestTableAbsentFromCatalog:
    @pytest.fixture
    def absent(self) -> InMemoryPorts:
        memory = new_memory_ports()
        put_inventory_object(memory, region="eu")
        put_inventory_object(memory)

        return memory

    def test_plans_every_directory_with_data_for_registration(
        self, absent: InMemoryPorts, config_path: str
    ) -> None:
        run = plan(config_path, environment=resourced_environment(absent))

        assert run.exit_code == 0
        assert run.stdout_lines == [EU_LINE, US_LINE, "2 items: register=2"]
        assert absent.catalog.get_table(INVENTORY_REF) is None

    def test_creates_nothing_in_a_dry_run(
        self, absent: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile(config_path, environment=resourced_environment(absent))

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{EU_LINE} -> dry_run",
            f"{US_LINE} -> dry_run",
            "2 items: dry_run=2",
        ]
        assert absent.catalog.get_table(INVENTORY_REF) is None

    def test_skips_a_violation_but_still_exits_with_one(
        self, absent: InMemoryPorts, config_path: str
    ) -> None:
        put_stray_object(absent)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(absent)
        )

        assert run.exit_code == 1
        assert run.stdout_lines == [
            f"{EU_LINE} -> quarantined",
            f"{US_LINE} -> quarantined",
            f"{STRAY_LINE} -> skipped",
            "3 items: skipped=1, quarantined=2",
        ]
        assert absent.catalog.get_table(INVENTORY_REF) is None

    def test_plans_nothing_when_no_directory_holds_data(self, config_path: str) -> None:
        run = plan(config_path, environment=resourced_environment(new_memory_ports()))

        assert run.exit_code == 0
        assert run.stdout_lines == ["0 items"]

    def test_plans_nothing_for_a_table_without_partition_keys(
        self, tmp_path: Path
    ) -> None:
        document = config_document(tables=[table_entry(INVENTORY, partitionKeys=[])])
        memory = new_memory_ports()
        put_stray_object(memory)

        run = plan(
            str(write_config(tmp_path, document)),
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["0 items"]


class TestSeveralViolations:
    def test_lists_every_violation_in_uri_order_and_counts_them(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object_in(memory, "zeta")
        put_stray_object_in(memory, "alpha")

        run = plan(config_path, environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines == [
            EU_LINE,
            US_LINE,
            f"report_violation - {ALPHA_STRAY_URI}",
            f"report_violation - {ZETA_STRAY_URI}",
            "4 items: register=2, report_violation=2",
        ]

    def test_lists_a_directory_with_several_stray_objects_once(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object_in(memory, "alpha", "part-0.parquet")
        put_stray_object_in(memory, "alpha", "part-1.parquet")

        run = plan(config_path, environment=environment)

        assert run.stdout_lines[2:] == [
            f"report_violation - {ALPHA_STRAY_URI}",
            "3 items: register=2, report_violation=1",
        ]

    def test_lists_a_cataloged_partition_that_does_not_fit_the_layout(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        table = memory.catalog.get_table(INVENTORY_REF)
        assert table is not None
        misfit = CatalogPartition(("old", "extra"), S3Location.parse(LEGACY_URI))
        memory.catalog.create_partitions(table, [misfit])
        put_stray_object_in(memory, "zeta")

        run = plan(config_path, environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines[2:] == [
            f"report_violation - {LEGACY_URI}",
            f"report_violation - {ZETA_STRAY_URI}",
            "4 items: register=2, report_violation=2",
        ]

    def test_lists_a_directory_that_is_also_cataloged_once(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        table = memory.catalog.get_table(INVENTORY_REF)
        assert table is not None
        misfit = CatalogPartition(("old", "extra"), S3Location.parse(LEGACY_URI))
        memory.catalog.create_partitions(table, [misfit])
        put_stray_object_in(memory, "legacy")

        run = plan(config_path, environment=environment)

        assert run.stdout_lines[2:] == [
            f"report_violation - {LEGACY_URI}",
            "3 items: register=2, report_violation=1",
        ]

    def test_reports_every_violation_as_not_ok_in_json(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object_in(memory, "zeta")
        put_stray_object_in(memory, "alpha")

        run = plan(config_path, "--json", environment=environment)

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert [item["location"] for item in reported_items(run)[2:]] == [
            ALPHA_STRAY_URI,
            ZETA_STRAY_URI,
        ]

    def test_reports_every_violation_when_applied(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object_in(memory, "zeta")
        put_stray_object_in(memory, "alpha")

        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines[2:] == [
            f"report_violation - {ALPHA_STRAY_URI} -> reported",
            f"report_violation - {ZETA_STRAY_URI} -> reported",
            "4 items: registered=2, reported=2",
        ]
        assert [envelope.correlation_id for envelope in memory.log.published] == [
            "cli-1",
            "cli-1",
            "cli-1",
            "cli-1",
        ]

    def test_exits_with_one_for_a_violation_in_a_dry_run_and_reports_it_in_json(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = reconcile(config_path, "--json", environment=environment)

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.report()["applied"] is False
        assert [item["outcome"] for item in reported_items(run)] == ["dry_run"] * 3


class TestStableOrder:
    def test_lists_every_action_in_a_fixed_order_whatever_the_creation_order(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        run = plan(config_path, environment=resourced_environment(many_actions))

        assert run.exit_code == 1
        assert run.stdout_lines == [
            EU_LINE,
            US_LINE,
            f"remove be {region_directory('be').uri}",
            f"mark_empty ca {region_directory('ca').uri}",
            f"remove de {region_directory('de').uri}",
            f"mark_empty fr {region_directory('fr').uri}",
            f"report_violation - {ALPHA_STRAY_URI}",
            f"report_violation - {ZETA_STRAY_URI}",
            "8 items: register=2, mark_empty=2, remove=2, report_violation=2",
        ]

    def test_repeats_the_same_plan_on_every_run(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        environment = resourced_environment(many_actions)

        first = plan(config_path, environment=environment)
        second = plan(config_path, environment=environment)

        assert first.stdout == second.stdout

    def test_applies_the_items_in_the_order_of_the_plan(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        environment = resourced_environment(many_actions)

        planned = plan(config_path, environment=environment)
        applied = reconcile(config_path, "--apply", environment=environment)

        assert applied.stdout_lines[:-1] == [
            f"{line} -> {outcome}"
            for line, outcome in zip(
                planned.stdout_lines[:-1],
                [
                    "registered",
                    "registered",
                    "removed",
                    "marked_empty",
                    "removed",
                    "marked_empty",
                    "reported",
                    "reported",
                ],
                strict=True,
            )
        ]
        assert applied.stdout_lines[-1] == (
            "8 items: registered=2, marked_empty=2, removed=2, reported=2"
        )


class TestApplyFailures:
    def test_keeps_the_first_repair_when_the_second_is_refused(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repairs = refuse_second_repair(monkeypatch)

        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            "crawlio reconcile: no contract for table example_db.inventory\n"
        )
        assert len(repairs.applied) == 2
        assert registered_among(memory, ("eu",), ("us",)) == {("eu",)}

    def test_reports_the_refusal_as_the_only_json_document(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refuse_second_repair(monkeypatch)

        run = reconcile(config_path, "--apply", "--json", environment=environment)

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": False,
            "error": {
                "type": "RepairError",
                "message": "no contract for table example_db.inventory",
            },
        }

    def test_repairs_the_rest_when_rerun_after_a_refusal(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refuse_second_repair(monkeypatch)
        reconcile(config_path, "--apply", environment=environment)
        monkeypatch.undo()

        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [f"{US_LINE} -> registered", "1 items: registered=1"]
        assert registered_among(memory, ("eu",), ("us",)) == {("eu",), ("us",)}

    def test_keeps_the_first_repair_when_the_second_fails_transiently(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        memory.catalog = ThrottledSecondPartitionWrite()
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory, region="eu")
        put_inventory_object(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout_lines == [
            f"{EU_LINE} -> registered",
            f"{US_LINE} -> retry",
            "2 items: registered=1, retry=1",
        ]
        assert registered_among(memory, ("eu",), ("us",)) == {("eu",)}

    def test_repairs_the_rest_when_rerun_after_a_transient_failure(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        memory.catalog = ThrottledSecondPartitionWrite()
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory, region="eu")
        put_inventory_object(memory)
        environment = resourced_environment(memory)
        reconcile(config_path, "--apply", environment=environment)

        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [f"{US_LINE} -> registered", "1 items: registered=1"]

    def test_counts_a_repair_that_changes_nothing_among_the_others(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        put_inventory_object(memory, region="jp")
        skip_second_repair(monkeypatch)

        run = reconcile(config_path, "--apply", "--json", environment=environment)

        assert run.exit_code == 0
        assert [item["outcome"] for item in reported_items(run)] == [
            "registered",
            "skipped",
            "registered",
        ]
        assert reported_lines(run)[-1] == "3 items: registered=2, skipped=1"
        assert registered_among(memory, ("eu",), ("jp",), ("us",)) == {
            ("eu",),
            ("us",),
        }


class TestCorrelationIds:
    def test_issues_a_new_id_for_every_run(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        reconcile(config_path, "--apply", environment=environment)
        put_inventory_object(memory, region="jp")
        put_inventory_object(memory, region="kr")

        reconcile(config_path, "--apply", environment=environment)

        assert [envelope.correlation_id for envelope in memory.log.published] == [
            "cli-1",
            "cli-1",
            "cli-2",
            "cli-2",
        ]

    def test_issues_no_id_for_a_dry_run(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = CorrelationCountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        reconcile(config_path, environment=environment)

        assert environment.issued == 0

    def test_issues_no_id_for_a_plan(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = CorrelationCountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        plan(config_path, environment=environment)

        assert environment.issued == 0


class TestJsonItems:
    def test_round_trips_every_planned_item(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        run = plan(
            config_path, "--json", environment=resourced_environment(many_actions)
        )

        items = reported_items(run)
        assert [item["action"] for item in items] == [
            "register",
            "register",
            "remove",
            "mark_empty",
            "remove",
            "mark_empty",
            "report_violation",
            "report_violation",
        ]
        assert [ReconcileItem.from_dict(item).to_dict() for item in items] == items
        assert len(reported_lines(run)) == len(items) + 1

    def test_pairs_every_applied_item_with_the_outcome_of_its_line(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile(
            config_path,
            "--apply",
            "--json",
            environment=resourced_environment(many_actions),
        )

        items = reported_items(run)
        lines = reported_lines(run)
        assert run.report()["applied"] is True
        assert all(item["apply"] is True for item in items)
        assert [item["outcome"] for item in items] == [
            "registered",
            "registered",
            "removed",
            "marked_empty",
            "removed",
            "marked_empty",
            "reported",
            "reported",
        ]
        assert all(
            line.startswith(f"{item['action']} ")
            and line.endswith(f"-> {item['outcome']}")
            for item, line in zip(items, lines, strict=False)
        )

    def test_reads_back_each_applied_item_without_its_outcome(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile(
            config_path,
            "--apply",
            "--json",
            environment=resourced_environment(many_actions),
        )

        items = reported_items(run)

        assert [
            ReconcileItem.from_dict(planned).to_dict() == planned
            for planned in (
                {key: value for key, value in item.items() if key != "outcome"}
                for item in items
            )
        ] == [True] * len(items)

    def test_writes_the_same_lines_as_the_text_of_a_plan(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        environment = resourced_environment(many_actions)

        as_text = plan(config_path, environment=environment)
        as_json = plan(config_path, "--json", environment=environment)

        assert reported_lines(as_json) == as_text.stdout_lines

    def test_writes_the_same_lines_as_the_text_of_a_dry_run(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        environment = resourced_environment(many_actions)

        as_text = reconcile(config_path, environment=environment)
        as_json = reconcile(config_path, "--json", environment=environment)

        assert reported_lines(as_json) == as_text.stdout_lines

    def test_keeps_non_ascii_partition_values_intact(self, config_path: str) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory, region="são paulo")
        location = "s3://example-lake/lake/inventory/region=são paulo/"
        environment = resourced_environment(memory)

        as_text = plan(config_path, environment=environment)
        as_json = plan(config_path, "--json", environment=environment)

        assert as_text.stdout_lines[0] == f"register são paulo {location}"
        assert reported_items(as_json)[0]["values"] == ["são paulo"]
        assert reported_items(as_json)[0]["location"] == location

    def test_reports_an_empty_reconcile_with_no_items(self, config_path: str) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())

        run = reconcile(
            config_path,
            "--apply",
            "--json",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": True,
            "applied": True,
            "lines": ["0 items"],
            "items": [],
        }


class TestJsonPlacement:
    @pytest.mark.parametrize("position", [0, 1, 3, 5])
    def test_accepts_the_flag_between_any_two_arguments(
        self, environment: MemoryCliEnvironment, config_path: str, position: int
    ) -> None:
        words = [config_path, "--table", TABLE_ARGUMENT, "--scope", "all"]

        run = run_cli(
            "plan",
            *words[:position],
            "--json",
            *words[position:],
            environment=environment,
        )

        assert run.exit_code == 0
        assert len(run.stdout_lines) == 1
        assert reported_lines(run) == [EU_LINE, US_LINE, "2 items: register=2"]

    def test_accepts_the_flag_twice(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = plan(config_path, "--json", "--json", environment=environment)

        assert run.exit_code == 0
        assert len(run.stdout_lines) == 1


class TestResourceEdges:
    def test_lets_the_flags_replace_an_unusable_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        unusable = {
            STATE_TABLE_VARIABLE: "x",
            OBJECTS_TABLE_VARIABLE: "",
            ARCHIVE_URI_VARIABLE: "nonsense",
        }
        environment = ResourceRecordingEnvironment(memory, unusable)

        run = plan(
            config_path,
            "--state-table",
            FLAG_STATE_TABLE,
            "--objects-table",
            FLAG_OBJECTS_TABLE,
            "--archive",
            FLAG_ARCHIVE_URI,
            environment=environment,
        )

        assert run.exit_code == 0
        assert environment.resources_seen == [
            CliResources(
                FLAG_STATE_TABLE,
                FLAG_OBJECTS_TABLE,
                S3Location.parse(FLAG_ARCHIVE_URI),
            )
        ]

    @pytest.mark.parametrize(
        "present",
        [
            (STATE_TABLE_VARIABLE,),
            (OBJECTS_TABLE_VARIABLE,),
            (ARCHIVE_URI_VARIABLE,),
            (STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE),
            (STATE_TABLE_VARIABLE, ARCHIVE_URI_VARIABLE),
            (OBJECTS_TABLE_VARIABLE, ARCHIVE_URI_VARIABLE),
        ],
    )
    def test_lists_exactly_the_resources_that_are_missing(
        self, memory: InMemoryPorts, config_path: str, present: tuple[str, ...]
    ) -> None:
        variables = {name: RESOURCE_ENVIRONMENT[name] for name in present}
        missing = [name for name in ENVIRONMENT_VARIABLES if name not in present]

        run = plan(config_path, environment=memory_environment(memory, variables))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr_lines == [
            f"crawlio plan: {RESOURCES_HEADER}",
            *(f"{name} is required" for name in missing),
        ]

    def test_lets_a_flag_complete_a_partial_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        partial = {
            STATE_TABLE_VARIABLE: STATE_TABLE,
            OBJECTS_TABLE_VARIABLE: OBJECTS_TABLE,
        }
        environment = ResourceRecordingEnvironment(memory, partial)

        run = reconcile(
            config_path, "--archive", FLAG_ARCHIVE_URI, environment=environment
        )

        assert run.exit_code == 0
        assert environment.resources_seen == [
            CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(FLAG_ARCHIVE_URI))
        ]

    @pytest.mark.parametrize(
        ("flag", "value", "message"),
        [
            pytest.param(
                "--archive",
                "nonsense",
                f"{ARCHIVE_URI_VARIABLE} must be s3://bucket/prefix/, got 'nonsense'",
                id="archive",
            ),
            pytest.param(
                "--state-table",
                "ab",
                f"{STATE_TABLE_VARIABLE} must be 3 to 255 of A-Z a-z 0-9 _ . -, got 'ab'",
                id="short-state-table",
            ),
            pytest.param(
                "--objects-table",
                "has space",
                f"{OBJECTS_TABLE_VARIABLE} must be 3 to 255 of A-Z a-z 0-9 _ . -, "
                "got 'has space'",
                id="objects-table-with-space",
            ),
        ],
    )
    def test_lists_only_the_unusable_flag_beside_a_valid_environment(
        self,
        memory: InMemoryPorts,
        config_path: str,
        flag: str,
        value: str,
        message: str,
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = plan(config_path, flag, value, environment=environment)

        assert run.exit_code == 1
        assert run.stderr_lines == [f"crawlio plan: {RESOURCES_HEADER}", message]
        assert environment.resources_seen == []

    @pytest.mark.parametrize(
        ("flag", "variable"),
        [
            ("--state-table", STATE_TABLE_VARIABLE),
            ("--objects-table", OBJECTS_TABLE_VARIABLE),
            ("--archive", ARCHIVE_URI_VARIABLE),
        ],
    )
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_does_not_fall_back_to_the_environment_for_a_blank_flag(
        self,
        memory: InMemoryPorts,
        config_path: str,
        flag: str,
        variable: str,
        blank: str,
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = plan(config_path, flag, blank, environment=environment)

        assert run.exit_code == 1
        assert run.stderr_lines == [
            f"crawlio plan: {RESOURCES_HEADER}",
            f"{variable} is required",
        ]


class TestPlanSafety:
    def test_never_applies_a_repair_even_with_every_action_planned(
        self,
        many_actions: InMemoryPorts,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repairs = watch_repairs(monkeypatch)

        run = plan(config_path, environment=resourced_environment(many_actions))

        assert run.exit_code == 1
        assert repairs.applied == []

    def test_writes_nothing_when_violations_exist(
        self, many_actions: InMemoryPorts, config_path: str
    ) -> None:
        regions = [(name,) for name in ("eu", "us", "fr", "ca", "de", "be")]

        run = plan(config_path, environment=resourced_environment(many_actions))

        assert run.exit_code == 1
        assert registered_among(many_actions, *regions) == {
            ("fr",),
            ("ca",),
            ("de",),
            ("be",),
        }
        assert [
            many_actions.state.find_partition(INVENTORY_REF, value)
            for value in regions[:3]
        ] == [None, None, None]
        removable = many_actions.state.find_partition(INVENTORY_REF, ("de",))
        assert removable is not None
        assert removable.status is PartitionStatus.EMPTY_CANDIDATE
        assert many_actions.log.published == ()

    def test_does_not_accept_the_apply_flag(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = plan(config_path, "--apply", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "unrecognized arguments: --apply" in run.stderr
        assert registered_among(memory, ("eu",), ("us",)) == set()

    @pytest.mark.parametrize("command", ["plan", "reconcile"])
    def test_leaves_an_unreachable_event_bus_alone_without_apply(
        self, memory: InMemoryPorts, tmp_path: Path, command: str
    ) -> None:
        document = config_document(sinks=[event_bus_sink()])
        config = str(write_config(tmp_path, document))
        environment = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = run_cli(
            command, config, "--table", TABLE_ARGUMENT, environment=environment
        )

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 3


class TestConfigRefusals:
    def test_refuses_a_config_that_is_a_directory(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(str(tmp_path), environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")

    def test_refuses_a_config_that_is_not_text(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        binary = tmp_path / "binary.json"
        binary.write_bytes(b"\xff\xfe\x00\x80")

        run = plan(str(binary), environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")

    @pytest.mark.parametrize(
        "location", ["missing.json", "s3://example-lake/config/missing.json"]
    )
    def test_refuses_a_config_that_cannot_be_read(
        self, environment: MemoryCliEnvironment, tmp_path: Path, location: str
    ) -> None:
        config = location if location.startswith("s3:") else str(tmp_path / location)

        run = plan(config, environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")

    @pytest.mark.parametrize(
        "location", ["missing.json", "s3://example-lake/config/missing.json"]
    )
    def test_reports_a_config_that_cannot_be_read_as_a_json_error(
        self, environment: MemoryCliEnvironment, tmp_path: Path, location: str
    ) -> None:
        config = location if location.startswith("s3:") else str(tmp_path / location)

        run = reconcile(config, "--json", environment=environment)

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report()["ok"] is False
        assert run.reported_error()["type"] == "ConfigSourceError"


class TestOutcomesBeyondTheUsualRepairs:
    def test_reports_every_item_of_a_table_of_another_deployment_as_not_owned(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        foreign = parse_config({**config_document(), "deployment": "other-deployment"})
        create_inventory_table(memory, foreign)
        put_inventory_object(memory, region="eu")
        put_inventory_object(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{EU_LINE} -> not_owned",
            f"{US_LINE} -> not_owned",
            "2 items: not_owned=2",
        ]
        assert registered_among(memory, ("eu",), ("us",)) == set()

    def test_exits_with_one_for_a_violation_even_when_the_table_is_not_owned(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        foreign = parse_config({**config_document(), "deployment": "other-deployment"})
        create_inventory_table(memory, foreign)
        put_stray_object(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stdout_lines == [
            f"{STRAY_LINE} -> not_owned",
            "1 items: not_owned=1",
        ]

    def test_reports_an_object_that_cannot_be_inspected_as_rejected(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory, data=b"not a parquet file")

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [f"{US_LINE} -> rejected", "1 items: rejected=1"]
        assert registered_among(memory, ("us",)) == set()

    def test_reports_a_bare_count_when_nothing_needs_repair(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["0 items"]
