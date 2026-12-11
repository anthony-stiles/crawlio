import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from io import StringIO
from pathlib import Path

import pytest
from crawlio.cli import main
from crawlio.cli.environment import AwsCliEnvironment, CliResources, CliResourcesError
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.handlers.aws_runtime import EVENTS_LOGGER_NAME
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)
from moto import mock_aws

from ..handlers.aws_fixtures import (
    ARCHIVE_URI,
    CONFIG_KEY,
    CONFIG_URI,
    OBJECTS_TABLE,
    STATE_TABLE,
    CreatedClients,
    MotoLake,
    new_session,
    runtime_environment,
    runtime_settings,
    stray_object_envelope,
)
from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    config_document,
    create_inventory_table,
    event_bus_config,
    inventory_config,
    inventory_key,
    log_sink_config,
    new_memory_ports,
    put_inventory_object,
)
from .cli_fixtures import (
    CatalogLookups,
    ChattyEnvironment,
    CliRun,
    CountingSessions,
    FailingEnvironment,
    memory_environment,
    run_cli,
    write_config,
    write_config_text,
)

VALID_LINES = [
    "config is valid: deployment example-prod, 1 tables",
    "  example_db.inventory (active)",
]
WARNING_MESSAGE = "chatter at warning"
DEBUG_MESSAGE = "chatter at debug"
INFO_MESSAGE = "chatter at info"
RESOURCE_VARIABLES = (
    STATE_TABLE_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    ARCHIVE_URI_VARIABLE,
)
RESOURCES = CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
TABLE_URI = f"s3://{BUCKET}/lake/inventory/"
REGION_URI = f"{TABLE_URI}region=us/"
OBJECT_URI = inventory_key().uri
MISSING_URI = inventory_key("missing.parquet").uri
NON_ASCII_URI = f"{REGION_URI}café.parquet"
STRAY_ELSEWHERE_URI = f"s3://{BUCKET}/elsewhere/other.parquet"
OTHER_BUCKET_URI = "s3://example-other/lake/inventory/region=us/part-0.parquet"
BLANK_FLAGS = ("", "   ", "\t\n")
NON_ASCII_FILE_NAME = "missing-café-日本.json"
CORRELATION_ID_COUNT = 1000

HELP_ARGUMENTS = (
    pytest.param(("--json", "--help"), id="json-before-top-level-help"),
    pytest.param(("--help", "--json"), id="json-after-top-level-help"),
    pytest.param(("validate", "--json", "--help"), id="validate-json-before-help"),
    pytest.param(("validate", "--help", "--json"), id="validate-json-after-help"),
    pytest.param(("explain", "--json", "--help"), id="explain-json-before-help"),
)
USAGE_FAILURES = (
    pytest.param((), id="no-arguments"),
    pytest.param(("frobnicate",), id="unknown-command"),
    pytest.param(("",), id="empty-command"),
    pytest.param(("validate",), id="missing-config"),
    pytest.param(("validate", "crawlio.config.json", "--offline"), id="foreign-option"),
    pytest.param(
        ("validate", "crawlio.config.json", "--log-level", "info"), id="lowercase-level"
    ),
    pytest.param(
        ("--json", "validate", "crawlio.config.json"), id="json-before-the-command"
    ),
    pytest.param(
        ("--log-level", "INFO", "validate", "crawlio.config.json"),
        id="level-before-the-command",
    ),
)
NOT_S3_ARCHIVES = (
    pytest.param("example-lake/archive/", id="no-scheme"),
    pytest.param("/var/archive/", id="local-path"),
    pytest.param("file:///archive/", id="file-scheme"),
    pytest.param("https://example-lake/archive/", id="https-scheme"),
    pytest.param("S3://example-lake/archive/", id="uppercase-scheme"),
    pytest.param("s3://", id="nothing-after-the-scheme"),
    pytest.param("s3:///archive/", id="no-bucket"),
    pytest.param("s3://Example_Lake/archive/", id="invalid-bucket-name"),
)
UNUSABLE_TABLE_NAMES = (
    pytest.param("crawlio-state ", id="trailing-space"),
    pytest.param("crawlio-state\n", id="trailing-newline"),
    pytest.param("crawlio/state", id="slash"),
    pytest.param("ab", id="too-short"),
    pytest.param("s" * 256, id="too-long"),
)
LOOKUP_FREE_KEYS = (
    pytest.param(f"{REGION_URI}_SUCCESS", "hidden", id="hidden-file"),
    pytest.param(REGION_URI, "hidden", id="directory-marker"),
    pytest.param(
        f"{TABLE_URI}top.parquet", "layout_violation", id="outside-the-partition-layout"
    ),
    pytest.param(
        f"{REGION_URI}nested/part-0.parquet",
        "layout_violation",
        id="below-the-partition-directory",
    ),
    pytest.param(STRAY_ELSEWHERE_URI, "untracked", id="elsewhere-in-the-bucket"),
    pytest.param(OTHER_BUCKET_URI, "untracked", id="other-bucket"),
)
OFFLINE_CHOICES = (
    pytest.param((), id="online"),
    pytest.param(("--offline",), id="offline"),
)


