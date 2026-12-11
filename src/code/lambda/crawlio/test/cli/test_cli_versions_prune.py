from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import NoReturn

import pytest
from crawlio.cli.environment import AwsCliEnvironment, CliEnvironment, CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.layout import S3Location
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.ports.archive import ArchivedObjectNotFound

from ..handlers.runtime_fixtures import (
    BUCKET,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    RATES,
    new_memory_ports,
)
from .cli_fixtures import CliRun, CountingSessions, memory_environment, run_cli

ONE_HOUR = timedelta(hours=1)
EXPORT_URI = f"s3://{BUCKET}/exports/"
EXPORT_LOCATION = S3Location.parse(EXPORT_URI)
RATES_REF = TableRef(DATABASE, RATES)
INVENTORY_VERSION_IDS = ["1", "2", "3", "4"]
RATES_VERSION_IDS = ["5", "6", "7"]
PLAN_LINES = ["keep 4", "keep 3", "prune 2", "prune 1"]
DEFAULT_OPTIONS = {
    "--database": DATABASE,
    "--table": INVENTORY,
    "--keep": "2",
    "--export": EXPORT_URI,
}
DRY_RUN_AND_APPLY = [
    pytest.param((), id="dry-run"),
    pytest.param(("--apply",), id="apply"),
]


class VersionsOnlyEnvironment(MemoryCliEnvironment):
    def read_config(self, location: ObjectKey | Path) -> NoReturn:
        raise AssertionError("versions prune must not read a config")

    def catalog_ports(self, offline: bool) -> NoReturn:
        raise AssertionError("versions prune must not build catalog ports")

    def full_ports(self, _resources: CliResources) -> NoReturn:
        raise AssertionError("versions prune must not build the full ports")

    def resources(
        self,
        state_table: str | None,
        objects_table: str | None,
        archive: str | None,
    ) -> NoReturn:
        raise AssertionError("versions prune must not resolve crawlio resources")


def seed_versions(memory: InMemoryPorts, table: TableRef, count: int) -> None:
    for number in range(1, count + 1):
        memory.table_versions.add(table, f"{table.name} snapshot {number}")
        memory.clock.advance(ONE_HOUR)


def remaining_ids(memory: InMemoryPorts, table: TableRef = INVENTORY_REF) -> list[str]:
    return sorted(
        version.version_id for version in memory.table_versions.list_versions(table)
    )


def exported_uri(version_id: str) -> str:
    return f"s3://{BUCKET}/exports/versions/{DATABASE}/{INVENTORY}/{version_id}.json"


def exported_snapshot(environment: MemoryCliEnvironment, version_id: str) -> str | None:
    archive = environment.exports.get(EXPORT_LOCATION)
    if archive is None:
        return None
    try:
        return archive.get(exported_uri(version_id)).decode()
    except ArchivedObjectNotFound:
        return None


def exported_ids(environment: MemoryCliEnvironment) -> list[str]:
    return [
        version_id
        for version_id in INVENTORY_VERSION_IDS
        if exported_snapshot(environment, version_id) is not None
    ]


def options_with(flag: str, value: str) -> dict[str, str]:
    return {**DEFAULT_OPTIONS, flag: value}


def options_without(flag: str) -> dict[str, str]:
    return {name: value for name, value in DEFAULT_OPTIONS.items() if name != flag}


def prune(
    *flags: str,
    options: Mapping[str, str] = DEFAULT_OPTIONS,
    environment: CliEnvironment | None = None,
) -> CliRun:
    words = [word for pair in options.items() for word in pair]

    return run_cli("versions", "prune", *words, *flags, environment=environment)


@pytest.fixture
def memory() -> InMemoryPorts:
    memory = new_memory_ports()
    seed_versions(memory, INVENTORY_REF, len(INVENTORY_VERSION_IDS))
    seed_versions(memory, RATES_REF, len(RATES_VERSION_IDS))

    return memory


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return memory_environment(memory)


