from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Never

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.cli import main, table_request
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import CrawlioConfig
from crawlio.domain.catalog import OWNER_PARAMETER, CatalogTable
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts
from crawlio.ports.errors import OperatorActionRequired, TransientError

from ..handlers.runtime_fixtures import (
    BUCKET,
    CUSTOMERS,
    DATABASE,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    NOW,
    OTHER_DATABASE,
    RATES,
    SHADOW_REF,
    config_document,
    event_bus_sink,
    inventory_key,
    log_sink,
    new_memory_ports,
    parse_config,
    table_entry,
)
from .cli_fixtures import (
    CatalogLookups,
    CliRun,
    put_config_object,
    resourced_environment,
    run_cli,
    write_config,
)

COMPARE = ("state", "compare")
SHADOW_RATES = TableRef(OTHER_DATABASE, RATES)
PRIMARY_RATES = TableRef(DATABASE, RATES)
PRIMARY_CUSTOMERS = TableRef(DATABASE, CUSTOMERS)
SHADOW_CUSTOMERS = TableRef(OTHER_DATABASE, CUSTOMERS)
FLEET_ORDER = (
    SHADOW_RATES,
    PRIMARY_RATES,
    SHADOW_REF,
    PRIMARY_CUSTOMERS,
    SHADOW_CUSTOMERS,
    INVENTORY_REF,
)
STAMP = "change-1"
FINGERPRINT = INVENTORY_SCHEMA.fingerprint()
SAMPLE = ObjectVersion(inventory_key(), 1, "etag-1")
SINGLE_IN_SYNC = "1 tables: 1 in sync, 0 out of sync"
SINGLE_OUT_OF_SYNC = "1 tables: 0 in sync, 1 out of sync"
FLEET_SUMMARY = "6 tables: 1 in sync, 5 out of sync"
NOT_OWNED_DETAIL = "  notOwned: table is not owned by this deployment"
FLEET_LINES = [
    "example_db_archive.rates in sync",
    "example_db.rates out of sync",
    f"  schemaUnknownToState: schema {FINGERPRINT} is not remembered",
    "  changeApplying: change-a, change-z",
    "  changeUnknownToState: change change-1 is not recorded",
    "example_db_archive.inventory out of sync",
    NOT_OWNED_DETAIL,
    "example_db.customers out of sync",
    "  tableMissing: table is not in the catalog",
    "  changeApplying: change-1",
    "example_db_archive.customers out of sync",
    "  changeStatusDisagrees: change change-1 is neither applied nor applying",
    "example_db.inventory out of sync",
    "  stampMissing: table carries no change stamp",
    FLEET_SUMMARY,
]


def entry_for(ref: TableRef) -> dict[str, object]:
    return table_entry(
        ref.name,
        database=ref.database,
        location=f"s3://{BUCKET}/lake/{ref.database}/{ref.name}/",
    )


class CompareFleet:
    def __init__(self, directory: Path, refs: tuple[TableRef, ...]) -> None:
        self.memory = new_memory_ports()
        self.catalog = CatalogLookups()
        self.memory.catalog = self.catalog
        self.document = config_document(
            tables=[entry_for(ref) for ref in refs],
            sinks=[log_sink(), event_bus_sink()],
        )
        self.config = str(write_config(directory, self.document))
        contracts = ContractBuilder().build(parse_config(self.document))
        self.contracts = {
            TableRef(contract.database, contract.name): contract
            for contract in contracts
        }
        self.environment = resourced_environment(self.memory)

    def compare(self, *options: str) -> CliRun:
        return run_cli(*COMPARE, self.config, *options, environment=self.environment)

    def create_table(
        self, ref: TableRef, stamp: str | None = STAMP, *, owned: bool = True
    ) -> None:
        table = StorageFormats().new_table(self.contracts[ref], INVENTORY_SCHEMA)
        if not owned:
            table = replace(
                table, parameters={**table.parameters, OWNER_PARAMETER: "other-prod"}
            )
        self.catalog.create_table(table, change_id=stamp)

    def remember_schema(self, ref: TableRef) -> None:
        self.memory.state.remember_schema(ref, INVENTORY_SCHEMA, SAMPLE, NOW)

    def record_change(
        self,
        ref: TableRef,
        status: ChangeStatus,
        change_id: str = STAMP,
        created_at: datetime = NOW,
    ) -> None:
        self.memory.state.record_change(
            ChangeRecord(
                change_id, ref, status, (), FINGERPRINT, SAMPLE, None, created_at
            )
        )

    def create_in_sync_table(self, ref: TableRef) -> None:
        self.create_table(ref)
        self.remember_schema(ref)
        self.record_change(ref, ChangeStatus.APPLIED)


