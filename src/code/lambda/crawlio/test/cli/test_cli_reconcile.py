from pathlib import Path

import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairError,
    RepairOutcome,
)
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts

from ..handlers.aws_fixtures import ARCHIVE_URI, OBJECTS_TABLE, STATE_TABLE
from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    INVENTORY_REF,
    UnreachableSink,
    config_document,
    create_inventory_table,
    daily_inventory_config,
    event_bus_sink,
    inventory_config,
    log_sink,
    new_memory_ports,
    put_daily_inventory_object,
    put_inventory_object,
    register_item_for_region,
    with_event_bus_sink,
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
    US_DIRECTORY_URI,
    US_LINE,
    CliRun,
    ResourceRecordingEnvironment,
    ThrottledPartitionWrites,
    daily_inventory_document,
    memory_environment,
    put_stray_object,
    resource_problems,
    resourced_environment,
    run_cli,
    seed_every_action,
    write_config,
)

BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
DAY_28 = ("2026", "10", "28")
DAY_20 = ("2026", "10", "20")
EU_ITEM = register_item_for_region("eu").to_dict()
US_ITEM = register_item_for_region("us").to_dict()
DRY_EU_ITEM = register_item_for_region("eu", apply=False).to_dict()
DRY_US_ITEM = register_item_for_region("us", apply=False).to_dict()
STRAY_ITEM = ReconcileItem(
    INVENTORY_REF,
    (),
    ReconcileAction.REPORT_VIOLATION,
    S3Location.parse(STRAY_DIRECTORY_URI),
    True,
).to_dict()
DECOMMISSIONED_LINE = f"remove de s3://{BUCKET}/lake/inventory/region=de/"
IDLE_LINE = f"mark_empty fr s3://{BUCKET}/lake/inventory/region=fr/"
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"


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
def daily_memory() -> InMemoryPorts:
    memory = new_memory_ports()
    create_inventory_table(memory, daily_inventory_config(lookback_hours=24))
    put_daily_inventory_object(memory, "2026", "10", "28")
    put_daily_inventory_object(memory, "2026", "10", "20")

    return memory


@pytest.fixture
def daily_environment(daily_memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(daily_memory)


@pytest.fixture
def daily_config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, daily_inventory_document(24)))


class BusOutageEnvironment(MemoryCliEnvironment):
    def full_ports(self, resources: CliResources) -> RuntimePorts:
        unreachable = UnreachableSink(BUS_SINK_NAME, "bus unreachable")

        return with_event_bus_sink(super().full_ports(resources), unreachable)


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


def registered_among(
    memory: InMemoryPorts, *candidates: PartitionValues
) -> set[PartitionValues]:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return set(memory.catalog.get_partitions(table, list(candidates)))


