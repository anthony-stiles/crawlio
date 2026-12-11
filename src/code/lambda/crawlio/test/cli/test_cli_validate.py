from pathlib import Path

import pytest
from crawlio.cli.environment import AwsCliEnvironment

from ..handlers.aws_fixtures import runtime_environment
from ..handlers.runtime_fixtures import (
    BUCKET,
    INVENTORY,
    OTHER_DATABASE,
    RATES,
    config_document,
    new_memory_ports,
    table_entry,
)
from .cli_fixtures import (
    CONFIG_FILE_NAME,
    CONFIG_OBJECT_URI,
    CountingSessions,
    memory_environment,
    put_config_object,
    run_cli,
    write_config,
    write_config_text,
)

MISSING_FIELD_PROBLEMS = [
    {"location": "deployment", "message": "Field required"},
    {"location": "tables", "message": "Field required"},
]
MALFORMED_OBJECT_URIS = ("s3://example-lake", "s3://example-lake/", "s3:///config.json")


def document_without_deployment_and_tables() -> dict[str, object]:
    omitted = ("deployment", "tables")

    return {
        name: value for name, value in config_document().items() if name not in omitted
    }


def overlapping_document() -> dict[str, object]:
    nested = f"s3://{BUCKET}/lake/{INVENTORY}/{RATES}/"

    return config_document(
        tables=[table_entry(INVENTORY), table_entry(RATES, location=nested)]
    )


class TestValidConfig:
    def test_reports_the_deployment_and_its_table(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(write_config(tmp_path)))

        assert run.exit_code == 0
        assert run.stdout_lines == [
            "config is valid: deployment example-prod, 1 tables",
            "  example_db.inventory (active)",
        ]
        assert run.stderr == ""

    def test_lists_the_tables_in_config_order_with_database_and_mode(
        self, tmp_path: Path
    ) -> None:
        document = config_document(
            tables=[
                table_entry(RATES, mode="shadow", database=OTHER_DATABASE),
                table_entry(INVENTORY),
            ]
        )

        run = run_cli("validate", str(write_config(tmp_path, document)))

        assert run.stdout_lines == [
            "config is valid: deployment example-prod, 2 tables",
            "  example_db_archive.rates (shadow)",
            "  example_db.inventory (active)",
        ]

    def test_reads_a_relative_path_from_the_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_config(tmp_path)
        monkeypatch.chdir(tmp_path)

        run = run_cli("validate", CONFIG_FILE_NAME)

        assert run.exit_code == 0

    def test_reads_a_config_object_from_the_object_store(self) -> None:
        memory = new_memory_ports()
        uri = put_config_object(memory)

        run = run_cli("validate", uri, environment=memory_environment(memory))

        assert run.exit_code == 0
        assert (
            run.stdout_lines[0] == "config is valid: deployment example-prod, 1 tables"
        )

    def test_reports_the_same_lines_as_json(self, tmp_path: Path) -> None:
        path = str(write_config(tmp_path))

        report = run_cli("validate", path, "--json").report()

        assert report["lines"] == run_cli("validate", path).stdout_lines

    def test_never_creates_an_aws_session_for_a_local_config(
        self, tmp_path: Path
    ) -> None:
        sessions = CountingSessions()
        environment = AwsCliEnvironment(runtime_environment(), sessions)

        run = run_cli("validate", str(write_config(tmp_path)), environment=environment)

        assert run.exit_code == 0
        assert sessions.created == 0

    def test_never_creates_an_aws_session_for_an_invalid_local_config(
        self, tmp_path: Path
    ) -> None:
        sessions = CountingSessions()
        environment = AwsCliEnvironment(runtime_environment(), sessions)

        run = run_cli(
            "validate", str(write_config_text(tmp_path, "{")), environment=environment
        )

        assert run.exit_code == 1
        assert sessions.created == 0


class TestInvalidConfig:
    def test_lists_one_line_per_problem_on_stderr(self, tmp_path: Path) -> None:
        path = write_config(tmp_path, document_without_deployment_and_tables())

        run = run_cli("validate", str(path))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr_lines == [
            "deployment: Field required",
            "tables: Field required",
        ]

    def test_reports_a_rule_violation_with_its_location(self, tmp_path: Path) -> None:
        path = write_config(tmp_path, overlapping_document())

        run = run_cli("validate", str(path))

        assert run.exit_code == 1
        assert len(run.stderr_lines) == 1
        assert run.stderr_lines[0].startswith("tables[1].location: location overlaps")

    def test_reports_text_that_is_not_json_against_the_document(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(write_config_text(tmp_path, "{")))

        assert run.exit_code == 1
        assert len(run.stderr_lines) == 1
        assert run.stderr_lines[0].startswith("document: invalid JSON")

    def test_lists_the_problems_as_json_on_stdout(self, tmp_path: Path) -> None:
        path = write_config(tmp_path, document_without_deployment_and_tables())

        run = run_cli("validate", str(path), "--json")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        report = run.report()
        assert set(report) == {"schemaVersion", "command", "ok", "error", "problems"}
        assert report["schemaVersion"] == 1
        assert report["command"] == "validate"
        assert report["ok"] is False
        assert report["problems"] == MISSING_FIELD_PROBLEMS
        assert run.reported_error()["type"] == "ConfigError"


class TestUnreadableConfig:
    def test_refuses_a_missing_file(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.json"

        run = run_cli("validate", str(missing))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith(
            f"crawlio validate: cannot read config file {missing}"
        )

    def test_refuses_a_directory(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(tmp_path))

        assert run.exit_code == 1
        assert run.stderr.startswith("crawlio validate: cannot read config file")

    def test_refuses_a_missing_config_object(self) -> None:
        run = run_cli("validate", CONFIG_OBJECT_URI)

        assert run.exit_code == 1
        assert CONFIG_OBJECT_URI in run.stderr
        assert run.stdout == ""

    def test_reports_an_unreadable_file_as_a_json_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.json"

        run = run_cli("validate", str(missing), "--json")

        assert run.exit_code == 1
        assert set(run.report()) == {"schemaVersion", "command", "ok", "error"}
        assert run.reported_error()["type"] == "ConfigSourceError"
        assert str(missing) in str(run.reported_error()["message"])


class TestUsage:
    def test_requires_a_config(self) -> None:
        run = run_cli("validate")

        assert run.exit_code == 2

    def test_rejects_a_second_config(self, tmp_path: Path) -> None:
        path = str(write_config(tmp_path))

        run = run_cli("validate", path, path)

        assert run.exit_code == 2

    @pytest.mark.parametrize("uri", MALFORMED_OBJECT_URIS)
    def test_rejects_an_s3_uri_without_a_bucket_and_key(self, uri: str) -> None:
        run = run_cli("validate", uri)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "usage: crawlio" in run.stderr
