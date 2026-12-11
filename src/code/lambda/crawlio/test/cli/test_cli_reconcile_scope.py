from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairError,
    RepairOutcome,
)
from crawlio.application.reconcile import ReconcileError
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.config.document import CrawlioConfig
from crawlio.domain.catalog import (
    CatalogPartition,
    CatalogTable,
    PartitionValues,
)
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.catalog import NotOwned
from crawlio.ports.errors import OperatorActionRequired, TransientError

from ..handlers.runtime_fixtures import (
    BUCKET,
    DATABASE,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    RATES,
    config_document,
    contract_named,
    create_inventory_table,
    inventory_parquet,
    log_sink,
    new_memory_ports,
    parse_config,
    put_daily_inventory_object,
    put_inventory_object,
    table_entry,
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
    ThrottledCatalog,
    put_stray_object,
    resourced_environment,
    run_cli,
    write_config,
)

RATES_REF = TableRef(DATABASE, RATES)
RATES_ARGUMENT = RATES_REF.qualified_name
FOREIGN_DEPLOYMENT = "other-deployment"
TABLE_HEADING_PREFIX = "table "
INVENTORY_HEADING = f"{TABLE_HEADING_PREFIX}{INVENTORY_REF.qualified_name}"
RATES_HEADING = f"{TABLE_HEADING_PREFIX}{RATES_ARGUMENT}"
RATES_US_LINE = f"register us s3://{BUCKET}/lake/rates/region=us/"
RATES_DAY_20_LINE = (
    f"register 2026/10/20 s3://{BUCKET}/lake/rates/year=2026/month=10/day=20/"
)
RATES_DAY_28_LINE = (
    f"register 2026/10/28 s3://{BUCKET}/lake/rates/year=2026/month=10/day=28/"
)
SINCE_INSTANT = "2026-10-20T00:00:00Z"
THROTTLED_MESSAGE = str(TransientError("create_partitions", "ThrottlingException"))
ONE_DAY_EACH = [
    INVENTORY_HEADING,
    f"{DAY_28_LINE} -> dry_run",
    "1 items: dry_run=1",
    RATES_HEADING,
    f"{RATES_DAY_28_LINE} -> dry_run",
    "1 items: dry_run=1",
]
TWO_DAYS_EACH = [
    INVENTORY_HEADING,
    f"{DAY_20_LINE} -> dry_run",
    f"{DAY_28_LINE} -> dry_run",
    "2 items: dry_run=2",
    RATES_HEADING,
    f"{RATES_DAY_20_LINE} -> dry_run",
    f"{RATES_DAY_28_LINE} -> dry_run",
    "2 items: dry_run=2",
]
COMMANDS = ["plan", "reconcile"]


def register_item(table: TableRef, region: str) -> dict[str, object]:
    return ReconcileItem(
        table,
        (region,),
        ReconcileAction.REGISTER,
        S3Location(BUCKET, f"lake/{table.name}/region={region}/"),
        True,
    ).to_dict()


def not_owned(table: TableRef) -> NotOwned:
    return NotOwned(table, FOREIGN_DEPLOYMENT, DEPLOYMENT)


def refusal_line(error: Exception) -> str:
    return f"refused: {type(error).__name__}: {error}"


def two_table_document(*names: str) -> dict[str, object]:
    entries = [table_entry(name) for name in names]

    return config_document(tables=entries, sinks=[log_sink()])


def daily_document(lookback_hours: int) -> dict[str, object]:
    settings: dict[str, object] = {
        "partitionKeys": [
            {"name": "year", "segment": "year={value}"},
            {"name": "month", "segment": "month={value}"},
            {"name": "day", "segment": "day={value}"},
        ],
        "reconcile": {"lookbackHours": lookback_hours},
    }
    entries = [table_entry(INVENTORY, **settings), table_entry(RATES, **settings)]

    return config_document(tables=entries, sinks=[log_sink()])


def create_table_named(memory: InMemoryPorts, config: CrawlioConfig, name: str) -> None:
    contract = contract_named(config, name)
    memory.catalog.create_table(StorageFormats().new_table(contract, INVENTORY_SCHEMA))