@pytest.fixture
def mixed_fleet(tmp_path: Path) -> CompareFleet:
    fleet = CompareFleet(tmp_path, FLEET_ORDER)
    fleet.create_in_sync_table(SHADOW_RATES)
    fleet.create_table(PRIMARY_RATES)
    fleet.record_change(PRIMARY_RATES, ChangeStatus.APPLYING, "change-z")
    fleet.record_change(
        PRIMARY_RATES, ChangeStatus.APPLYING, "change-a", NOW + timedelta(seconds=1)
    )
    fleet.create_table(SHADOW_REF, owned=False)
    fleet.record_change(PRIMARY_CUSTOMERS, ChangeStatus.APPLYING)
    fleet.create_table(SHADOW_CUSTOMERS)
    fleet.remember_schema(SHADOW_CUSTOMERS)
    fleet.record_change(SHADOW_CUSTOMERS, ChangeStatus.ROLLED_BACK)
    fleet.create_table(INVENTORY_REF, stamp=None)
    fleet.remember_schema(INVENTORY_REF)

    return fleet


def table_document(
    ref: TableRef,
    *findings: str,
    applying: tuple[str, ...] = (),
    stamp: str | None = STAMP,
    exists: bool = True,
) -> dict[str, object]:
    return {
        "table": ref.qualified_name,
        "catalogFingerprint": FINGERPRINT if exists else None,
        "catalogVersionId": "1" if exists else None,
        "catalogChangeId": stamp,
        "applyingChangeIds": list(applying),
        "inSync": not findings,
        "findings": list(findings),
    }


def comparison_document(
    lines: list[str], tables: list[dict[str, object]], *, ok: bool
) -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "command": "state compare",
        "ok": ok,
        "applied": False,
        "lines": lines,
        "tables": tables,
    }


class TestStateCompareReports:
    def test_writes_every_line_in_config_order_with_all_applicable_findings(
        self, mixed_fleet: CompareFleet
    ) -> None:
        run = mixed_fleet.compare()

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout == "\n".join([*FLEET_LINES, ""])

    def test_reports_every_finding_kind_without_dropping_tables_from_json(
        self, mixed_fleet: CompareFleet
    ) -> None:
        run = mixed_fleet.compare("--json")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == comparison_document(
            FLEET_LINES,
            [
                table_document(SHADOW_RATES),
                table_document(
                    PRIMARY_RATES,
                    "schemaUnknownToState",
                    "changeApplying",
                    "changeUnknownToState",
                    applying=("change-a", "change-z"),
                ),
                table_document(SHADOW_REF, "notOwned"),
                table_document(
                    PRIMARY_CUSTOMERS,
                    "tableMissing",
                    "changeApplying",
                    applying=(STAMP,),
                    stamp=None,
                    exists=False,
                ),
                table_document(SHADOW_CUSTOMERS, "changeStatusDisagrees"),
                table_document(INVENTORY_REF, "stampMissing", stamp=None),
            ],
            ok=False,
        )

    def test_uses_the_literal_plural_summary_for_a_one_table_config(
        self, tmp_path: Path
    ) -> None:
        fleet = CompareFleet(tmp_path, (INVENTORY_REF,))
        fleet.create_in_sync_table(INVENTORY_REF)

        run = fleet.compare()

        assert run.exit_code == 0
        assert run.stdout == f"example_db.inventory in sync\n{SINGLE_IN_SYNC}\n"
        assert run.stderr == ""

    def test_rejects_an_empty_config_instead_of_reporting_zero_tables(
        self, tmp_path: Path
    ) -> None:
        document = {**config_document(), "tables": []}
        config = write_config(tmp_path, document)

        run = run_cli(*COMPARE, str(config), "--json")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "state compare",
            "ok": False,
            "error": {
                "type": "ConfigError",
                "message": "invalid crawlio config:\n  tables: must have at least 1 entry",
            },
        }


