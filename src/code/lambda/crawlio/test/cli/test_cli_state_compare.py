from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.state_comparison import (
    ComparisonFinding,
    StateCatalogComparison,
    TableComparison,
)
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import CHANGE_ID_PARAMETER, OWNER_PARAMETER, CatalogTable
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.ports.errors import OperatorActionRequired, TransientError

from ..handlers.runtime_fixtures import (
    DATABASE,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    NOW,
    RATES,
    config_document,
    contract_named,
    inventory_key,
    new_memory_ports,
    parse_config,
    table_entry,
)
from .cli_fixtures import (
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    UNKNOWN_TABLE_ARGUMENT,
    CliRun,
    ResourceRecordingEnvironment,
    ThrottledCatalog,
    memory_environment,
    resource_problems,
    resourced_environment,
    run_cli,
    write_config,
)

CONFIG_DOCUMENT = config_document(tables=[table_entry(RATES), table_entry(INVENTORY)])
CONFIG = parse_config(CONFIG_DOCUMENT)
CONFIGURED_NAMES = (RATES, INVENTORY)
RATES_ARGUMENT = f"{DATABASE}.{RATES}"
OTHER_DATABASE_ARGUMENT = "example_db_archive.inventory"
CHANGE_ID = "change-1"
LATER_CHANGE_ID = "change-2"
FOREIGN_DEPLOYMENT = "other-prod"
SAMPLE_OBJECT = ObjectVersion(inventory_key(), 1, "etag-1")
BOTH_IN_SYNC = "2 tables: 2 in sync, 0 out of sync"
ONE_OUT_OF_SYNC = "2 tables: 1 in sync, 1 out of sync"
BOTH_OUT_OF_SYNC = "2 tables: 0 in sync, 2 out of sync"
ONE_TABLE_IN_SYNC = "1 tables: 1 in sync, 0 out of sync"
ONE_TABLE_OUT_OF_SYNC = "1 tables: 0 in sync, 1 out of sync"
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"

type InventorySetup = Callable[[ComparedLake], None]


def table_ref(name: str) -> TableRef:
    return TableRef(DATABASE, name)


@dataclass(frozen=True, slots=True)
class Observed:
    tables: tuple[CatalogTable | None, ...]
    changes: tuple[ChangeRecord, ...]
    remembered: tuple[Schema | None, ...]


class ComparedLake:
    def __init__(self) -> None:
        self.memory = new_memory_ports()

    @classmethod
    def with_inventory(cls, setup: InventorySetup) -> ComparedLake:
        lake = cls()
        lake.create_in_sync_table(RATES)
        setup(lake)

        return lake

    def create_table(
        self,
        name: str,
        *,
        stamp: str | None = CHANGE_ID,
        owner: str = DEPLOYMENT,
    ) -> None:
        contract = contract_named(CONFIG, name)
        new_table = StorageFormats().new_table(contract, INVENTORY_SCHEMA)
        parameters = {**new_table.parameters, OWNER_PARAMETER: owner}
        if stamp is not None:
            parameters[CHANGE_ID_PARAMETER] = stamp
        self.memory.catalog.create_table(replace(new_table, parameters=parameters))

    def remember_schema(self, name: str) -> None:
        self.memory.state.remember_schema(
            table_ref(name), INVENTORY_SCHEMA, SAMPLE_OBJECT, NOW
        )

    def record_change(self, name: str, change_id: str, status: ChangeStatus) -> None:
        self.memory.state.record_change(
            ChangeRecord(
                change_id,
                table_ref(name),
                status,
                (),
                INVENTORY_SCHEMA.fingerprint(),
                SAMPLE_OBJECT,
                None,
                NOW,
            )
        )

    def create_in_sync_table(self, name: str) -> None:
        self.create_table(name)
        self.remember_schema(name)
        self.record_change(name, CHANGE_ID, ChangeStatus.APPLIED)

    def comparison_of(self, name: str) -> TableComparison:
        service = StateCatalogComparison(
            OwnedCatalog(self.memory.catalog, DEPLOYMENT), self.memory.state
        )

        return service.compare(contract_named(CONFIG, name))

    def lines_of(self, *names: str) -> list[str]:
        return [line for name in names for line in self.comparison_of(name).lines()]

    def version_id_of(self, name: str) -> str | None:
        table = self.memory.catalog.get_table(table_ref(name))
        assert table is not None

        return table.version_id

    def observe(self) -> Observed:
        refs = [table_ref(name) for name in CONFIGURED_NAMES]
        fingerprint = INVENTORY_SCHEMA.fingerprint()

        return Observed(
            tuple(self.memory.catalog.get_table(ref) for ref in refs),
            tuple(change for ref in refs for change in self.memory.state.changes(ref)),
            tuple(
                self.memory.state.remembered_schema(ref, fingerprint) for ref in refs
            ),
        )


class CorrelationCountingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts) -> None:
        super().__init__(ports, RESOURCE_ENVIRONMENT)
        self.correlation_ids_drawn = 0

    def correlation_id(self) -> str:
        self.correlation_ids_drawn += 1

        return super().correlation_id()


class FailingState(InMemoryStateStore):
    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self._failure = failure

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        raise self._failure


def inventory_in_sync(lake: ComparedLake) -> None:
    lake.create_in_sync_table(INVENTORY)


def inventory_missing_from_catalog(_lake: ComparedLake) -> None:
    return None


def inventory_owned_by_another_deployment(lake: ComparedLake) -> None:
    lake.create_table(INVENTORY, owner=FOREIGN_DEPLOYMENT)


def inventory_without_change_stamp(lake: ComparedLake) -> None:
    lake.create_table(INVENTORY, stamp=None)
    lake.remember_schema(INVENTORY)


def inventory_with_change_still_applying(lake: ComparedLake) -> None:
    lake.create_in_sync_table(INVENTORY)
    lake.record_change(INVENTORY, LATER_CHANGE_ID, ChangeStatus.APPLYING)


def inventory_with_unrecorded_change(lake: ComparedLake) -> None:
    lake.create_table(INVENTORY)
    lake.remember_schema(INVENTORY)


def inventory_with_rolled_back_change(lake: ComparedLake) -> None:
    lake.create_table(INVENTORY)
    lake.remember_schema(INVENTORY)
    lake.record_change(INVENTORY, CHANGE_ID, ChangeStatus.ROLLED_BACK)


def inventory_with_forgotten_schema(lake: ComparedLake) -> None:
    lake.create_table(INVENTORY)
    lake.record_change(INVENTORY, CHANGE_ID, ChangeStatus.APPLIED)


BROKEN_INVENTORIES = (
    (ComparisonFinding.TABLE_MISSING, inventory_missing_from_catalog),
    (ComparisonFinding.NOT_OWNED, inventory_owned_by_another_deployment),
    (ComparisonFinding.STAMP_MISSING, inventory_without_change_stamp),
    (ComparisonFinding.CHANGE_APPLYING, inventory_with_change_still_applying),
    (ComparisonFinding.CHANGE_UNKNOWN_TO_STATE, inventory_with_unrecorded_change),
    (ComparisonFinding.CHANGE_STATUS_DISAGREES, inventory_with_rolled_back_change),
    (ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE, inventory_with_forgotten_schema),
)
FINDING_SCENARIOS = [
    pytest.param(setup, finding, id=finding.value)
    for finding, setup in BROKEN_INVENTORIES
]
EVERY_SCENARIO = [
    pytest.param(inventory_in_sync, id="in-sync"),
    *(pytest.param(setup, id=finding.value) for finding, setup in BROKEN_INVENTORIES),
]
IN_SYNC_AND_OUT_OF_SYNC = [
    pytest.param(inventory_in_sync, id="in-sync"),
    pytest.param(inventory_missing_from_catalog, id="out-of-sync"),
]
PORT_FAILURES = [
    pytest.param(TransientError("changes", "ThrottlingException"), id="transient"),
    pytest.param(
        OperatorActionRequired("changes", "AccessDeniedException"), id="operator"
    ),
]
EVERY_TABLE_OR_ONE = [
    pytest.param((), id="every-table"),
    pytest.param(("--table", TABLE_ARGUMENT), id="one-table"),
]


def compare(
    lake: ComparedLake,
    config: str,
    *options: str,
    environment: MemoryCliEnvironment | None = None,
) -> CliRun:
    chosen = resourced_environment(lake.memory) if environment is None else environment

    return run_cli("state", "compare", config, *options, environment=chosen)


def reported_tables(run: CliRun) -> list[dict[str, object]]:
    tables = run.report()["tables"]
    assert isinstance(tables, list)

    return tables


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, CONFIG_DOCUMENT))


@pytest.fixture
def in_sync_lake() -> ComparedLake:
    return ComparedLake.with_inventory(inventory_in_sync)


