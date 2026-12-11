from collections.abc import Mapping
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import pytest
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairError,
    RepairOutcome,
)
from crawlio.cli import main
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.cli.run_correlation import UNUSED_DRY_RUN_CORRELATION_ID
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.identity import ObjectKey
from crawlio.domain.reconcile_plan import ReconcileItem
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.ports.errors import OperatorActionRequired, TransientError

from ..handlers.runtime_fixtures import (
    BUCKET,
    CUSTOMERS,
    DATABASE,
    INVENTORY,
    INVENTORY_SCHEMA,
    RATES,
    config_document,
    contract_named,
    inventory_parquet,
    log_sink,
    new_memory_ports,
    parse_config,
    put_daily_inventory_object,
    table_entry,
)
from .cli_fixtures import (
    DAY_20_LINE,
    DAY_28_LINE,
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    CliRun,
    FailingEnvironment,
    daily_inventory_document,
    put_stray_object,
    resourced_environment,
    run_cli,
    write_config,
)

TABLE_ORDER = (RATES, CUSTOMERS, INVENTORY)
REGION_ORDER = ("eu", "jp", "us")
RATES_ARGUMENT = f"{DATABASE}.{RATES}"

type RepairKey = tuple[str, PartitionValues]
type RepairAttempt = tuple[RepairKey, str]


@dataclass(frozen=True, slots=True)
class ReconcileScenario:
    config_path: str
    memory: InMemoryPorts

    def run(
        self, *options: str, environment: MemoryCliEnvironment | None = None
    ) -> CliRun:
        return run_cli(
            "reconcile",
            self.config_path,
            "--scope=all",
            *options,
            environment=environment or resourced_environment(self.memory),
        )


class CorrelationRecordingEnvironment(MemoryCliEnvironment):
    def __init__(self, memory: InMemoryPorts) -> None:
        super().__init__(memory, RESOURCE_ENVIRONMENT)
        self.drawn_ids: list[str] = []

    def correlation_id(self) -> str:
        correlation_id = super().correlation_id()
        self.drawn_ids.append(correlation_id)

        return correlation_id


class PartitionThrottled(TransientError):
    pass


def seed_scenario(
    directory: Path, regions: Mapping[str, tuple[str, ...]]
) -> ReconcileScenario:
    document = config_document(
        tables=[table_entry(name) for name in regions], sinks=[log_sink()]
    )
    config = parse_config(document)
    memory = new_memory_ports()
    parquet = inventory_parquet()
    for name, table_regions in regions.items():
        contract = contract_named(config, name)
        memory.catalog.create_table(
            StorageFormats().new_table(contract, INVENTORY_SCHEMA)
        )
        for region in table_regions:
            key = ObjectKey(BUCKET, f"lake/{name}/region={region}/part-0.parquet")
            memory.objects.put(key, parquet)

    return ReconcileScenario(str(write_config(directory, document)), memory)


@pytest.fixture
def scenario(tmp_path: Path) -> ReconcileScenario:
    return seed_scenario(tmp_path, {name: ("us", "eu", "jp") for name in TABLE_ORDER})


def intercept_repairs(
    monkeypatch: pytest.MonkeyPatch, failures: Mapping[RepairKey, Exception]
) -> list[RepairAttempt]:
    original = PartitionRepair.apply
    attempts: list[RepairAttempt] = []

    def apply(
        repair: PartitionRepair, item: ReconcileItem, correlation_id: str
    ) -> RepairOutcome:
        key = (item.table.name, item.values)
        attempts.append((key, correlation_id))
        if key in failures:
            raise failures[key]

        return original(repair, item, correlation_id)

    monkeypatch.setattr(PartitionRepair, "apply", apply)

    return attempts


def reported_items(report: Mapping[str, object]) -> list[dict[str, object]]:
    items = report["items"]
    assert isinstance(items, list)
    assert all(isinstance(item, dict) for item in items)

    return items


def refusal_document(name: str, error: Exception) -> dict[str, object]:
    return {
        "database": DATABASE,
        "table": name,
        "error": {"type": type(error).__name__, "message": str(error)},
    }


def table_lines(lines: list[str], name: str) -> list[str]:
    start = lines.index(f"table {DATABASE}.{name}") + 1
    end = next(
        (
            index
            for index in range(start, len(lines))
            if lines[index].startswith("table ")
        ),
        len(lines),
    )

    return lines[start:end]