class TestStateCompareSelection:
    def test_selects_another_database_by_both_parts_and_ignores_case(
        self, mixed_fleet: CompareFleet
    ) -> None:
        run = mixed_fleet.compare("--json", "--table", "Example_DB_Archive.Rates")

        assert run.exit_code == 0
        assert run.stderr == ""
        assert mixed_fleet.catalog.tables_asked_for == [SHADOW_RATES]
        assert run.report() == comparison_document(
            ["example_db_archive.rates in sync", SINGLE_IN_SYNC],
            [table_document(SHADOW_RATES)],
            ok=True,
        )

    def test_exits_one_for_a_foreign_table_as_a_finding_not_a_refusal(
        self, mixed_fleet: CompareFleet
    ) -> None:
        run = mixed_fleet.compare("--table", SHADOW_REF.qualified_name, "--json")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert mixed_fleet.catalog.tables_asked_for == [SHADOW_REF]
        assert run.report() == comparison_document(
            [
                "example_db_archive.inventory out of sync",
                NOT_OWNED_DETAIL,
                SINGLE_OUT_OF_SYNC,
            ],
            [table_document(SHADOW_REF, "notOwned")],
            ok=False,
        )

    def test_never_falls_back_to_the_same_table_name_in_a_configured_database(
        self, mixed_fleet: CompareFleet
    ) -> None:
        run = mixed_fleet.compare("--json", "--table", "example_db_other.inventory")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert mixed_fleet.catalog.tables_asked_for == []
        assert run.reported_error() == {
            "type": "TableNotConfiguredError",
            "message": "table example_db_other.inventory is not configured",
        }

    @pytest.mark.parametrize(
        "table",
        [
            pytest.param("inventory", id="no-dot"),
            pytest.param("example_db.inventory.extra", id="extra-dot"),
            pytest.param(".inventory", id="empty-database"),
            pytest.param("example_db.", id="empty-table"),
            pytest.param(".", id="both-empty"),
            pytest.param("example_db. \t", id="blank-table"),
        ],
    )
    def test_exits_two_for_a_malformed_selector_even_with_json(
        self, mixed_fleet: CompareFleet, table: str
    ) -> None:
        run = mixed_fleet.compare("--table", table, "--json")

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table: must be database.table" in run.stderr
        assert mixed_fleet.catalog.tables_asked_for == []


class PortWriteBarrier:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.attempts: list[str] = []

    def protect(self, target: object, *operations: str) -> None:
        for operation in operations:
            self._monkeypatch.setattr(target, operation, self._refuse(operation))

    def _refuse(self, operation: str) -> Callable[..., Never]:
        def unexpected(*_arguments: object, **_keywords: object) -> Never:
            self.attempts.append(operation)
            raise AssertionError(f"state compare called {operation}")

        return unexpected

    def protect_every_port(self, fleet: CompareFleet) -> None:
        memory = fleet.memory
        self.protect(
            memory.catalog,
            "create_table",
            "update_schema",
            "restore",
            "create_partitions",
            "delete_partitions",
        )
        self.protect(
            memory.state,
            "remember_schema",
            "record_change",
            "add_change",
            "save_partition",
            "record_run",
        )
        self.protect(
            memory.receipts,
            "claim",
            "stage",
            "complete",
            "release",
            "reopen",
            "reopen_rewritten",
        )
        self.protect(memory.objects, "put", "delete", "delete_version")
        self.protect(memory.table_versions, "add", "delete_versions")
        self.protect(memory.visibility, "postpone")
        self.protect(RecordingSink, "publish")
        self.protect(InMemoryArchive, "put")
        self.protect(fleet.environment, "correlation_id")


class RuntimeBuilds:
    def __init__(self) -> None:
        self.dry_run_modes: list[bool] = []

    def build(
        self,
        config: CrawlioConfig,
        ports: RuntimePorts,
        dry_run: bool,
        crawlio_version: str,
    ) -> CrawlioRuntime:
        runtime = CrawlioRuntime(config, ports, dry_run, crawlio_version)
        self.dry_run_modes.append(runtime.dry_run)

        return runtime