class TestStateCompareInSync:
    def test_reports_every_configured_table_in_config_order(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(in_sync_lake, config_path)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            *in_sync_lake.lines_of(RATES, INVENTORY),
            BOTH_IN_SYNC,
        ]
        assert run.stderr == ""

    def test_reports_only_the_named_table(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(in_sync_lake, config_path, "--table", RATES_ARGUMENT)

        assert run.exit_code == 0
        assert run.stdout_lines == [*in_sync_lake.lines_of(RATES), ONE_TABLE_IN_SYNC]

    def test_reports_the_comparison_of_every_table_in_json(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(in_sync_lake, config_path, "--json")

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "state compare",
            "ok": True,
            "applied": False,
            "lines": [*in_sync_lake.lines_of(RATES, INVENTORY), BOTH_IN_SYNC],
            "tables": [
                in_sync_lake.comparison_of(RATES).to_dict(),
                in_sync_lake.comparison_of(INVENTORY).to_dict(),
            ],
        }

    def test_describes_a_table_in_sync_by_what_the_catalog_and_state_hold(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(in_sync_lake, config_path, "--table", TABLE_ARGUMENT, "--json")

        assert reported_tables(run) == [
            {
                "table": INVENTORY_REF.qualified_name,
                "catalogFingerprint": INVENTORY_SCHEMA.fingerprint(),
                "catalogVersionId": in_sync_lake.version_id_of(INVENTORY),
                "catalogChangeId": CHANGE_ID,
                "applyingChangeIds": [],
                "inSync": True,
                "findings": [],
            }
        ]


class TestStateCompareFindings:
    @pytest.mark.parametrize(("setup", "finding"), FINDING_SCENARIOS)
    def test_exits_one_and_still_writes_the_lines_of_every_table(
        self, config_path: str, setup: InventorySetup, finding: ComparisonFinding
    ) -> None:
        lake = ComparedLake.with_inventory(setup)

        run = compare(lake, config_path)

        assert lake.comparison_of(INVENTORY).findings == (finding,)
        assert run.exit_code == 1
        assert run.stdout_lines == [*lake.lines_of(RATES, INVENTORY), ONE_OUT_OF_SYNC]
        assert run.stderr == ""

    @pytest.mark.parametrize(("setup", "finding"), FINDING_SCENARIOS)
    def test_reports_the_finding_in_json_and_marks_the_report_not_ok(
        self, config_path: str, setup: InventorySetup, finding: ComparisonFinding
    ) -> None:
        lake = ComparedLake.with_inventory(setup)

        run = compare(lake, config_path, "--json")

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert [table["findings"] for table in reported_tables(run)] == [
            [],
            [finding.value],
        ]
        assert reported_tables(run) == [
            lake.comparison_of(RATES).to_dict(),
            lake.comparison_of(INVENTORY).to_dict(),
        ]

    def test_exits_one_for_a_named_table_with_a_finding(self, config_path: str) -> None:
        lake = ComparedLake.with_inventory(inventory_with_unrecorded_change)

        run = compare(lake, config_path, "--table", TABLE_ARGUMENT)

        assert run.exit_code == 1
        assert run.stdout_lines == [*lake.lines_of(INVENTORY), ONE_TABLE_OUT_OF_SYNC]

    def test_ignores_the_findings_of_tables_it_was_not_asked_about(
        self, config_path: str
    ) -> None:
        lake = ComparedLake.with_inventory(inventory_missing_from_catalog)

        run = compare(lake, config_path, "--table", RATES_ARGUMENT)

        assert run.exit_code == 0
        assert run.stdout_lines == [*lake.lines_of(RATES), ONE_TABLE_IN_SYNC]

    def test_counts_every_table_as_out_of_sync_when_the_catalog_is_empty(
        self, config_path: str
    ) -> None:
        lake = ComparedLake()

        run = compare(lake, config_path)

        assert run.exit_code == 1
        assert run.stdout_lines == [*lake.lines_of(RATES, INVENTORY), BOTH_OUT_OF_SYNC]

    def test_reports_a_table_missing_from_the_catalog_without_catalog_facts(
        self, config_path: str
    ) -> None:
        lake = ComparedLake()

        run = compare(lake, config_path, "--table", TABLE_ARGUMENT, "--json")

        assert run.exit_code == 1
        assert reported_tables(run) == [
            {
                "table": INVENTORY_REF.qualified_name,
                "catalogFingerprint": None,
                "catalogVersionId": None,
                "catalogChangeId": None,
                "applyingChangeIds": [],
                "inSync": False,
                "findings": ["tableMissing"],
            }
        ]


class TestStateCompareTableSelection:
    @pytest.mark.parametrize("table", [UNKNOWN_TABLE_ARGUMENT, OTHER_DATABASE_ARGUMENT])
    def test_refuses_a_table_that_is_not_configured(
        self, in_sync_lake: ComparedLake, config_path: str, table: str
    ) -> None:
        run = compare(in_sync_lake, config_path, "--table", table)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio state compare: table {table} is not configured\n"

    def test_reports_a_table_that_is_not_configured_as_a_json_error(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(
            in_sync_lake, config_path, "--table", UNKNOWN_TABLE_ARGUMENT, "--json"
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "state compare",
            "ok": False,
            "error": {
                "type": "TableNotConfiguredError",
                "message": f"table {UNKNOWN_TABLE_ARGUMENT} is not configured",
            },
        }

    @pytest.mark.parametrize("table", ["inventory", "example_db.inventory.extra", ""])
    def test_rejects_a_table_that_is_not_database_dot_table(
        self, in_sync_lake: ComparedLake, config_path: str, table: str
    ) -> None:
        run = compare(in_sync_lake, config_path, "--table", table)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr


class TestStateCompareReadOnly:
    @pytest.mark.parametrize("setup", EVERY_SCENARIO)
    def test_leaves_the_catalog_and_state_unchanged(
        self, config_path: str, setup: InventorySetup
    ) -> None:
        lake = ComparedLake.with_inventory(setup)
        before = lake.observe()

        run = compare(lake, config_path)

        assert run.exit_code in (0, 1)
        assert lake.observe() == before

    @pytest.mark.parametrize("setup", IN_SYNC_AND_OUT_OF_SYNC)
    @pytest.mark.parametrize("options", EVERY_TABLE_OR_ONE)
    def test_draws_no_correlation_id(
        self, config_path: str, setup: InventorySetup, options: tuple[str, ...]
    ) -> None:
        lake = ComparedLake.with_inventory(setup)
        environment = CorrelationCountingEnvironment(lake.memory)

        run = compare(lake, config_path, *options, environment=environment)

        assert run.exit_code in (0, 1)
        assert environment.correlation_ids_drawn == 0

    def test_rejects_apply_because_there_is_nothing_to_apply(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        before = in_sync_lake.observe()

        run = compare(in_sync_lake, config_path, "--apply")

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "unrecognized arguments: --apply" in run.stderr
        assert in_sync_lake.observe() == before


class TestStateCompareCommandGroup:
    def test_requires_the_compare_subcommand(self) -> None:
        run = run_cli("state", environment=memory_environment())

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "compare" in run.stderr

    def test_rejects_an_unknown_subcommand(self, config_path: str) -> None:
        run = run_cli("state", "sync", config_path, environment=memory_environment())

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "invalid choice: 'sync'" in run.stderr

    def test_requires_a_config(self) -> None:
        run = run_cli("state", "compare", environment=memory_environment())

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "config" in run.stderr


class TestStateCompareResources:
    def test_resolves_the_crawlio_resources_from_the_usual_flags(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(in_sync_lake.memory, {})

        run = compare(
            in_sync_lake,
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
                FLAG_STATE_TABLE, FLAG_OBJECTS_TABLE, S3Location.parse(FLAG_ARCHIVE_URI)
            )
        ]

    def test_lists_every_missing_resource_and_compares_nothing(
        self, in_sync_lake: ComparedLake, config_path: str
    ) -> None:
        run = compare(
            in_sync_lake,
            config_path,
            environment=memory_environment(in_sync_lake.memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio state compare: {resource_problems()}\n"


class TestStateComparePortFailures:
    @pytest.mark.parametrize("failure", PORT_FAILURES)
    @pytest.mark.parametrize("options", EVERY_TABLE_OR_ONE)
    def test_lets_a_state_store_failure_propagate(
        self, config_path: str, failure: Exception, options: tuple[str, ...]
    ) -> None:
        lake = ComparedLake()
        lake.memory.state = FailingState(failure)
        lake.create_in_sync_table(RATES)
        lake.create_in_sync_table(INVENTORY)

        with pytest.raises(type(failure)) as raised:
            compare(lake, config_path, *options)

        assert raised.value is failure

    def test_lets_a_catalog_failure_propagate(self, config_path: str) -> None:
        lake = ComparedLake()
        lake.memory.catalog = ThrottledCatalog()

        with pytest.raises(TransientError):
            compare(lake, config_path)