class TestScopeArguments:
    @pytest.mark.parametrize(
        "scope_before_config", [True, False], ids=["before", "after"]
    )
    @pytest.mark.parametrize("command", ["plan", "reconcile"])
    def test_accepts_scope_equals_all_on_either_side_of_config(
        self, tmp_path: Path, command: str, scope_before_config: bool
    ) -> None:
        config_path = str(write_config(tmp_path, daily_inventory_document(24)))
        memory = new_memory_ports()
        for day in ("28", "20"):
            put_daily_inventory_object(memory, "2026", "10", day)
        selection = ("--table", TABLE_ARGUMENT) if command == "plan" else ()
        flags = ("--json", "--scope=all", *selection)
        arguments = (
            (*flags, config_path) if scope_before_config else (config_path, *flags)
        )

        run = run_cli(command, *arguments, environment=resourced_environment(memory))

        assert run.exit_code == 0
        report = run.report()
        assert report["applied"] is False
        assert [item["values"] for item in reported_items(report)] == [
            ["2026", "10", "20"],
            ["2026", "10", "28"],
        ]
        if command == "plan":
            assert report["lines"] == [DAY_20_LINE, DAY_28_LINE, "2 items: register=2"]
        else:
            assert report["lines"] == [
                f"table {TABLE_ARGUMENT}",
                f"{DAY_20_LINE} -> dry_run",
                f"{DAY_28_LINE} -> dry_run",
                "2 items: dry_run=2",
            ]
            assert report["refusedTables"] == []

    @pytest.mark.parametrize(
        ("options", "reported_flag"),
        [
            pytest.param(("--scope=ALL",), "--scope", id="uppercase"),
            pytest.param(("--scope=",), "--scope", id="empty"),
            pytest.param(("--scope",), "--scope", id="missing-value"),
            pytest.param(("--scop=all",), "--scop=all", id="abbreviated"),
            pytest.param(
                ("--since=2026-10-28T00:00:00Z", "--scope=all"),
                "--scope",
                id="equals-conflict",
            ),
        ],
    )
    def test_rejects_bad_scope_before_loading_config(
        self, options: tuple[str, ...], reported_flag: str
    ) -> None:
        environment = FailingEnvironment(AssertionError("config must not be read"))

        run = run_cli(
            "reconcile", "--json", "example.json", *options, environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert reported_flag in run.stderr

    def test_scope_all_does_not_make_table_optional_for_plan(self) -> None:
        environment = FailingEnvironment(AssertionError("config must not be read"))

        run = run_cli("plan", "example.json", "--scope=all", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "--table" in run.stderr


class TestExplicitTableSelection:
    def test_keeps_an_empty_named_table_in_single_table_mode(
        self, tmp_path: Path
    ) -> None:
        scenario = seed_scenario(tmp_path, {INVENTORY: ("us",), RATES: ()})
        environment = CorrelationRecordingEnvironment(scenario.memory)

        run = scenario.run(
            "--table", RATES_ARGUMENT, "--apply", "--json", environment=environment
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
        assert environment.drawn_ids == []


class TestTableRefusalReports:
    @pytest.mark.parametrize(
        "refused",
        [(RATES,), (INVENTORY,), TABLE_ORDER],
        ids=["first-table", "last-table", "all-tables"],
    )
    def test_keeps_partial_repairs_and_orders_both_json_lists_by_config(
        self,
        scenario: ReconcileScenario,
        monkeypatch: pytest.MonkeyPatch,
        refused: tuple[str, ...],
    ) -> None:
        errors = {name: RepairError(f"cannot repair {name}") for name in refused}
        attempts = intercept_repairs(
            monkeypatch, {(name, ("jp",)): error for name, error in errors.items()}
        )

        run = scenario.run("--apply", "--json")

        assert run.exit_code == 1
        assert len(run.stdout_lines) == 1
        assert run.stderr == ""
        report = run.report()
        assert report["ok"] is False
        assert report["applied"] is True
        assert report["refusedTables"] == [
            refusal_document(name, errors[name])
            for name in TABLE_ORDER
            if name in errors
        ]
        assert [
            (item["database"], item["table"], item["values"], item["outcome"])
            for item in reported_items(report)
        ] == [
            (DATABASE, name, [region], "registered")
            for name in TABLE_ORDER
            for region in (("eu",) if name in refused else REGION_ORDER)
        ]
        assert not any(
            name in refused and values == ("us",) for (name, values), _ in attempts
        )

    @pytest.mark.parametrize(
        ("region", "expected_lines"),
        [
            pytest.param("eu", ["0 items"], id="before-any-repair"),
            pytest.param(
                "jp",
                [
                    f"register eu s3://{BUCKET}/lake/rates/region=eu/ -> registered",
                    "1 items: registered=1",
                ],
                id="after-partial-repair",
            ),
        ],
    )
    def test_includes_a_count_line_in_addition_to_the_table_refusal(
        self,
        scenario: ReconcileScenario,
        monkeypatch: pytest.MonkeyPatch,
        region: str,
        expected_lines: list[str],
    ) -> None:
        refusal = RepairError("cannot repair rates")
        intercept_repairs(monkeypatch, {(RATES, (region,)): refusal})

        run = scenario.run("--apply")

        assert run.exit_code == 1
        section = table_lines(run.stdout_lines, RATES)
        refusal_line = f"refused: RepairError: {refusal}"
        assert refusal_line in section
        assert [line for line in section if line != refusal_line] == expected_lines


class TestItemRetries:
    @pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
    def test_retries_in_multiple_tables_share_the_correct_run_correlation(
        self, scenario: ReconcileScenario, monkeypatch: pytest.MonkeyPatch, apply: bool
    ) -> None:
        environment = CorrelationRecordingEnvironment(scenario.memory)
        failures: Mapping[RepairKey, TransientError] = {
            (RATES, ("eu",)): TransientError("repair", "ThrottlingException"),
            (CUSTOMERS, ("us",)): TransientError("repair", "ServiceUnavailable"),
        }
        attempts = intercept_repairs(monkeypatch, failures)
        options = ("--apply", "--json") if apply else ("--json",)

        run = scenario.run(*options, environment=environment)

        assert run.exit_code == 1
        report = run.report()
        assert report["ok"] is False
        assert report["applied"] is apply
        assert report["refusedTables"] == []
        assert environment.drawn_ids == (["cli-1"] if apply else [])
        correlation_id = "cli-1" if apply else UNUSED_DRY_RUN_CORRELATION_ID
        assert attempts == [
            ((name, (region,)), correlation_id)
            for name in TABLE_ORDER
            for region in REGION_ORDER
        ]
        self.assert_retry_items(report, failures)
        if not apply:
            assert scenario.memory.log.published == ()

    def assert_retry_items(
        self, report: Mapping[str, object], failures: Mapping[RepairKey, Exception]
    ) -> None:
        retries = [
            item for item in reported_items(report) if item["outcome"] == "retry"
        ]
        assert [(item["table"], item["values"], item["error"]) for item in retries] == [
            (name, list(values), {"type": "TransientError", "message": str(error)})
            for (name, values), error in failures.items()
        ]

    @pytest.mark.parametrize(
        "selection",
        [(), ("--table", RATES_ARGUMENT)],
        ids=["every-table", "named-table"],
    )
    def test_propagates_a_transient_error_subclass_instead_of_reporting_retry(
        self,
        scenario: ReconcileScenario,
        monkeypatch: pytest.MonkeyPatch,
        selection: tuple[str, ...],
    ) -> None:
        error = PartitionThrottled("create_partitions", "ThrottlingException")
        intercept_repairs(monkeypatch, {(RATES, ("eu",)): error})

        with pytest.raises(PartitionThrottled) as raised:
            scenario.run("--apply", *selection)

        assert raised.value is error


class TestEveryTableExitStatus:
    @pytest.mark.parametrize("violation", [False, True], ids=["clean", "violation"])
    @pytest.mark.parametrize("retry", [False, True], ids=["no-retry", "retry"])
    @pytest.mark.parametrize("refusal", [False, True], ids=["no-refusal", "refusal"])
    def test_reports_any_violation_retry_or_refusal_as_unsuccessful(
        self,
        scenario: ReconcileScenario,
        monkeypatch: pytest.MonkeyPatch,
        violation: bool,
        retry: bool,
        refusal: bool,
    ) -> None:
        failures: dict[RepairKey, Exception] = {}
        if violation:
            put_stray_object(scenario.memory)
        if retry:
            failures[(RATES, ("eu",))] = TransientError("repair", "ThrottlingException")
        if refusal:
            failures[(CUSTOMERS, ("jp",))] = RepairError("cannot repair customers")
        intercept_repairs(monkeypatch, failures)

        run = scenario.run("--apply", "--json")

        has_problem = violation or retry or refusal
        assert run.exit_code == int(has_problem)
        report = run.report()
        assert report["ok"] is (not has_problem)
        assert report["applied"] is True
        assert bool(report["refusedTables"]) is refusal
        outcomes = [item["outcome"] for item in reported_items(report)]
        assert ("retry" in outcomes) is retry
        assert ("reported" in outcomes) is violation


class TestEveryTableAbort:
    @pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
    def test_operator_action_after_a_completed_table_aborts_without_a_report(
        self,
        scenario: ReconcileScenario,
        monkeypatch: pytest.MonkeyPatch,
        options: tuple[str, ...],
    ) -> None:
        error = OperatorActionRequired("create_partitions", "AccessDeniedException")
        attempts = intercept_repairs(monkeypatch, {(CUSTOMERS, ("jp",)): error})
        stdout, stderr = StringIO(), StringIO()
        argv = ["reconcile", scenario.config_path, "--scope=all", "--apply", *options]

        with pytest.raises(OperatorActionRequired) as raised:
            main(
                argv,
                environment=resourced_environment(scenario.memory),
                stdout=stdout,
                stderr=stderr,
            )

        assert raised.value is error
        assert stdout.getvalue() == stderr.getvalue() == ""
        assert [key for key, _correlation_id in attempts] == [
            *[(RATES, (region,)) for region in REGION_ORDER],
            (CUSTOMERS, ("eu",)),
            (CUSTOMERS, ("jp",)),
        ]
