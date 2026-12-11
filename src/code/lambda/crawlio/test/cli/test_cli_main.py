import sys
from collections.abc import Callable
from importlib.metadata import entry_points
from io import StringIO
from pathlib import Path

import pytest
from botocore.exceptions import EndpointConnectionError
from crawlio.application.explain import ExplainError
from crawlio.cli import main
from crawlio.config.errors import ConfigError, ConfigProblem
from crawlio.handlers.config_source import ConfigSourceError
from crawlio.ports.errors import TransientError

from ..handlers.runtime_fixtures import new_memory_ports
from .cli_fixtures import (
    CHATTER_LOGGER_NAME,
    DEBUG_MESSAGE,
    INFO_MESSAGE,
    WARNING_MESSAGE,
    ChattyEnvironment,
    FailingEnvironment,
    memory_environment,
    resource_problems,
    run_cli,
    write_config,
)

VALID_HEADER = "config is valid: deployment example-prod, 1 tables"
VALID_LINES = [VALID_HEADER, "  example_db.inventory (active)"]
STANDARD_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def refused_source() -> Exception:
    return ConfigSourceError("cannot read config file example.json: not found")


def refused_explanation() -> Exception:
    return ExplainError("s3://example-lake/key was not found in the object store")


def refused_config() -> Exception:
    return ConfigError((ConfigProblem("tables", "Field required"),))


def refused_resources() -> Exception:
    return resource_problems()


def broken_code() -> Exception:
    return RuntimeError("a bug nobody planned for")


def unreachable_endpoint() -> Exception:
    return EndpointConnectionError(endpoint_url="https://example.invalid")


def throttled() -> Exception:
    return TransientError("get_table", "ThrottlingException")


SINGLE_LINE_REFUSALS = (refused_source, refused_explanation)
OBJECT_REFUSALS = (refused_source, refused_explanation, refused_resources)
ALL_REFUSALS = (*OBJECT_REFUSALS, refused_config)
UNEXPECTED_FAILURES = (broken_code, unreachable_endpoint, throttled)