def write_config_bytes(directory: Path, body: bytes) -> Path:
    path = directory / "crawlio.config.json"
    path.write_bytes(body)

    return path


def empty_file(directory: Path) -> Path:
    return write_config_bytes(directory, b"")


def undecodable_file(directory: Path) -> Path:
    return write_config_bytes(directory, b'{"deployment": "\xff\xfe"}')


def tableless_file(directory: Path) -> Path:
    document = config_document()
    document["tables"] = []

    return write_config(directory, document)


def missing_file(directory: Path) -> Path:
    return directory / "missing.json"


def directory_path(directory: Path) -> Path:
    return directory


UNUSABLE_INPUTS = (
    pytest.param(empty_file, id="empty-file"),
    pytest.param(undecodable_file, id="not-utf8"),
    pytest.param(tableless_file, id="no-tables"),
    pytest.param(missing_file, id="missing-file"),
    pytest.param(directory_path, id="directory"),
)


def logged_messages_of(stderr: StringIO) -> list[str]:
    return CliRun(0, "", stderr.getvalue()).logged_messages


def chatty_run(path: Path, stderr: StringIO, *options: str) -> CliRun:
    stdout = StringIO()

    exit_code = main(
        ["validate", str(path), *options],
        environment=ChattyEnvironment(new_memory_ports()),
        stdout=stdout,
        stderr=stderr,
    )

    return CliRun(exit_code, stdout.getvalue(), stderr.getvalue())


class TestHelp:
    @pytest.mark.parametrize("arguments", HELP_ARGUMENTS)
    def test_prints_the_help_as_text_even_with_the_json_flag(
        self, arguments: tuple[str, ...]
    ) -> None:
        run = run_cli(*arguments)

        assert run.exit_code == 0
        assert run.stdout.startswith("usage: crawlio")
        assert run.stderr == ""


class TestUsageErrors:
    @pytest.mark.parametrize("arguments", USAGE_FAILURES)
    def test_returns_two_with_the_usage_on_the_injected_stderr(
        self, arguments: tuple[str, ...]
    ) -> None:
        run = run_cli(*arguments)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith("usage: crawlio")

    @pytest.mark.parametrize("arguments", USAGE_FAILURES)
    def test_writes_nothing_to_the_process_streams(
        self, arguments: tuple[str, ...], capsys: pytest.CaptureFixture[str]
    ) -> None:
        run_cli(*arguments)

        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")

    @pytest.mark.parametrize("arguments", USAGE_FAILURES)
    def test_leaves_the_logging_handlers_alone(
        self, arguments: tuple[str, ...]
    ) -> None:
        handlers_before = logging.getLogger().handlers[:]

        run_cli(*arguments)

        assert logging.getLogger().handlers == handlers_before

    def test_names_the_missing_command_when_called_without_arguments(self) -> None:
        run = run_cli()

        assert "required: command" in run.stderr

    def test_rejects_a_lowercase_log_level_and_lists_the_accepted_names(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(write_config(tmp_path)), "--log-level", "info")

        assert run.exit_code == 2
        assert "invalid choice: 'info'" in run.stderr
        assert "DEBUG, INFO, WARNING, ERROR, CRITICAL" in run.stderr

    def test_does_not_fall_back_to_the_process_arguments_for_an_empty_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = write_config(tmp_path)
        monkeypatch.setattr(sys, "argv", ["crawlio", "validate", str(path)])
        stdout = StringIO()

        exit_code = main([], environment=memory_environment(), stdout=stdout)

        assert exit_code == 2
        assert stdout.getvalue() == ""

    def test_accepts_the_arguments_as_a_tuple(self, tmp_path: Path) -> None:
        stdout = StringIO()

        exit_code = main(
            ("validate", str(write_config(tmp_path))),
            environment=memory_environment(),
            stdout=stdout,
            stderr=StringIO(),
        )

        assert exit_code == 0
        assert stdout.getvalue().splitlines() == VALID_LINES


