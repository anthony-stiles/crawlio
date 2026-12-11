from pathlib import Path

import pytest
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.ports.errors import TransientError

from ..handlers.aws_fixtures import ARCHIVE_URI, OBJECTS_TABLE, STATE_TABLE
from ..handlers.runtime_fixtures import (
    BUCKET,
    INVENTORY_REF,
    create_inventory_table,
    inventory_config,
    new_memory_ports,
    put_daily_inventory_object,
    put_inventory_object,
    register_item_for_region,
)
from .cli_fixtures import (
    DAY_20_LINE,
    DAY_28_LINE,
    EU_LINE,
    RESOURCE_ENVIRONMENT,
    STRAY_DIRECTORY_URI,
    STRAY_LINE,
    TABLE_ARGUMENT,
    UNKNOWN_TABLE_ARGUMENT,
    US_LINE,
    CliRun,
    ResourceRecordingEnvironment,
    ThrottledCatalog,
    daily_inventory_document,
    memory_environment,
    put_config_object,
    put_stray_object,
    resource_problems,
    resourced_environment,
    run_cli,
    seed_every_action,
    write_config,
)

ONE_DAY = [DAY_28_LINE, "1 items: register=1"]
TWO_DAYS = [DAY_20_LINE, DAY_28_LINE, "2 items: register=2"]
EU_ITEM = register_item_for_region("eu", apply=False).to_dict()
US_ITEM = register_item_for_region("us", apply=False).to_dict()
STRAY_ITEM = ReconcileItem(
    INVENTORY_REF,
    (),
    ReconcileAction.REPORT_VIOLATION,
    S3Location.parse(STRAY_DIRECTORY_URI),
    False,
).to_dict()
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"
MALFORMED_TABLES = (
    "inventory",
    "example_db.inventory.extra",
    ".inventory",
    "example_db.",
    "",
)
SINCE_INSTANTS = [
    pytest.param("2026-10-20T00:00:00+00:00", TWO_DAYS, id="utc-offset"),
    pytest.param("2026-10-20T00:00:00Z", TWO_DAYS, id="zulu"),
    pytest.param("2026-10-21T01:00:00+02:00", TWO_DAYS, id="offset-ahead-of-utc"),
    pytest.param("2026-10-21T01:00:00+00:00", ONE_DAY, id="same-wall-clock-in-utc"),
    pytest.param("2026-10-28T00:00:00+00:00", ONE_DAY, id="first-instant-of-today"),
]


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
    return str(write_config(tmp_path))


@pytest.fixture
def daily_memory() -> InMemoryPorts:
    memory = new_memory_ports()
    put_daily_inventory_object(memory, "2026", "10", "28")
    put_daily_inventory_object(memory, "2026", "10", "20")

    return memory