class TestStateCompareReadOnlyPorts:
    @pytest.mark.parametrize(
        ("selection", "exit_code"),
        [
            pytest.param((), 1, id="mixed-fleet"),
            pytest.param(("--table", SHADOW_RATES.qualified_name), 0, id="in-sync"),
        ],
    )
    def test_compares_an_object_config_in_dry_run_without_writes_or_correlation_ids(
        self,
        mixed_fleet: CompareFleet,
        monkeypatch: pytest.MonkeyPatch,
        selection: tuple[str, ...],
        exit_code: int,
    ) -> None:
        config = put_config_object(mixed_fleet.memory, mixed_fleet.document)
        barrier = PortWriteBarrier(monkeypatch)
        barrier.protect_every_port(mixed_fleet)
        runtime_builds = RuntimeBuilds()
        monkeypatch.setattr(table_request, "CrawlioRuntime", runtime_builds.build)

        run = run_cli(
            *COMPARE, config, "--json", *selection, environment=mixed_fleet.environment
        )

        assert run.exit_code == exit_code
        assert run.report()["applied"] is False
        assert runtime_builds.dry_run_modes == [True]
        assert barrier.attempts == []


type PortFailure = TransientError | OperatorActionRequired


class FailingSecondTable:
    def __init__(self, fleet: CompareFleet, failure: PortFailure) -> None:
        self._get_table = fleet.catalog.get_table
        self._changes = fleet.memory.state.changes
        self._failure = failure

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        table = self._get_table(ref)
        if ref == PRIMARY_RATES:
            raise self._failure

        return table

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        yield from self._changes(ref, status)
        if ref == PRIMARY_RATES:
            raise self._failure


class TestStateCompareInterrupted:
    @pytest.mark.parametrize(
        ("error_type", "error_code"),
        [
            pytest.param(TransientError, "ThrottlingException", id="transient"),
            pytest.param(
                OperatorActionRequired, "AccessDeniedException", id="operator"
            ),
        ],
    )
    @pytest.mark.parametrize("operation", ["get_table", "changes"])
    def test_propagates_a_mid_run_error_without_writing_a_partial_report(
        self,
        mixed_fleet: CompareFleet,
        monkeypatch: pytest.MonkeyPatch,
        operation: str,
        error_type: type[PortFailure],
        error_code: str,
    ) -> None:
        failure = error_type(operation, error_code)
        fault = FailingSecondTable(mixed_fleet, failure)
        stdout, stderr = StringIO(), StringIO()
        if operation == "get_table":
            monkeypatch.setattr(mixed_fleet.catalog, "get_table", fault.get_table)
        else:
            monkeypatch.setattr(mixed_fleet.memory.state, "changes", fault.changes)

        with pytest.raises(error_type) as raised:
            main(
                [*COMPARE, mixed_fleet.config, "--json"],
                environment=mixed_fleet.environment,
                stdout=stdout,
                stderr=stderr,
            )

        assert raised.value is failure
        assert mixed_fleet.catalog.tables_asked_for == [SHADOW_RATES, PRIMARY_RATES]
        assert stdout.getvalue() == ""


class TestStateCompareHelp:
    def test_advertises_compare_under_the_state_group(self) -> None:
        run = run_cli("state", "--help")

        assert run.exit_code == 0
        assert run.stderr == ""
        assert "usage: crawlio state" in run.stdout
        assert "compare" in run.stdout

    def test_lists_selection_reporting_and_resources_but_not_apply(self) -> None:
        run = run_cli(*COMPARE, "--help")

        assert run.exit_code == 0
        assert run.stderr == ""
        help_text = " ".join(run.stdout.split())
        assert "usage: crawlio state compare" in help_text
        assert "file path or s3://bucket/key" in help_text
        assert "database.table (default: every table)" in help_text
        for flag in ("--json", "--state-table", "--objects-table", "--archive"):
            assert flag in run.stdout
        assert "--apply" not in run.stdout