class TestExitCodes:
    def test_returns_zero_for_a_valid_config(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(write_config(tmp_path)))

        assert run.exit_code == 0

    @pytest.mark.parametrize("refusal", ALL_REFUSALS)
    def test_returns_one_for_a_refused_command(
        self, refusal: Callable[[], Exception]
    ) -> None:
        run = run_cli(
            "validate", "example.json", environment=FailingEnvironment(refusal())
        )

        assert run.exit_code == 1

    def test_returns_two_without_a_command(self) -> None:
        run = run_cli()

        assert run.exit_code == 2

    def test_returns_two_for_an_unknown_command(self) -> None:
        run = run_cli("frobnicate")

        assert run.exit_code == 2

    def test_returns_two_for_a_missing_argument(self) -> None:
        run = run_cli("validate")

        assert run.exit_code == 2

    def test_returns_two_for_an_unknown_option(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--frobnicate")

        assert run.exit_code == 2

    def test_returns_zero_for_help_without_exiting_the_process(self) -> None:
        run = run_cli("--help")

        assert run.exit_code == 0

    @pytest.mark.parametrize("failure", UNEXPECTED_FAILURES)
    def test_propagates_unexpected_failures(
        self, failure: Callable[[], Exception]
    ) -> None:
        unexpected = failure()

        with pytest.raises(type(unexpected)) as raised:
            run_cli(
                "validate", "example.json", environment=FailingEnvironment(unexpected)
            )

        assert raised.value is unexpected


class TestStreams:
    def test_writes_the_lines_to_stdout_and_nothing_to_stderr(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(write_config(tmp_path)))

        assert (run.stdout_lines, run.stderr) == (VALID_LINES, "")

    @pytest.mark.parametrize("refusal", SINGLE_LINE_REFUSALS)
    def test_writes_a_refusal_to_stderr_prefixed_with_the_command(
        self, refusal: Callable[[], Exception]
    ) -> None:
        failure = refusal()

        run = run_cli(
            "validate", "example.json", environment=FailingEnvironment(failure)
        )

        assert (run.stdout, run.stderr) == ("", f"crawlio validate: {failure}\n")

    def test_writes_usage_errors_to_stderr(self) -> None:
        run = run_cli("validate")

        assert run.stdout == ""
        assert "usage: crawlio" in run.stderr

    def test_names_the_unknown_command_in_the_usage_error(self) -> None:
        run = run_cli("frobnicate")

        assert "frobnicate" in run.stderr

    def test_prints_help_to_stdout(self) -> None:
        run = run_cli("--help")

        assert "usage: crawlio" in run.stdout
        assert "validate" in run.stdout
        assert "explain" in run.stdout
        assert run.stderr == ""

    def test_reads_the_arguments_from_the_process_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = write_config(tmp_path)
        monkeypatch.setattr(sys, "argv", ["crawlio", "validate", str(path)])
        stdout = StringIO()

        exit_code = main(
            environment=memory_environment(), stdout=stdout, stderr=StringIO()
        )

        assert exit_code == 0
        assert stdout.getvalue().splitlines() == VALID_LINES

    def test_writes_to_the_process_streams_by_default(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = write_config(tmp_path)

        exit_code = main(["validate", str(path)], environment=memory_environment())

        captured = capsys.readouterr()
        assert exit_code == 0
        assert captured.out.splitlines() == VALID_LINES
        assert captured.err == ""

    def test_validates_a_local_file_with_the_default_environment(
        self, tmp_path: Path
    ) -> None:
        path = write_config(tmp_path)
        stdout = StringIO()

        exit_code = main(["validate", str(path)], stdout=stdout, stderr=StringIO())

        assert exit_code == 0
        assert stdout.getvalue().splitlines() == VALID_LINES


class TestJsonOutput:
    def test_accepts_the_json_flag_before_the_command_arguments(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", "--json", str(write_config(tmp_path)))

        assert run.report()["ok"] is True

    def test_accepts_the_json_flag_after_the_command_arguments(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--json")

        assert run.report()["ok"] is True

    def test_writes_exactly_one_json_object_line_to_stdout(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--json")

        assert run.stdout.endswith("\n")
        assert len(run.stdout_lines) == 1
        assert run.stderr == ""

    def test_reports_the_envelope_of_a_successful_command(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--json")

        report = run.report()
        assert report["schemaVersion"] == 1
        assert report["command"] == "validate"
        assert report["ok"] is True
        assert report["applied"] is False

    def test_reports_the_same_lines_as_the_text_output(self, tmp_path: Path) -> None:
        path = str(write_config(tmp_path))

        text = run_cli("validate", path)
        report = run_cli("validate", path, "--json").report()

        assert report["lines"] == text.stdout_lines == VALID_LINES

    @pytest.mark.parametrize("refusal", OBJECT_REFUSALS)
    def test_reports_a_refusal_as_a_json_error_object_on_stdout(
        self, refusal: Callable[[], Exception]
    ) -> None:
        failure = refusal()

        run = run_cli(
            "validate",
            "example.json",
            "--json",
            environment=FailingEnvironment(failure),
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "validate",
            "ok": False,
            "error": {"type": type(failure).__name__, "message": str(failure)},
        }

    def test_keeps_usage_errors_as_text_on_stderr(self) -> None:
        run = run_cli("validate", "--json")

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "usage: crawlio" in run.stderr


class TestLogging:
    def test_logs_only_warnings_by_default(self, tmp_path: Path) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert run.logged_messages == [WARNING_MESSAGE]

    def test_logs_info_and_above_at_the_info_level(self, tmp_path: Path) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--log-level",
            "INFO",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert run.logged_messages == [INFO_MESSAGE, WARNING_MESSAGE]

    def test_logs_everything_at_the_debug_level(self, tmp_path: Path) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--log-level",
            "DEBUG",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert run.logged_messages == [DEBUG_MESSAGE, INFO_MESSAGE, WARNING_MESSAGE]

    def test_logs_structured_json_records_on_stderr(self, tmp_path: Path) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--log-level",
            "INFO",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        record = run.logged_records()[0]
        assert record["level"] == "INFO"
        assert record["logger"] == CHATTER_LOGGER_NAME

    def test_keeps_stdout_clean_while_logging(self, tmp_path: Path) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--log-level",
            "DEBUG",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert run.stdout_lines == VALID_LINES

    def test_keeps_stdout_to_one_json_object_while_logging(
        self, tmp_path: Path
    ) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--json",
            "--log-level",
            "INFO",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert len(run.stdout_lines) == 1
        assert run.report()["ok"] is True
        assert run.logged_messages == [INFO_MESSAGE, WARNING_MESSAGE]

    @pytest.mark.parametrize("level", STANDARD_LOG_LEVELS)
    def test_accepts_every_standard_level_name(
        self, tmp_path: Path, level: str
    ) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--log-level", level)

        assert run.exit_code == 0

    def test_rejects_an_unknown_level_as_a_usage_error(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--log-level", "LOUD")

        assert run.exit_code == 2
        assert "LOUD" in run.stderr


class TestConsoleScript:
    def test_installs_main_as_the_crawlio_command(self) -> None:
        [script] = entry_points(group="console_scripts", name="crawlio")

        assert script.value == "crawlio.cli:main"
        assert script.load() is main