class TestReconcileDryRun:
    def test_reports_every_item_as_a_dry_run(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{EU_LINE} -> dry_run",
            f"{US_LINE} -> dry_run",
            "2 items: dry_run=2",
        ]
        assert run.stderr == ""

    def test_writes_nothing_to_the_catalog_the_state_store_or_the_sinks(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, environment=environment)

        assert run.exit_code == 0
        assert registered_among(memory, ("eu",), ("us",)) == set()
        assert memory.state.find_partition(INVENTORY_REF, ("us",)) is None
        assert memory.log.published == ()

    def test_exits_with_one_for_a_violation_and_still_writes_the_lines(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = reconcile(config_path, environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines == [
            f"{EU_LINE} -> dry_run",
            f"{US_LINE} -> dry_run",
            f"{STRAY_LINE} -> dry_run",
            "3 items: dry_run=3",
        ]
        assert run.stderr == ""

    def test_reports_the_items_as_planned_but_not_applied_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": True,
            "applied": False,
            "lines": [
                f"{EU_LINE} -> dry_run",
                f"{US_LINE} -> dry_run",
                "2 items: dry_run=2",
            ],
            "items": [
                {**DRY_EU_ITEM, "outcome": "dry_run"},
                {**DRY_US_ITEM, "outcome": "dry_run"},
            ],
        }


class TestReconcileApply:
    def test_registers_every_unregistered_partition(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{EU_LINE} -> registered",
            f"{US_LINE} -> registered",
            "2 items: registered=2",
        ]
        assert run.stderr == ""
        assert registered_among(memory, ("eu",), ("us",)) == {("eu",), ("us",)}
        descriptor = memory.catalog.partition_descriptor(INVENTORY_REF, ("us",))
        assert descriptor.location.uri == US_DIRECTORY_URI

    def test_reports_each_outcome_and_counts_them_in_outcome_order(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        seed_every_action(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stdout_lines == [
            f"{EU_LINE} -> registered",
            f"{DECOMMISSIONED_LINE} -> removed",
            f"{IDLE_LINE} -> marked_empty",
            f"{STRAY_LINE} -> reported",
            "4 items: registered=1, marked_empty=1, removed=1, reported=1",
        ]
        assert registered_among(memory, ("eu",), ("de",), ("fr",)) == {
            ("eu",),
            ("fr",),
        }

    def test_exits_with_one_for_a_reported_violation_and_still_writes_the_lines(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout_lines == [
            f"{EU_LINE} -> registered",
            f"{US_LINE} -> registered",
            f"{STRAY_LINE} -> reported",
            "3 items: registered=2, reported=1",
        ]

    def test_exits_with_zero_when_the_repairs_were_quarantined(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        put_inventory_object(memory, region="eu")
        put_inventory_object(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{EU_LINE} -> quarantined",
            f"{US_LINE} -> quarantined",
            "2 items: quarantined=2",
        ]
        assert memory.catalog.get_table(INVENTORY_REF) is None

    def test_stamps_every_repair_with_the_one_correlation_id_of_the_run(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        reconcile(config_path, "--apply", environment=environment)

        published = memory.log.published
        assert [envelope.correlation_id for envelope in published] == [
            "cli-1",
            "cli-1",
        ]

    def test_reports_the_outcome_of_each_item_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, "--apply", "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": True,
            "applied": True,
            "lines": [
                f"{EU_LINE} -> registered",
                f"{US_LINE} -> registered",
                "2 items: registered=2",
            ],
            "items": [
                {**EU_ITEM, "outcome": "registered"},
                {**US_ITEM, "outcome": "registered"},
            ],
        }

    def test_reports_a_plan_with_a_violation_as_not_ok_but_complete_in_json(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        put_stray_object(memory)

        run = reconcile(config_path, "--apply", "--json", environment=environment)

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": False,
            "applied": True,
            "lines": [
                f"{EU_LINE} -> registered",
                f"{US_LINE} -> registered",
                f"{STRAY_LINE} -> reported",
                "3 items: registered=2, reported=1",
            ],
            "items": [
                {**EU_ITEM, "outcome": "registered"},
                {**US_ITEM, "outcome": "registered"},
                {**STRAY_ITEM, "outcome": "reported"},
            ],
        }

    def test_accepts_the_flags_before_the_arguments(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "reconcile",
            "--apply",
            "--json",
            config_path,
            "--table",
            TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.report()["applied"] is True
        assert registered_among(memory, ("eu",), ("us",)) == {("eu",), ("us",)}


class TestReconcileScope:
    def test_reconciles_only_the_lookback_of_the_table_by_default(
        self,
        daily_memory: InMemoryPorts,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
    ) -> None:
        run = reconcile(daily_config_path, "--apply", environment=daily_environment)

        assert run.stdout_lines == [
            f"{DAY_28_LINE} -> registered",
            "1 items: registered=1",
        ]
        assert registered_among(daily_memory, DAY_20, DAY_28) == {DAY_28}

    def test_reconciles_every_partition_with_scope_all(
        self,
        daily_memory: InMemoryPorts,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
    ) -> None:
        run = reconcile(
            daily_config_path,
            "--scope",
            "all",
            "--apply",
            environment=daily_environment,
        )

        assert run.stdout_lines == [
            f"{DAY_20_LINE} -> registered",
            f"{DAY_28_LINE} -> registered",
            "2 items: registered=2",
        ]
        assert registered_among(daily_memory, DAY_20, DAY_28) == {DAY_20, DAY_28}

    @pytest.mark.parametrize(
        ("since", "expected_days"),
        [
            pytest.param("2026-10-21T01:00:00+02:00", {DAY_20, DAY_28}, id="ahead"),
            pytest.param("2026-10-21T01:00:00+00:00", {DAY_28}, id="utc"),
        ],
    )
    def test_reconciles_from_an_instant_with_a_timezone(
        self,
        daily_memory: InMemoryPorts,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
        since: str,
        expected_days: set[PartitionValues],
    ) -> None:
        run = reconcile(
            daily_config_path,
            "--since",
            since,
            "--apply",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert registered_among(daily_memory, DAY_20, DAY_28) == expected_days

    def test_refuses_an_instant_without_a_timezone_before_applying_anything(
        self,
        daily_memory: InMemoryPorts,
        daily_environment: MemoryCliEnvironment,
        daily_config_path: str,
    ) -> None:
        run = reconcile(
            daily_config_path,
            "--since",
            "2026-10-20T00:00:00",
            "--apply",
            environment=daily_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio reconcile: ")
        assert "timezone" in run.stderr
        assert registered_among(daily_memory, DAY_20, DAY_28) == set()

    def test_rejects_an_instant_together_with_scope_all(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(
            config_path,
            "--since",
            "2026-10-20T00:00:00Z",
            "--scope",
            "all",
            environment=environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "not allowed with" in run.stderr

    def test_reports_an_instant_without_a_timezone_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(
            config_path,
            "--since",
            "2026-10-20T00:00:00",
            "--json",
            environment=environment,
        )

        assert run.exit_code == 1
        assert set(run.report()) == {"schemaVersion", "command", "ok", "error"}
        assert run.report()["command"] == "reconcile"
        assert run.reported_error()["type"] == "ReconcileError"


class TestReconcileTable:
    @pytest.mark.parametrize("table", ["inventory", "example_db.inventory.extra", ""])
    def test_rejects_a_malformed_table(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = run_cli(
            "reconcile", config_path, "--table", table, environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr

    def test_refuses_a_table_that_is_not_configured_before_applying_anything(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "reconcile",
            config_path,
            "--table",
            UNKNOWN_TABLE_ARGUMENT,
            "--apply",
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio reconcile: table {UNKNOWN_TABLE_ARGUMENT} is not configured\n"
        )
        assert registered_among(memory, ("eu",), ("us",)) == set()

    def test_reports_an_unknown_table_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "reconcile",
            config_path,
            "--table",
            UNKNOWN_TABLE_ARGUMENT,
            "--json",
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report()["ok"] is False
        assert run.reported_error()["message"] == (
            f"table {UNKNOWN_TABLE_ARGUMENT} is not configured"
        )


class TestReconcileResources:
    def test_resolves_each_resource_from_its_own_flag_or_variable(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile(
            config_path,
            "--state-table",
            FLAG_STATE_TABLE,
            "--archive",
            FLAG_ARCHIVE_URI,
            environment=environment,
        )

        assert run.exit_code == 0
        assert environment.resources_seen == [
            CliResources(
                FLAG_STATE_TABLE, OBJECTS_TABLE, S3Location.parse(FLAG_ARCHIVE_URI)
            )
        ]

    def test_resolves_the_resources_from_the_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        reconcile(config_path, "--apply", environment=environment)

        assert environment.resources_seen == [
            CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    def test_lists_every_missing_resource_before_applying_anything(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile(config_path, "--apply", environment=memory_environment(memory))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio reconcile: {resource_problems()}\n"
        assert registered_among(memory, ("eu",), ("us",)) == set()


class TestReconcileFailures:
    @pytest.fixture
    def repair_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(
            repair: PartitionRepair, item: ReconcileItem, correlation_id: str
        ) -> RepairOutcome:
            raise RepairError(f"no contract for table {item.table.qualified_name}")

        monkeypatch.setattr(PartitionRepair, "apply", refuse)

    @pytest.mark.usefixtures("repair_refused")
    def test_refuses_a_repair_that_is_not_possible(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            "crawlio reconcile: no contract for table example_db.inventory\n"
        )

    @pytest.mark.usefixtures("repair_refused")
    def test_reports_a_refused_repair_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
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

    def test_lets_a_failed_delivery_propagate(
        self, memory: InMemoryPorts, tmp_path: Path
    ) -> None:
        config = str(write_config(tmp_path, config_document(sinks=[event_bus_sink()])))
        environment = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)

        with pytest.raises(DeliveryFailed):
            reconcile(config, "--apply", environment=environment)

    def test_reports_a_transient_port_failure_as_a_retry(
        self, config_path: str
    ) -> None:
        memory = new_memory_ports()
        memory.catalog = ThrottledPartitionWrites()
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory)

        run = reconcile(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout_lines == [f"{US_LINE} -> retry", "1 items: retry=1"]
        assert registered_among(memory, ("us",)) == set()