class TestVersionsPruneDryRun:
    def test_lists_the_versions_it_would_keep_and_prune(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert run.stderr == ""

    def test_exports_and_deletes_nothing(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(environment=environment)

        assert run.exit_code == 0
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS
        assert exported_ids(environment) == []

    def test_reports_the_plan_as_not_applied_in_json(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune("--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "versions prune",
            "ok": True,
            "applied": False,
            "lines": PLAN_LINES,
        }


class TestVersionsPruneApply:
    def test_exports_each_pruned_version_to_the_export_location(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune("--apply", environment=environment)

        assert run.exit_code == 0
        assert exported_ids(environment) == ["1", "2"]
        assert exported_snapshot(environment, "2") == "inventory snapshot 2"
        assert exported_snapshot(environment, "1") == "inventory snapshot 1"

    def test_deletes_the_pruned_versions_and_keeps_the_newest(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        prune("--apply", environment=environment)

        assert remaining_ids(memory) == ["3", "4"]

    def test_reports_the_same_lines_as_the_dry_run(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune("--apply", environment=environment)

        assert run.stdout_lines == PLAN_LINES
        assert run.stderr == ""

    def test_prunes_only_the_named_table(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        run = prune("--apply", environment=environment)

        assert run.exit_code == 0
        assert remaining_ids(memory, RATES_REF) == RATES_VERSION_IDS

    def test_honours_a_larger_keep(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply", options=options_with("--keep", "3"), environment=environment
        )

        assert run.stdout_lines == ["keep 4", "keep 3", "keep 2", "prune 1"]
        assert remaining_ids(memory) == ["2", "3", "4"]
        assert exported_ids(environment) == ["1"]

    def test_exports_and_deletes_nothing_when_there_are_not_more_versions_than_keep(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply", options=options_with("--keep", "10"), environment=environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 4", "keep 3", "keep 2", "keep 1"]
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS
        assert exported_ids(environment) == []

    def test_reports_the_applied_plan_in_json(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune("--apply", "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "versions prune",
            "ok": True,
            "applied": True,
            "lines": PLAN_LINES,
        }

    def test_accepts_the_flags_before_the_options(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        words = [word for pair in DEFAULT_OPTIONS.items() for word in pair]

        run = run_cli(
            "versions", "prune", "--apply", "--json", *words, environment=environment
        )

        assert run.exit_code == 0
        assert run.report()["applied"] is True
        assert remaining_ids(memory) == ["3", "4"]


class TestVersionsPruneKeep:
    @pytest.mark.parametrize("keep", ["1", "0", "-1", "-7"])
    @pytest.mark.parametrize("flags", DRY_RUN_AND_APPLY)
    def test_refuses_a_keep_below_the_minimum_and_deletes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        keep: str,
        flags: tuple[str, ...],
    ) -> None:
        run = prune(
            *flags, options=options_with("--keep", keep), environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio versions prune: at least 2 versions must be kept, got {keep}\n"
        )
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS
        assert exported_ids(environment) == []

    @pytest.mark.parametrize("keep", ["many", "2.5", "", "two"])
    def test_rejects_a_keep_that_is_not_an_integer(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, keep: str
    ) -> None:
        run = prune(
            "--apply", options=options_with("--keep", keep), environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --keep:" in run.stderr
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS
        assert exported_ids(environment) == []

    def test_reports_a_refused_keep_as_a_json_error(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--json", options=options_with("--keep", "1"), environment=environment
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "versions prune",
            "ok": False,
            "error": {
                "type": "VersionPruneError",
                "message": "at least 2 versions must be kept, got 1",
            },
        }


class TestVersionsPruneExport:
    @pytest.mark.parametrize(
        "export",
        [
            "exports/",
            f"https://{BUCKET}/exports/",
            "s3://",
            "s3:///exports/",
            "s3://Not_A_Bucket/exports/",
        ],
    )
    def test_rejects_an_export_that_is_not_an_s3_location(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, export: str
    ) -> None:
        run = prune(
            "--apply", options=options_with("--export", export), environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --export:" in run.stderr
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS
        assert environment.exports == {}

    def test_normalises_an_export_prefix_without_a_trailing_slash(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply",
            options=options_with("--export", f"s3://{BUCKET}/exports"),
            environment=environment,
        )

        assert run.exit_code == 0
        assert exported_ids(environment) == ["1", "2"]


class TestVersionsPruneTarget:
    @pytest.mark.parametrize("flag", list(DEFAULT_OPTIONS))
    def test_requires_every_option(
        self, environment: MemoryCliEnvironment, flag: str
    ) -> None:
        run = prune(options=options_without(flag), environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert flag in run.stderr

    @pytest.mark.parametrize(
        ("flag", "name"),
        [
            ("--database", "example.db"),
            ("--table", "inventory.extra"),
            ("--database", ""),
            ("--table", ""),
        ],
    )
    def test_rejects_a_malformed_database_or_table_name(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        flag: str,
        name: str,
    ) -> None:
        run = prune(
            "--apply", options=options_with(flag, name), environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert f"argument {flag}:" in run.stderr
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS

    @pytest.mark.parametrize("flags", DRY_RUN_AND_APPLY)
    def test_refuses_a_table_without_versions(
        self, environment: MemoryCliEnvironment, flags: tuple[str, ...]
    ) -> None:
        run = prune(
            *flags, options=options_with("--table", "missing"), environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio versions prune: table {DATABASE}.missing has no versions\n"
        )
        assert exported_ids(environment) == []

    def test_reports_a_table_without_versions_as_a_json_error(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--json",
            options=options_with("--table", "missing"),
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "versions prune",
            "ok": False,
            "error": {
                "type": "VersionPruneError",
                "message": f"table {DATABASE}.missing has no versions",
            },
        }

    def test_takes_no_config_argument(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        words = [word for pair in DEFAULT_OPTIONS.items() for word in pair]

        run = run_cli(
            "versions",
            "prune",
            "crawlio.config.json",
            *words,
            "--apply",
            environment=environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "unrecognized arguments: crawlio.config.json" in run.stderr
        assert remaining_ids(memory) == INVENTORY_VERSION_IDS


class TestVersionsPruneCommandGroup:
    def test_requires_the_prune_subcommand(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = run_cli("versions", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "prune" in run.stderr

    def test_rejects_an_unknown_subcommand(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = run_cli("versions", "compact", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "compact" in run.stderr


class TestVersionsPruneEnvironment:
    def test_needs_neither_a_config_nor_crawlio_resources(
        self, memory: InMemoryPorts
    ) -> None:
        environment = VersionsOnlyEnvironment(memory)

        run = prune("--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert remaining_ids(memory) == ["3", "4"]

    @pytest.mark.parametrize(
        ("options", "flag"),
        [
            pytest.param(options_without("--export"), "--export", id="missing-option"),
            pytest.param(options_with("--keep", "many"), "--keep", id="malformed-keep"),
            pytest.param(
                options_with("--export", "exports/"), "--export", id="malformed-export"
            ),
        ],
    )
    def test_creates_no_aws_session_for_a_usage_error(
        self, options: Mapping[str, str], flag: str
    ) -> None:
        sessions = CountingSessions()
        environment = AwsCliEnvironment({}, sessions)

        run = prune(options=options, environment=environment)

        assert run.exit_code == 2
        assert flag in run.stderr
        assert sessions.created == 0