@pytest.fixture
def daily_environment(daily_memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(daily_memory)


def daily_config_path(directory: Path, lookback_hours: int = 24) -> str:
    return str(write_config(directory, daily_inventory_document(lookback_hours)))


def plan(
    config: str, *options: str, environment: MemoryCliEnvironment | None = None
) -> CliRun:
    return run_cli(
        "plan", config, "--table", TABLE_ARGUMENT, *options, environment=environment
    )


class TestPlanItems:
    def test_lists_the_partitions_to_register_and_counts_them(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = plan(config_path, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [EU_LINE, US_LINE, "2 items: register=2"]
        assert run.stderr == ""

    def test_reports_a_bare_count_when_nothing_needs_repair(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())

        run = plan(config_path, environment=resourced_environment(memory))

        assert run.exit_code == 0
        assert run.stdout_lines == ["0 items"]

    def test_lists_every_action_in_plan_order_and_counts_them_by_action(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        seed_every_action(memory)

        run = plan(config_path, environment=resourced_environment(memory))

        assert run.stdout_lines == [
            EU_LINE,
            f"remove de s3://{BUCKET}/lake/inventory/region=de/",
            f"mark_empty fr s3://{BUCKET}/lake/inventory/region=fr/",
            STRAY_LINE,
            "4 items: register=1, mark_empty=1, remove=1, report_violation=1",
        ]

    def test_joins_the_values_of_a_deeper_partition_with_slashes(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(
            daily_config_path(tmp_path),
            "--scope",
            "all",
            environment=daily_environment,
        )

        assert run.stdout_lines == TWO_DAYS

    def test_never_writes_to_the_catalog_or_the_state_store(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        table = memory.catalog.get_table(INVENTORY_REF)
        assert table is not None

        run = plan(config_path, environment=environment)

        assert run.exit_code == 0
        assert memory.catalog.get_partitions(table, [("eu",), ("us",)]) == {}
        assert memory.state.find_partition(INVENTORY_REF, ("us",)) is None


class TestPlanViolations:
    def test_exits_with_one_and_still_writes_the_lines(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = plan(config_path, environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines == [
            EU_LINE,
            US_LINE,
            STRAY_LINE,
            "3 items: register=2, report_violation=1",
        ]
        assert run.stderr == ""


class TestPlanScope:
    def test_plans_only_the_lookback_of_the_table_by_default(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(daily_config_path(tmp_path), environment=daily_environment)

        assert run.stdout_lines == ONE_DAY

    def test_widens_the_default_with_the_lookback_of_the_table(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        config = daily_config_path(tmp_path, lookback_hours=240)

        run = plan(config, environment=daily_environment)

        assert run.stdout_lines == TWO_DAYS

    def test_plans_every_partition_with_scope_all(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(
            daily_config_path(tmp_path),
            "--scope",
            "all",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == TWO_DAYS

    @pytest.mark.parametrize(("since", "expected_lines"), SINCE_INSTANTS)
    def test_plans_from_an_instant_with_a_timezone(
        self,
        daily_environment: MemoryCliEnvironment,
        tmp_path: Path,
        since: str,
        expected_lines: list[str],
    ) -> None:
        run = plan(
            daily_config_path(tmp_path),
            "--since",
            since,
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == expected_lines

    def test_refuses_an_instant_without_a_timezone(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(
            daily_config_path(tmp_path),
            "--since",
            "2026-10-20T00:00:00",
            environment=daily_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")
        assert "timezone" in run.stderr

    def test_refuses_an_instant_in_the_future(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = plan(
            daily_config_path(tmp_path),
            "--since",
            "2026-10-29T00:00:00+00:00",
            environment=daily_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan: ")

    @pytest.mark.parametrize("since", ["yesterday", "2026-13-45T00:00:00Z", ""])
    def test_rejects_an_instant_that_is_not_iso_8601(
        self, environment: MemoryCliEnvironment, config_path: str, since: str
    ) -> None:
        run = plan(config_path, "--since", since, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --since:" in run.stderr

    @pytest.mark.parametrize(
        "options",
        [
            ("--since", "2026-10-20T00:00:00Z", "--scope", "all"),
            ("--scope", "all", "--since", "2026-10-20T00:00:00Z"),
        ],
    )
    def test_rejects_an_instant_together_with_scope_all(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        run = plan(config_path, *options, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "not allowed with" in run.stderr


class TestPlanTable:
    @pytest.mark.parametrize("table", MALFORMED_TABLES)
    def test_rejects_a_malformed_table(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = run_cli("plan", config_path, "--table", table, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr

    def test_requires_a_table(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli("plan", config_path, environment=environment)

        assert run.exit_code == 2
        assert "--table" in run.stderr

    @pytest.mark.parametrize(
        "table", [UNKNOWN_TABLE_ARGUMENT, "example_db_archive.inventory"]
    )
    def test_refuses_a_table_that_is_not_configured(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = run_cli("plan", config_path, "--table", table, environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio plan: table {table} is not configured\n"

    def test_matches_the_table_without_regard_to_case(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            config_path,
            "--table",
            "Example_DB.Inventory",
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [EU_LINE, US_LINE, "2 items: register=2"]


class TestPlanConfig:
    def test_reads_the_config_from_the_object_store(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        config_uri = put_config_object(memory)

        run = plan(config_uri, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [EU_LINE, US_LINE, "2 items: register=2"]

    def test_refuses_a_config_that_is_not_valid(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        invalid = tmp_path / "invalid.json"
        invalid.write_text("{}")

        run = plan(str(invalid), environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio plan:")


class TestJsonPlan:
    def test_reports_the_items_beside_the_lines(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = plan(config_path, "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "plan",
            "ok": True,
            "applied": False,
            "lines": [EU_LINE, US_LINE, "2 items: register=2"],
            "items": [EU_ITEM, US_ITEM],
        }

    def test_accepts_the_flag_before_the_arguments(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            "--json",
            config_path,
            "--table",
            TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.report()["items"] == [EU_ITEM, US_ITEM]

    def test_reports_a_plan_with_a_violation_as_not_ok_but_complete(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = plan(config_path, "--json", environment=environment)

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "plan",
            "ok": False,
            "applied": False,
            "lines": [
                EU_LINE,
                US_LINE,
                STRAY_LINE,
                "3 items: register=2, report_violation=1",
            ],
            "items": [EU_ITEM, US_ITEM, STRAY_ITEM],
        }

    def test_reports_an_empty_plan(self, config_path: str) -> None:
        memory = new_memory_ports()
        create_inventory_table(memory, inventory_config())

        run = plan(config_path, "--json", environment=resourced_environment(memory))

        assert run.exit_code == 0
        assert run.report()["items"] == []
        assert run.report()["lines"] == ["0 items"]

    def test_reports_an_instant_without_a_timezone_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = plan(
            config_path,
            "--since",
            "2026-10-20T00:00:00",
            "--json",
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert set(run.report()) == {"schemaVersion", "command", "ok", "error"}
        assert run.report()["ok"] is False
        assert run.reported_error()["type"] == "ReconcileError"
        assert "timezone" in str(run.reported_error()["message"])

    def test_reports_an_unknown_table_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "plan",
            config_path,
            "--table",
            UNKNOWN_TABLE_ARGUMENT,
            "--json",
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report()["schemaVersion"] == 1
        assert run.report()["command"] == "plan"
        assert run.report()["ok"] is False
        assert set(run.reported_error()) == {"type", "message"}
        assert run.reported_error()["message"] == (
            f"table {UNKNOWN_TABLE_ARGUMENT} is not configured"
        )

    def test_reports_an_invalid_config_as_a_json_error(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        invalid = tmp_path / "invalid.json"
        invalid.write_text("{}")

        run = plan(str(invalid), "--json", environment=environment)

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.reported_error()["type"] == "ConfigError"

    def test_reports_missing_resources_as_a_json_error(self, config_path: str) -> None:
        run = plan(config_path, "--json", environment=memory_environment())

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.reported_error() == {
            "type": "CliResourcesError",
            "message": str(resource_problems()),
        }


class TestPlanResources:
    def test_resolves_the_resources_from_the_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = plan(config_path, environment=environment)

        assert run.exit_code == 0
        assert environment.resources_seen == [
            CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    def test_lets_the_flags_override_the_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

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

    def test_resolves_each_resource_from_its_own_flag_or_variable(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        plan(
            config_path, "--objects-table", FLAG_OBJECTS_TABLE, environment=environment
        )

        assert environment.resources_seen == [
            CliResources(STATE_TABLE, FLAG_OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    def test_resolves_the_resources_from_flags_alone(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, {})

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

    def test_lists_every_missing_resource_at_once(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = plan(config_path, environment=memory_environment(memory))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio plan: {resource_problems()}\n"

    def test_lists_every_unusable_resource_at_once(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = plan(
            config_path,
            "--archive",
            "nonsense",
            environment=memory_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        for variable in RESOURCE_ENVIRONMENT:
            assert variable in run.stderr
        assert "'nonsense'" in run.stderr


class TestPlanFailures:
    def test_lets_a_transient_port_failure_propagate(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        memory.catalog = ThrottledCatalog()

        with pytest.raises(TransientError):
            plan(config_path, environment=resourced_environment(memory))