def seeded_memory(
    config: CrawlioConfig, catalog: InMemoryCatalog | None = None
) -> InMemoryPorts:
    memory = new_memory_ports()
    if catalog is not None:
        memory.catalog = catalog
    create_inventory_table(memory, config)
    create_table_named(memory, config, RATES)

    return memory


def put_rates_object(memory: InMemoryPorts, region: str) -> None:
    key = ObjectKey(BUCKET, f"lake/rates/region={region}/part-0.parquet")
    memory.objects.put(key, inventory_parquet())


def put_daily_rates_object(memory: InMemoryPorts, day: str) -> None:
    prefix = f"lake/rates/year=2026/month=10/day={day}"
    memory.objects.put(
        ObjectKey(BUCKET, f"{prefix}/part-0.parquet"), inventory_parquet()
    )


def two_table_memory(
    catalog: InMemoryCatalog | None = None,
    inventory_regions: Sequence[str] = ("eu", "us"),
    rates_regions: Sequence[str] = ("us",),
) -> InMemoryPorts:
    memory = seeded_memory(parse_config(two_table_document(INVENTORY, RATES)), catalog)
    for region in inventory_regions:
        put_inventory_object(memory, region=region)
    for region in rates_regions:
        put_rates_object(memory, region)

    return memory


def registered_among(
    memory: InMemoryPorts, table: TableRef, *candidates: PartitionValues
) -> set[PartitionValues]:
    catalog_table = memory.catalog.get_table(table)
    assert catalog_table is not None

    return set(memory.catalog.get_partitions(catalog_table, list(candidates)))


def reported_items(run: CliRun) -> list[dict[str, object]]:
    items = run.report()["items"]
    assert isinstance(items, list)
    assert all(isinstance(item, dict) for item in items)

    return items


def reported_outcomes(run: CliRun) -> list[tuple[object, object]]:
    return [(item["table"], item["outcome"]) for item in reported_items(run)]


def section_of(lines: Sequence[str], heading: str) -> list[str]:
    section: list[str] = []
    for line in lines[lines.index(heading) + 1 :]:
        if line.startswith(TABLE_HEADING_PREFIX):
            break
        section.append(line)

    return section


def reconcile_every_table(
    config: str, *options: str, environment: MemoryCliEnvironment | None = None
) -> CliRun:
    return run_cli("reconcile", config, *options, environment=environment)


def reconcile_table(
    config: str,
    table: str,
    *options: str,
    environment: MemoryCliEnvironment | None = None,
) -> CliRun:
    return run_cli(
        "reconcile", config, "--table", table, *options, environment=environment
    )


def command_on_inventory(
    command: str,
    config: str,
    *options: str,
    environment: MemoryCliEnvironment | None = None,
) -> CliRun:
    return run_cli(
        command, config, "--table", TABLE_ARGUMENT, *options, environment=environment
    )


class CountingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts, environment: Mapping[str, str]) -> None:
        super().__init__(ports, environment)
        self.config_reads = 0
        self.port_builds = 0
        self.correlation_ids_drawn: list[str] = []

    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig:
        self.config_reads += 1

        return super().read_config(location)

    def full_ports(self, resources: CliResources) -> RuntimePorts:
        self.port_builds += 1

        return super().full_ports(resources)

    def correlation_id(self) -> str:
        drawn = super().correlation_id()
        self.correlation_ids_drawn.append(drawn)

        return drawn


class CatalogThrottlingOnce(InMemoryCatalog):
    def __init__(self, table: TableRef, values: PartitionValues) -> None:
        super().__init__()
        self._table = table
        self._values = values
        self._is_armed = True

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        if self._is_armed and self._is_targeted(table, partitions):
            self._is_armed = False
            raise TransientError("create_partitions", "ThrottlingException")
        super().create_partitions(table, partitions)

    def _is_targeted(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> bool:
        return table.ref == self._table and any(
            partition.values == self._values for partition in partitions
        )


class FailingLookupCatalog(InMemoryCatalog):
    def __init__(self, failures: Mapping[TableRef, Exception]) -> None:
        super().__init__()
        self._failures = failures

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        if ref in self._failures:
            raise self._failures[ref]

        return super().get_table(ref)


class ScriptedRepairs:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        verdicts: Mapping[tuple[TableRef, PartitionValues], Exception | RepairOutcome],
    ) -> None:
        original = PartitionRepair.apply

        def apply(
            repair: PartitionRepair, item: ReconcileItem, correlation_id: str
        ) -> RepairOutcome:
            verdict = verdicts.get((item.table, item.values))
            if isinstance(verdict, Exception):
                raise verdict
            if verdict is None:
                return original(repair, item, correlation_id)

            return verdict

        monkeypatch.setattr(PartitionRepair, "apply", apply)