class TestValidateInputs:
    def test_accepts_a_config_that_starts_with_a_byte_order_mark(
        self, tmp_path: Path
    ) -> None:
        document = write_config(tmp_path).read_bytes()
        path = write_config_bytes(tmp_path, b"\xef\xbb\xbf" + document)

        run = run_cli("validate", str(path))

        assert run.exit_code == 0
        assert run.stdout_lines == VALID_LINES

    def test_refuses_an_empty_file_as_a_document_that_is_not_json(
        self, tmp_path: Path
    ) -> None:
        run = run_cli("validate", str(empty_file(tmp_path)))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert len(run.stderr_lines) == 1
        assert run.stderr_lines[0].startswith("document: invalid JSON")

    def test_refuses_a_file_that_is_not_utf8_naming_its_path(
        self, tmp_path: Path
    ) -> None:
        path = undecodable_file(tmp_path)

        run = run_cli("validate", str(path))

        assert run.exit_code == 1
        assert len(run.stderr_lines) == 1
        assert run.stderr_lines[0].startswith(
            f"crawlio validate: config {path} is not valid UTF-8"
        )

    def test_refuses_a_config_without_tables(self, tmp_path: Path) -> None:
        run = run_cli("validate", str(tableless_file(tmp_path)))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert len(run.stderr_lines) == 1
        assert run.stderr_lines[0].startswith("tables: ")

    @pytest.mark.parametrize("make_input", UNUSABLE_INPUTS)
    def test_reports_every_unusable_input_as_one_json_line(
        self, tmp_path: Path, make_input: Callable[[Path], Path]
    ) -> None:
        run = run_cli("validate", str(make_input(tmp_path)), "--json")

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout.endswith("\n")
        assert len(run.stdout_lines) == 1
        assert run.report()["ok"] is False
        assert run.report()["command"] == "validate"

    def test_keeps_the_text_of_a_non_ascii_path_in_the_text_refusal(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / NON_ASCII_FILE_NAME

        run = run_cli("validate", str(missing))

        assert run.exit_code == 1
        assert run.stderr.startswith(
            f"crawlio validate: cannot read config file {missing}"
        )

    def test_escapes_a_non_ascii_path_so_the_json_line_stays_ascii(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / NON_ASCII_FILE_NAME

        run = run_cli("validate", str(missing), "--json")

        assert run.stdout.isascii()
        assert len(run.stdout_lines) == 1
        assert str(missing) in str(run.reported_error()["message"])

    def test_refuses_an_s3_uri_with_an_invalid_bucket_name_as_an_unreadable_object(
        self,
    ) -> None:
        run = run_cli("validate", "s3://Example_Lake/config/crawlio.config.json")

        assert run.exit_code == 1
        assert run.stderr.startswith("crawlio validate: cannot read config object")

    def test_writes_nothing_to_stdout_when_a_bug_propagates_in_json_mode(
        self,
    ) -> None:
        stdout = StringIO()

        with pytest.raises(RuntimeError):
            main(
                ["validate", "example.json", "--json"],
                environment=FailingEnvironment(RuntimeError("a bug")),
                stdout=stdout,
                stderr=StringIO(),
            )

        assert stdout.getvalue() == ""


class TestExplainEdges:
    @pytest.fixture
    def catalog(self) -> CatalogLookups:
        return CatalogLookups()

    @pytest.fixture
    def environment(self, catalog: CatalogLookups) -> MemoryCliEnvironment:
        memory = new_memory_ports()
        memory.catalog = catalog
        create_inventory_table(memory, inventory_config())
        put_inventory_object(memory)

        return memory_environment(memory)

    @pytest.fixture
    def config_path(self, tmp_path: Path) -> str:
        return str(write_config(tmp_path))

    @pytest.mark.parametrize("offline", OFFLINE_CHOICES)
    @pytest.mark.parametrize(("key", "resolution"), LOOKUP_FREE_KEYS)
    def test_explains_a_key_that_needs_no_object_store_lookup(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        key: str,
        resolution: str,
        offline: tuple[str, ...],
    ) -> None:
        run = run_cli("explain", config_path, key, *offline, environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.stdout_lines[:2] == [f"object: {key}", f"resolution: {resolution}"]

    @pytest.mark.parametrize(("key", "resolution"), LOOKUP_FREE_KEYS)
    def test_never_asks_the_catalog_about_a_key_it_cannot_decide_on(
        self,
        catalog: CatalogLookups,
        environment: MemoryCliEnvironment,
        config_path: str,
        key: str,
        resolution: str,
    ) -> None:
        run_cli("explain", config_path, key, environment=environment)

        assert catalog.tables_asked_for == []

    def test_explains_an_untracked_key_the_same_online_and_offline(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        online = run_cli(
            "explain", config_path, OTHER_BUCKET_URI, environment=environment
        )
        offline = run_cli(
            "explain",
            config_path,
            OTHER_BUCKET_URI,
            "--offline",
            environment=environment,
        )

        assert online.stdout_lines == offline.stdout_lines

    def test_refuses_a_missing_object_offline_without_asking_the_catalog(
        self,
        catalog: CatalogLookups,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "explain", config_path, MISSING_URI, "--offline", environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio explain: {MISSING_URI} was not found in the object store\n"
        )
        assert catalog.tables_asked_for == []

    def test_escapes_a_non_ascii_key_so_the_json_line_stays_ascii(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "explain", config_path, NON_ASCII_URI, "--json", environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout.isascii()
        assert len(run.stdout_lines) == 1
        assert run.reported_error()["message"] == (
            f"{NON_ASCII_URI} was not found in the object store"
        )

    def test_keeps_the_json_error_of_a_multi_line_message_on_one_line(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        invalid = write_config_text(tmp_path, "{}")

        run = run_cli(
            "explain", str(invalid), OBJECT_URI, "--json", environment=environment
        )

        assert "\n" in str(run.reported_error()["message"])
        assert len(run.stdout_lines) == 1


class TestLoggingEdges:
    def test_keeps_stdout_clean_while_a_warning_is_logged_by_default(
        self, tmp_path: Path
    ) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert run.stdout_lines == VALID_LINES
        assert run.logged_messages == [WARNING_MESSAGE]

    def test_keeps_one_json_line_on_stdout_while_a_warning_is_logged_by_default(
        self, tmp_path: Path
    ) -> None:
        run = run_cli(
            "validate",
            str(write_config(tmp_path)),
            "--json",
            environment=ChattyEnvironment(new_memory_ports()),
        )

        assert len(run.stdout_lines) == 1
        assert run.report()["ok"] is True
        assert run.logged_messages == [WARNING_MESSAGE]

    def test_logs_each_run_once_when_main_runs_twice_into_one_stream(
        self, tmp_path: Path
    ) -> None:
        path = write_config(tmp_path)
        stderr = StringIO()

        chatty_run(path, stderr)
        chatty_run(path, stderr)

        assert logged_messages_of(stderr) == [WARNING_MESSAGE, WARNING_MESSAGE]

    def test_installs_a_single_root_handler_however_many_runs(
        self, tmp_path: Path
    ) -> None:
        path = write_config(tmp_path)

        for _ in range(3):
            chatty_run(path, StringIO())

        assert len(logging.getLogger().handlers) == 1

    def test_stops_writing_to_the_stream_of_an_earlier_run(
        self, tmp_path: Path
    ) -> None:
        path = write_config(tmp_path)
        earlier, later = StringIO(), StringIO()
        chatty_run(path, earlier)
        earlier_output = earlier.getvalue()

        chatty_run(path, later)

        assert earlier.getvalue() == earlier_output
        assert logged_messages_of(later) == [WARNING_MESSAGE]

    def test_applies_the_log_level_of_each_run_on_its_own(self, tmp_path: Path) -> None:
        path = write_config(tmp_path)
        verbose, default = StringIO(), StringIO()

        chatty_run(path, verbose, "--log-level", "DEBUG")
        chatty_run(path, default)

        assert logged_messages_of(verbose) == [
            DEBUG_MESSAGE,
            INFO_MESSAGE,
            WARNING_MESSAGE,
        ]
        assert logged_messages_of(default) == [WARNING_MESSAGE]


class TestCliResourcesEdges:
    @pytest.mark.parametrize("blank", BLANK_FLAGS)
    def test_reports_a_blank_flag_as_a_missing_resource(self, blank: str) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve({}, blank, blank, blank)

        assert raised.value.problems == tuple(
            f"{variable} is required" for variable in RESOURCE_VARIABLES
        )

    @pytest.mark.parametrize("blank", BLANK_FLAGS)
    def test_reports_only_the_blank_flag_when_the_other_flags_are_usable(
        self, blank: str
    ) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve({}, "state-table", blank, "s3://example-lake/archive/")

        assert raised.value.problems == (f"{OBJECTS_TABLE_VARIABLE} is required",)

    @pytest.mark.parametrize("name", UNUSABLE_TABLE_NAMES)
    def test_rejects_an_unusable_table_name_given_as_a_flag(self, name: str) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve(
                {}, name, "objects-table", "s3://example-lake/archive/"
            )

        [problem] = raised.value.problems
        assert STATE_TABLE_VARIABLE in problem
        assert repr(name) in problem

    def test_reports_an_invalid_flag_even_when_the_environment_value_is_usable(
        self,
    ) -> None:
        environment = {
            STATE_TABLE_VARIABLE: "environment-state",
            OBJECTS_TABLE_VARIABLE: "environment-objects",
            ARCHIVE_URI_VARIABLE: "s3://environment-lake/archive/",
        }

        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve(environment, "x", None, None)

        [problem] = raised.value.problems
        assert STATE_TABLE_VARIABLE in problem

    @pytest.mark.parametrize("uri", NOT_S3_ARCHIVES)
    def test_rejects_an_archive_that_is_not_an_s3_location(self, uri: str) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve({}, "state-table", "objects-table", uri)

        [problem] = raised.value.problems
        assert ARCHIVE_URI_VARIABLE in problem
        assert repr(uri) in problem

    @pytest.mark.parametrize(
        ("uri", "expected"),
        [
            pytest.param(
                "s3://example-lake/archive",
                S3Location("example-lake", "archive/"),
                id="no-trailing-slash",
            ),
            pytest.param(
                "s3://example-lake/crawlio/archive",
                S3Location("example-lake", "crawlio/archive/"),
                id="nested-no-trailing-slash",
            ),
            pytest.param(
                "s3://example-lake", S3Location("example-lake", ""), id="bucket-only"
            ),
        ],
    )
    def test_normalises_an_archive_prefix_like_the_runtime_settings(
        self, uri: str, expected: S3Location
    ) -> None:
        resources = CliResources.resolve({}, "state-table", "objects-table", uri)

        assert resources.archive == expected

    def test_reads_the_environment_when_asked_rather_than_when_built(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        environment = AwsCliEnvironment(os.environ)
        monkeypatch.setenv(STATE_TABLE_VARIABLE, "late-state")
        monkeypatch.setenv(OBJECTS_TABLE_VARIABLE, "late-objects")
        monkeypatch.setenv(ARCHIVE_URI_VARIABLE, "s3://late-lake/archive/")

        resources = environment.resources(None, None, None)

        assert resources == CliResources(
            "late-state", "late-objects", S3Location("late-lake", "archive/")
        )


class TestCorrelationIds:
    def test_never_repeats_an_aws_correlation_id(self) -> None:
        environment = AwsCliEnvironment({})

        correlation_ids = {
            environment.correlation_id() for _ in range(CORRELATION_ID_COUNT)
        }

        assert len(correlation_ids) == CORRELATION_ID_COUNT

    def test_never_repeats_an_aws_correlation_id_across_environments(self) -> None:
        first, second = AwsCliEnvironment({}), AwsCliEnvironment({})

        assert first.correlation_id() != second.correlation_id()

    def test_counts_memory_correlation_ids_per_environment(self) -> None:
        first = MemoryCliEnvironment(new_memory_ports())
        second = MemoryCliEnvironment(new_memory_ports())

        correlation_ids = [
            first.correlation_id(),
            second.correlation_id(),
            first.correlation_id(),
            second.correlation_id(),
        ]

        assert correlation_ids == ["cli-1", "cli-1", "cli-2", "cli-2"]

    def test_counts_only_the_correlation_ids_that_are_requested(self) -> None:
        environment = MemoryCliEnvironment(new_memory_ports())

        environment.catalog_ports(offline=False)
        environment.full_ports(RESOURCES)
        environment.table_versions()

        assert environment.correlation_id() == "cli-1"


class TestAwsEnvironmentClients:
    @pytest.fixture
    def lake(self) -> Iterator[MotoLake]:
        with mock_aws():
            yield MotoLake.create(new_session(), runtime_settings())

    def test_builds_only_the_s3_client_for_an_offline_catalog(self) -> None:
        session = new_session()
        created = CreatedClients(session)
        environment = AwsCliEnvironment(
            runtime_environment(), CountingSessions(session)
        )

        environment.catalog_ports(offline=True)

        assert created.services == ["s3"]

    def test_builds_the_s3_and_glue_clients_for_an_online_catalog(self) -> None:
        session = new_session()
        created = CreatedClients(session)
        environment = AwsCliEnvironment(
            runtime_environment(), CountingSessions(session)
        )

        environment.catalog_ports(offline=False)

        assert sorted(created.services) == ["glue", "s3"]

    def test_builds_only_the_s3_client_to_read_a_config_object(
        self, lake: MotoLake
    ) -> None:
        session = new_session()
        created = CreatedClients(session)
        environment = AwsCliEnvironment(
            runtime_environment(), CountingSessions(session)
        )
        lake.put_config(config_document())

        environment.read_config(ObjectKey(BUCKET, CONFIG_KEY))

        assert created.services == ["s3"]

    def test_validates_a_config_object_end_to_end(self, lake: MotoLake) -> None:
        lake.put_config(config_document())
        environment = AwsCliEnvironment(runtime_environment(), CountingSessions())

        run = run_cli("validate", CONFIG_URI, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == VALID_LINES

    def test_refuses_a_missing_config_object_end_to_end(self, lake: MotoLake) -> None:
        environment = AwsCliEnvironment(runtime_environment(), CountingSessions())

        run = run_cli("validate", CONFIG_URI, environment=environment)

        assert run.exit_code == 1
        assert run.stderr == (
            f"crawlio validate: cannot read config object {CONFIG_URI}: NoSuchKey\n"
        )

    def test_wires_the_eventbridge_sink_to_the_environment_client(
        self, lake: MotoLake
    ) -> None:
        environment = AwsCliEnvironment(runtime_environment(), CountingSessions())
        sink = environment.full_ports(RESOURCES).eventbridge_sink(
            event_bus_config(BUS_NAME)
        )

        result = sink.publish([stray_object_envelope()])

        assert result.all_accepted

    def test_wires_the_log_sink_to_the_events_logger(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        environment = AwsCliEnvironment(runtime_environment(), CountingSessions())
        sink = environment.full_ports(RESOURCES).log_sink(log_sink_config())
        envelope = stray_object_envelope()

        with caplog.at_level(logging.INFO, logger=EVENTS_LOGGER_NAME):
            result = sink.publish([envelope])

        assert result.all_accepted
        assert [
            record.getMessage()
            for record in caplog.records
            if record.name == EVENTS_LOGGER_NAME
        ] == [json.dumps(envelope.to_dict(), separators=(",", ":"))]