@pytest.fixture
def memory() -> InMemoryPorts:
    return two_table_memory()


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))


@pytest.fixture
def daily_memory() -> InMemoryPorts:
    memory = seeded_memory(parse_config(daily_document(24)))
    for day in ("28", "20"):
        put_daily_inventory_object(memory, "2026", "10", day)
        put_daily_rates_object(memory, day)

    return memory


@pytest.fixture
def daily_environment(daily_memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(daily_memory)


def daily_config_path(directory: Path, lookback_hours: int = 24) -> str:
    return str(write_config(directory, daily_document(lookback_hours)))


class TestScopeChoice:
    @pytest.mark.parametrize(
        ("command", "expected_lines"),
        [
            pytest.param("plan", [DAY_28_LINE, "1 items: register=1"], id="plan"),
            pytest.param(
                "reconcile",
                [f"{DAY_28_LINE} -> dry_run", "1 items: dry_run=1"],
                id="reconcile",
            ),
        ],
    )
    def test_uses_the_lookback_of_the_table_with_scope_recent(
        self,
        daily_environment: MemoryCliEnvironment,
        tmp_path: Path,
        command: str,
        expected_lines: list[str],
    ) -> None:
        run = command_on_inventory(
            command,
            daily_config_path(tmp_path),
            "--scope",
            "recent",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == expected_lines

    def test_widens_scope_recent_with_the_lookback_of_the_table(
        self, daily_environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        run = command_on_inventory(
            "plan",
            daily_config_path(tmp_path, lookback_hours=240),
            "--scope",
            "recent",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            DAY_20_LINE,
            DAY_28_LINE,
            "2 items: register=2",
        ]

    def test_reconciles_only_the_lookback_with_scope_recent(
        self,
        daily_memory: InMemoryPorts,
        daily_environment: MemoryCliEnvironment,
        tmp_path: Path,
    ) -> None:
        run = command_on_inventory(
            "reconcile",
            daily_config_path(tmp_path),
            "--scope",
            "recent",
            "--apply",
            environment=daily_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{DAY_28_LINE} -> registered",
            "1 items: registered=1",
        ]
        assert registered_among(
            daily_memory, INVENTORY_REF, ("2026", "10", "20"), ("2026", "10", "28")
        ) == {("2026", "10", "28")}


class TestScopeUsageErrors:
    @pytest.mark.parametrize("command", COMMANDS)
    @pytest.mark.parametrize(
        "options",
        [
            ("--since", SINCE_INSTANT, "--scope", "recent"),
            ("--scope", "recent", "--since", SINCE_INSTANT),
        ],
        ids=["since-then-scope", "scope-then-since"],
    )
    def test_rejects_scope_recent_together_with_an_instant(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        command: str,
        options: tuple[str, ...],
    ) -> None:
        run = command_on_inventory(
            command, config_path, *options, environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "not allowed with" in run.stderr

    @pytest.mark.parametrize("command", COMMANDS)
    def test_no_longer_knows_the_all_flag(
        self, environment: MemoryCliEnvironment, config_path: str, command: str
    ) -> None:
        run = command_on_inventory(
            command, config_path, "--all", environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "--all" in run.stderr

    @pytest.mark.parametrize("command", COMMANDS)
    @pytest.mark.parametrize("scope", ["everything", "ALL", "Recent", ""])
    def test_rejects_an_unknown_scope(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        command: str,
        scope: str,
    ) -> None:
        run = command_on_inventory(
            command, config_path, "--scope", scope, environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "invalid choice" in run.stderr


class TestEveryTable:
    def test_reports_each_table_under_its_own_heading_in_a_dry_run(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile_every_table(config_path, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            INVENTORY_HEADING,
            f"{EU_LINE} -> dry_run",
            f"{US_LINE} -> dry_run",
            "2 items: dry_run=2",
            RATES_HEADING,
            f"{RATES_US_LINE} -> dry_run",
            "1 items: dry_run=1",
        ]
        assert run.stderr == ""

    def test_repairs_the_partitions_of_every_table_with_apply(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = reconcile_every_table(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            INVENTORY_HEADING,
            f"{EU_LINE} -> registered",
            f"{US_LINE} -> registered",
            "2 items: registered=2",
            RATES_HEADING,
            f"{RATES_US_LINE} -> registered",
            "1 items: registered=1",
        ]
        assert registered_among(memory, INVENTORY_REF, ("eu",), ("us",)) == {
            ("eu",),
            ("us",),
        }
        assert registered_among(memory, RATES_REF, ("us",)) == {("us",)}

    def test_follows_the_order_of_the_tables_in_the_config(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        config = write_config(tmp_path, two_table_document(RATES, INVENTORY))

        run = reconcile_every_table(str(config), environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines[0] == RATES_HEADING
        assert INVENTORY_HEADING in run.stdout_lines[1:]

    def test_counts_a_table_with_nothing_to_repair_as_an_empty_table(
        self, tmp_path: Path
    ) -> None:
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))
        memory = two_table_memory(rates_regions=())

        run = reconcile_every_table(
            config, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert section_of(run.stdout_lines, RATES_HEADING) == ["0 items"]

    def test_reports_every_item_of_every_table_in_one_flat_list_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile_every_table(
            config_path, "--apply", "--json", environment=environment
        )

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "reconcile",
            "ok": True,
            "applied": True,
            "lines": [
                INVENTORY_HEADING,
                f"{EU_LINE} -> registered",
                f"{US_LINE} -> registered",
                "2 items: registered=2",
                RATES_HEADING,
                f"{RATES_US_LINE} -> registered",
                "1 items: registered=1",
            ],
            "items": [
                {**register_item(INVENTORY_REF, "eu"), "outcome": "registered"},
                {**register_item(INVENTORY_REF, "us"), "outcome": "registered"},
                {**register_item(RATES_REF, "us"), "outcome": "registered"},
            ],
            "refusedTables": [],
        }

    def test_exits_with_one_for_a_violation_and_still_reconciles_every_table(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        put_stray_object(memory)

        run = reconcile_every_table(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert section_of(run.stdout_lines, INVENTORY_HEADING) == [
            f"{EU_LINE} -> registered",
            f"{US_LINE} -> registered",
            f"{STRAY_LINE} -> reported",
            "3 items: registered=2, reported=1",
        ]
        assert section_of(run.stdout_lines, RATES_HEADING) == [
            f"{RATES_US_LINE} -> registered",
            "1 items: registered=1",
        ]

    def test_reports_a_violation_as_not_ok_without_refusing_a_table_in_json(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        put_stray_object(memory)

        run = reconcile_every_table(
            config_path, "--apply", "--json", environment=environment
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.report()["refusedTables"] == []
        assert len(reported_items(run)) == 4

    def test_reads_the_config_once_and_builds_the_ports_once(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile_every_table(config_path, "--apply", environment=counting)

        assert run.exit_code == 0
        assert counting.config_reads == 1
        assert counting.port_builds == 1


class TestEveryTableScope:
    @pytest.mark.parametrize(
        ("options", "expected_lines"),
        [
            pytest.param((), ONE_DAY_EACH, id="default"),
            pytest.param(("--scope", "recent"), ONE_DAY_EACH, id="recent"),
            pytest.param(("--scope", "all"), TWO_DAYS_EACH, id="all"),
            pytest.param(
                ("--since", "2026-10-21T01:00:00+00:00"), ONE_DAY_EACH, id="since-late"
            ),
            pytest.param(("--since", SINCE_INSTANT), TWO_DAYS_EACH, id="since-early"),
        ],
    )
    def test_applies_the_scope_to_every_table(
        self,
        daily_environment: MemoryCliEnvironment,
        tmp_path: Path,
        options: tuple[str, ...],
        expected_lines: list[str],
    ) -> None:
        run = reconcile_every_table(
            daily_config_path(tmp_path), *options, environment=daily_environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == expected_lines


class TestRefusedTables:
    @pytest.mark.parametrize(
        "refusal",
        [
            not_owned(INVENTORY_REF),
            RepairError("no contract for table example_db.inventory"),
            ReconcileError("scope is not possible"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_stops_a_table_refused_while_repairing_and_continues_with_the_next(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
        refusal: Exception,
    ) -> None:
        ScriptedRepairs(monkeypatch, {(INVENTORY_REF, ("us",)): refusal})

        run = reconcile_every_table(config_path, "--apply", environment=environment)

        inventory_section = section_of(run.stdout_lines, INVENTORY_HEADING)
        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout_lines[0] == INVENTORY_HEADING
        assert inventory_section.index(
            f"{EU_LINE} -> registered"
        ) < inventory_section.index(refusal_line(refusal))
        assert [line for line in inventory_section if US_LINE in line] == []
        assert section_of(run.stdout_lines, RATES_HEADING) == [
            f"{RATES_US_LINE} -> registered",
            "1 items: registered=1",
        ]
        assert registered_among(memory, INVENTORY_REF, ("eu",), ("us",)) == {("eu",)}
        assert registered_among(memory, RATES_REF, ("us",)) == {("us",)}

    def test_lists_the_refused_table_and_keeps_its_repaired_items_in_json(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refusal = not_owned(INVENTORY_REF)
        ScriptedRepairs(monkeypatch, {(INVENTORY_REF, ("us",)): refusal})

        run = reconcile_every_table(
            config_path, "--apply", "--json", environment=environment
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.report()["applied"] is True
        assert reported_outcomes(run) == [
            (INVENTORY, "registered"),
            (RATES, "registered"),
        ]
        assert run.report()["refusedTables"] == [
            {
                "database": DATABASE,
                "table": INVENTORY,
                "error": {"type": "NotOwned", "message": str(refusal)},
            }
        ]

    def test_stops_a_table_refused_while_planning_and_continues_in_a_dry_run(
        self, tmp_path: Path
    ) -> None:
        refusal = not_owned(RATES_REF)
        memory = two_table_memory(FailingLookupCatalog({RATES_REF: refusal}))
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))

        run = reconcile_every_table(config, environment=resourced_environment(memory))

        assert run.exit_code == 1
        rates_section = section_of(run.stdout_lines, RATES_HEADING)
        assert section_of(run.stdout_lines, INVENTORY_HEADING) == [
            f"{EU_LINE} -> dry_run",
            f"{US_LINE} -> dry_run",
            "2 items: dry_run=2",
        ]
        assert refusal_line(refusal) in rates_section
        assert [line for line in rates_section if "->" in line] == []

    def test_lists_every_table_refused_while_planning_in_config_order(
        self, tmp_path: Path
    ) -> None:
        failures = {ref: not_owned(ref) for ref in (INVENTORY_REF, RATES_REF)}
        memory = two_table_memory(FailingLookupCatalog(failures))
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))

        run = reconcile_every_table(
            config, "--apply", "--json", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert reported_items(run) == []
        assert run.report()["refusedTables"] == [
            {
                "database": DATABASE,
                "table": table,
                "error": {"type": "NotOwned", "message": str(failures[ref])},
            }
            for table, ref in ((INVENTORY, INVENTORY_REF), (RATES, RATES_REF))
        ]

    def test_lets_operator_action_required_abort_the_run_while_repairing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        denied = OperatorActionRequired("create_partitions", "AccessDeniedException")
        ScriptedRepairs(monkeypatch, {(INVENTORY_REF, ("us",)): denied})

        with pytest.raises(OperatorActionRequired):
            reconcile_every_table(config_path, "--apply", environment=environment)

        assert registered_among(memory, RATES_REF, ("us",)) == set()

    def test_lets_operator_action_required_abort_the_run_while_planning(
        self, tmp_path: Path
    ) -> None:
        denied = OperatorActionRequired("get_table", "AccessDeniedException")
        memory = two_table_memory(FailingLookupCatalog({RATES_REF: denied}))
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))

        with pytest.raises(OperatorActionRequired):
            reconcile_every_table(config, environment=resourced_environment(memory))

    def test_refuses_the_whole_run_when_the_named_table_is_refused_while_repairing(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refusal = not_owned(RATES_REF)
        ScriptedRepairs(monkeypatch, {(RATES_REF, ("us",)): refusal})

        run = reconcile_table(
            config_path, RATES_ARGUMENT, "--apply", environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio reconcile: {refusal}\n"

    def test_refuses_the_whole_run_when_the_named_table_is_refused_while_planning(
        self, tmp_path: Path
    ) -> None:
        refusal = not_owned(RATES_REF)
        memory = two_table_memory(FailingLookupCatalog({RATES_REF: refusal}))
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))

        run = reconcile_table(
            config, RATES_ARGUMENT, environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio reconcile: {refusal}\n"


class TestTransientRepairs:
    @pytest.fixture
    def throttled_memory(self) -> InMemoryPorts:
        return two_table_memory(CatalogThrottlingOnce(INVENTORY_REF, ("eu",)))

    def test_reports_an_item_that_failed_transiently_as_retry_and_repairs_the_rest(
        self, throttled_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile_table(
            config_path,
            TABLE_ARGUMENT,
            "--apply",
            environment=resourced_environment(throttled_memory),
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout_lines == [
            f"{EU_LINE} -> retry",
            f"{US_LINE} -> registered",
            "2 items: registered=1, retry=1",
        ]
        assert registered_among(throttled_memory, INVENTORY_REF, ("eu",), ("us",)) == {
            ("us",)
        }

    def test_reports_the_retry_and_its_error_in_json(
        self, throttled_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile_table(
            config_path,
            TABLE_ARGUMENT,
            "--apply",
            "--json",
            environment=resourced_environment(throttled_memory),
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.report()["applied"] is True
        assert reported_items(run) == [
            {
                **register_item(INVENTORY_REF, "eu"),
                "outcome": "retry",
                "error": {"type": "TransientError", "message": THROTTLED_MESSAGE},
            },
            {**register_item(INVENTORY_REF, "us"), "outcome": "registered"},
        ]

    def test_repairs_the_retried_item_when_rerun(
        self, throttled_memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = resourced_environment(throttled_memory)
        reconcile_table(config_path, TABLE_ARGUMENT, "--apply", environment=environment)

        run = reconcile_table(
            config_path, TABLE_ARGUMENT, "--apply", environment=environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [f"{EU_LINE} -> registered", "1 items: registered=1"]

    def test_counts_retry_after_every_outcome_label(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        put_inventory_object(memory, region="jp")
        ScriptedRepairs(
            monkeypatch,
            {
                (INVENTORY_REF, ("eu",)): TransientError(
                    "create_partitions", "ThrottlingException"
                ),
                (INVENTORY_REF, ("jp",)): RepairOutcome.SKIPPED,
            },
        )

        run = reconcile_table(
            config_path, TABLE_ARGUMENT, "--apply", environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout_lines[-1] == "3 items: registered=1, skipped=1, retry=1"

    def test_continues_with_the_next_table_after_a_retry(
        self, throttled_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile_every_table(
            config_path,
            "--apply",
            environment=resourced_environment(throttled_memory),
        )

        assert run.exit_code == 1
        assert run.stdout_lines == [
            INVENTORY_HEADING,
            f"{EU_LINE} -> retry",
            f"{US_LINE} -> registered",
            "2 items: registered=1, retry=1",
            RATES_HEADING,
            f"{RATES_US_LINE} -> registered",
            "1 items: registered=1",
        ]

    def test_reports_the_retry_in_the_flat_list_without_refusing_a_table(
        self, throttled_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = reconcile_every_table(
            config_path,
            "--apply",
            "--json",
            environment=resourced_environment(throttled_memory),
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.report()["refusedTables"] == []
        assert reported_outcomes(run) == [
            (INVENTORY, "retry"),
            (INVENTORY, "registered"),
            (RATES, "registered"),
        ]
        assert reported_items(run)[0]["error"] == {
            "type": "TransientError",
            "message": THROTTLED_MESSAGE,
        }

    @pytest.mark.parametrize(
        "options", [("--table", TABLE_ARGUMENT), ()], ids=["one-table", "every-table"]
    )
    def test_lets_a_transient_failure_while_planning_propagate(
        self, tmp_path: Path, options: tuple[str, ...]
    ) -> None:
        memory = two_table_memory(ThrottledCatalog())
        config = str(write_config(tmp_path, two_table_document(INVENTORY, RATES)))

        with pytest.raises(TransientError):
            run_cli(
                "reconcile",
                config,
                *options,
                environment=resourced_environment(memory),
            )


class TestOneCorrelationIdPerRun:
    def test_stamps_every_item_of_every_table_with_the_one_id_of_the_run(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        reconcile_every_table(config_path, "--apply", environment=environment)

        assert [envelope.correlation_id for envelope in memory.log.published] == [
            "cli-1",
            "cli-1",
            "cli-1",
        ]

    def test_draws_one_id_for_the_whole_run(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        reconcile_every_table(config_path, "--apply", environment=counting)

        assert counting.correlation_ids_drawn == ["cli-1"]

    def test_draws_a_new_id_for_each_run(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)
        reconcile_every_table(config_path, "--apply", environment=counting)
        put_inventory_object(memory, region="jp")

        reconcile_every_table(config_path, "--apply", environment=counting)

        assert counting.correlation_ids_drawn == ["cli-1", "cli-2"]
        assert [envelope.correlation_id for envelope in memory.log.published] == [
            "cli-1",
            "cli-1",
            "cli-1",
            "cli-2",
        ]

    def test_draws_no_id_for_a_dry_run(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile_every_table(config_path, environment=counting)

        assert run.exit_code == 0
        assert len(run.stdout_lines) == 7
        assert counting.correlation_ids_drawn == []

    def test_draws_no_id_when_no_item_needs_repair(self, config_path: str) -> None:
        memory = two_table_memory(inventory_regions=(), rates_regions=())
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile_every_table(config_path, "--apply", environment=counting)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            INVENTORY_HEADING,
            "0 items",
            RATES_HEADING,
            "0 items",
        ]
        assert counting.correlation_ids_drawn == []

    def test_draws_no_id_when_every_table_is_refused_while_planning(
        self, config_path: str
    ) -> None:
        failures = {ref: not_owned(ref) for ref in (INVENTORY_REF, RATES_REF)}
        memory = two_table_memory(FailingLookupCatalog(failures))
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile_every_table(config_path, "--apply", environment=counting)

        assert run.exit_code == 1
        assert counting.correlation_ids_drawn == []

    def test_keeps_the_one_id_when_an_earlier_item_has_to_retry(
        self, config_path: str
    ) -> None:
        memory = two_table_memory(CatalogThrottlingOnce(INVENTORY_REF, ("eu",)))
        counting = CountingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = reconcile_every_table(config_path, "--apply", environment=counting)

        assert run.exit_code == 1
        assert counting.correlation_ids_drawn == ["cli-1"]
        assert [envelope.correlation_id for envelope in memory.log.published] == [
            "cli-1",
            "cli-1",
        ]


class TestSingleTable:
    def test_reconciles_only_the_named_table_without_a_heading(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = reconcile_table(
            config_path, RATES_ARGUMENT, "--apply", environment=environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            f"{RATES_US_LINE} -> registered",
            "1 items: registered=1",
        ]
        assert registered_among(memory, INVENTORY_REF, ("eu",), ("us",)) == set()

    def test_reports_no_refused_tables_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = reconcile_table(
            config_path,
            RATES_ARGUMENT,
            "--apply",
            "--json",
            environment=environment,
        )

        assert run.exit_code == 0
        assert set(run.report()) == {
            "schemaVersion",
            "command",
            "ok",
            "applied",
            "lines",
            "items",
        }
