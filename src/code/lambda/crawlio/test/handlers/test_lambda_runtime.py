import codecs
import importlib.metadata
import io
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import NoRegionError
from crawlio.adapters.aws.deadline_guard import INVOCATION_RESERVE
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.deadline import ClockDeadline
from crawlio.adapters.system.embedded_metrics import (
    METRICS_LOGGER_NAME,
    EmbeddedMetrics,
)
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.metrics import MetricName
from crawlio.config.errors import ConfigError
from crawlio.handlers.aws_runtime import EVENTS_LOGGER_NAME
from crawlio.handlers.config_source import ConfigSourceError
from crawlio.handlers.ingest import IngestEventError
from crawlio.handlers.ingest import handler as ingest_handler
from crawlio.handlers.invocation_deadline import NO_DEADLINE, CurrentDeadline
from crawlio.handlers.lambda_runtime import (
    LAMBDA_RUNTIME,
    UNKNOWN_VERSION,
    InstalledVersion,
    LambdaContext,
    LambdaRuntimeBuilder,
    LazyRuntime,
)
from crawlio.handlers.reconcile import (
    ReconcileInputError,
    apply_partition,
    list_tables,
    plan_table,
    summarize_run,
)
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    CONFIG_URI_VARIABLE,
    DRY_RUN_VARIABLE,
    LOG_LEVEL_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
    LogLevel,
    RuntimeSettingsError,
)
from crawlio.ports.deadline import InvocationDeadline
from crawlio.ports.errors import TransientError
from moto import mock_aws

from ..adapters.aws.conftest import REGION
from .aws_fixtures import (
    CONFIG_FILE_VARIABLE,
    CONFIG_KEY,
    CONFIG_URI,
    EXAMPLE_ACCESS_KEY_ID,
    EXAMPLE_SESSION_TOKEN,
    REGION_VARIABLE,
    STATE_TABLE,
    BusInbox,
    MotoLake,
    RequestedOperations,
    environment_region_session,
    new_session,
    runtime_environment,
    runtime_settings,
)
from .lambda_fixtures import CountingLambdaContext, FakeLambdaContext
from .runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BUCKET,
    BUS_NAME,
    CUSTOMERS,
    DEPLOYMENT,
    INVENTORY,
    NOW,
    OTHER_BUS_NAME,
    OTHER_DATABASE,
    RATES,
    config_document,
    created_event,
    event_bus_sink,
    inventory_config,
    log_sink,
    new_memory_ports,
    table_entry,
)

READY_MESSAGE = "crawlio runtime ready"
BUILDER_LOGGER_NAME = "crawlio.handlers.lambda_runtime"
CRAWLIO_ROOT_LOGGER_NAME = "crawlio"
CRAWLIO_PROBE_LOGGER_NAME = "crawlio.example.probe"
THIRD_PARTY_PROBE_LOGGER_NAME = "thirdparty.probe"
HANDLER_LOGGER_NAME = "example.handler"
LOG_LEVELS = list(LogLevel)
WHITESPACE_DISTRIBUTION_NAMES = [" ", "\t", " \n "]
ABSENT_DISTRIBUTION = "example-absent-distribution"
EXPORT_PREFIX = "exports/crawlio/"
EXPORT_NAME = "snapshots/change-1.json.gz"
EXPORT_BYTES = b"exported snapshot"
BOOTSTRAP_EVOLUTION = {"preset": "additive", "bootstrap": True}
INVENTORY_AND_RATES = config_document(
    tables=[table_entry(INVENTORY), table_entry(RATES)]
)
WITH_A_SHADOW_TABLE = config_document(
    tables=[
        table_entry(INVENTORY),
        table_entry(RATES, mode="shadow", database=OTHER_DATABASE),
        table_entry(CUSTOMERS),
    ]
)
AWKWARD_CONFIG_KEY = "config/crawlio é config.json"
MISSING_TABLE = "example-missing-table"
DEADLINE_OPERATION = "deadline"
NO_TIME = timedelta(0)
UNLIMITED = timedelta.max
PLENTY_OF_TIME = timedelta(minutes=5)
PLENTY_OF_MILLISECONDS = 300_000
FIRST_INVOCATION_MILLISECONDS = 90_000
SECOND_INVOCATION_MILLISECONDS = 45_000
FIRST_INVOCATION_TIME = timedelta(milliseconds=FIRST_INVOCATION_MILLISECONDS)
SECOND_INVOCATION_TIME = timedelta(milliseconds=SECOND_INVOCATION_MILLISECONDS)
RESERVE_MILLISECONDS = INVOCATION_RESERVE // timedelta(milliseconds=1)
MANY_INVOCATIONS = 25
NO_TIME_LEFT_MILLISECONDS = [
    pytest.param(0, id="zero"),
    pytest.param(-1, id="one-millisecond-over"),
    pytest.param(-PLENTY_OF_MILLISECONDS, id="a-whole-timeout-over"),
]
NOT_A_MAPPING = json.loads("[]")
REJECTED_EVENT_ERRORS = (IngestEventError, ReconcileInputError)
EntryPoint = Callable[[Mapping[str, object], LambdaContext], object]
ENTRY_POINTS = [
    pytest.param(ingest_handler, id="ingest"),
    pytest.param(list_tables, id="list_tables"),
    pytest.param(plan_table, id="plan_table"),
    pytest.param(apply_partition, id="apply_partition"),
    pytest.param(summarize_run, id="summarize_run"),
]
BUS_NAMES = (BUS_NAME, OTHER_BUS_NAME)
CRAWLIO_VARIABLES = (
    CONFIG_URI_VARIABLE,
    STATE_TABLE_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    ARCHIVE_URI_VARIABLE,
    DRY_RUN_VARIABLE,
    LOG_LEVEL_VARIABLE,
)
BROKEN_ENVIRONMENTS = [
    pytest.param({}, id="empty"),
    pytest.param(runtime_environment({DRY_RUN_VARIABLE: "maybe"}), id="dry-run"),
    pytest.param(runtime_environment({STATE_TABLE_VARIABLE: ""}), id="state-table"),
]
INVALID_CONFIG_TEXT = '{"version": 1}'
IMPORT_SCRIPT = (
    "from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME;"
    "print(type(LAMBDA_RUNTIME).__name__)"
)
IMPORT_SIDE_EFFECTS_SCRIPT = (
    "import json, logging, boto3;"
    "from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME;"
    "root = logging.getLogger();"
    "print(json.dumps({'handlers': len(root.handlers), 'level': root.level,"
    " 'default_session': boto3.DEFAULT_SESSION is None}))"
)


@dataclass(frozen=True, slots=True)
class LoggerState:
    level: int
    handlers: tuple[logging.Handler, ...]
    propagate: bool
    disabled: bool

    @classmethod
    def of(cls, logger: logging.Logger) -> LoggerState:
        return cls(
            logger.level, tuple(logger.handlers), logger.propagate, logger.disabled
        )

    def apply_to(self, logger: logging.Logger) -> None:
        logger.setLevel(self.level)
        logger.handlers[:] = self.handlers
        logger.propagate = self.propagate
        logger.disabled = self.disabled


UNTOUCHED_LOGGER = LoggerState(logging.NOTSET, (), True, False)


def named_loggers() -> dict[str, logging.Logger]:
    return {
        name: logger
        for name, logger in logging.root.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }


@contextmanager
def restored_root_logger() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    root_state = LoggerState.of(root)
    states = {name: LoggerState.of(logger) for name, logger in named_loggers().items()}
    try:
        yield root
    finally:
        for name, logger in named_loggers().items():
            states.get(name, UNTOUCHED_LOGGER).apply_to(logger)
        root_state.apply_to(root)


class ColdStart:
    def __init__(
        self,
        environment: Mapping[str, str],
        version: InstalledVersion | None = None,
        session_source: Callable[[], boto3.Session] = new_session,
    ) -> None:
        self.log_stream = io.StringIO()
        self.session_requests = 0
        self._session_source = session_source
        self.builder = LambdaRuntimeBuilder(
            environment, self._new_session, self.log_stream, version
        )

    def build(self, deadline: InvocationDeadline = NO_DEADLINE) -> CrawlioRuntime:
        with restored_root_logger():
            return self.builder.build(deadline)

    def log_lines(self) -> list[str]:
        return self.log_stream.getvalue().splitlines()

    def entries(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.log_lines()]

    def entries_of(self, logger_name: str) -> list[dict[str, object]]:
        return [entry for entry in self.entries() if entry["logger"] == logger_name]

    def ready_entries(self) -> list[dict[str, object]]:
        return [entry for entry in self.entries() if entry["message"] == READY_MESSAGE]

    def logged_envelope_ids(self) -> list[str]:
        return sorted(
            json.loads(str(entry["message"]))["id"]
            for entry in self.entries_of(EVENTS_LOGGER_NAME)
        )

    def _new_session(self) -> boto3.Session:
        self.session_requests += 1

        return self._session_source()


class RuntimeFactory:
    def __init__(self, failures_before_success: int = 0) -> None:
        self.build_count = 0
        self.deadlines: list[InvocationDeadline] = []
        self.time_left_at_build: list[timedelta] = []
        self._failures_before_success = failures_before_success

    def __call__(self, deadline: InvocationDeadline) -> CrawlioRuntime:
        self.build_count += 1
        self.deadlines.append(deadline)
        self.time_left_at_build.append(deadline.remaining())
        if self.build_count <= self._failures_before_success:
            raise ConfigSourceError("config unavailable")

        return new_memory_ports().runtime(inventory_config())


def deadline_with(time_left: timedelta) -> InvocationDeadline:
    return ClockDeadline(ManualClock(NOW), NOW + time_left)


def exporting_environment() -> dict[str, str]:
    return runtime_environment(
        {ARCHIVE_URI_VARIABLE: f"s3://example-lake/{EXPORT_PREFIX}"}
    )


def write_local_config(directory: Path, document: Mapping[str, object]) -> Path:
    path = directory / "crawlio.config.json"
    path.write_text(json.dumps(document))

    return path


def environment_without_crawlio_variables() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("CRAWLIO_")
    }


@dataclass(frozen=True, slots=True)
class Delivery:
    level: LogLevel
    log_text: str
    entries: list[dict[str, object]]
    logged_ids: list[str]
    bus_ids: Mapping[str, list[str]]


def admitted_by_the_allow_list(entry: Mapping[str, object], level: LogLevel) -> bool:
    logger_name = str(entry["logger"])
    if logger_name == EVENTS_LOGGER_NAME:
        return True
    in_crawlio = logger_name == CRAWLIO_ROOT_LOGGER_NAME or logger_name.startswith(
        f"{CRAWLIO_ROOT_LOGGER_NAME}."
    )
    level_numbers = logging.getLevelNamesMapping()
    threshold = level_numbers[level] if in_crawlio else logging.WARNING

    return level_numbers[str(entry["level"])] >= threshold


@pytest.fixture
def lake() -> Iterator[MotoLake]:
    with mock_aws():
        moto_lake = MotoLake.create(new_session(), runtime_settings())
        moto_lake.put_config(INVENTORY_AND_RATES)
        yield moto_lake


@pytest.fixture
def without_region(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(REGION_VARIABLE, raising=False)
    monkeypatch.setenv(CONFIG_FILE_VARIABLE, str(tmp_path / "absent-aws-config"))


@pytest.fixture
def lambda_runtime() -> Iterator[LazyRuntime]:
    LAMBDA_RUNTIME.reset()
    yield LAMBDA_RUNTIME
    LAMBDA_RUNTIME.reset()


class TestInstalledVersion:
    def test_reads_the_installed_crawlio_version(self) -> None:
        version = InstalledVersion().read()

        assert version == importlib.metadata.version("crawlio")

    def test_reads_the_version_of_a_named_distribution(self) -> None:
        version = InstalledVersion("pytest").read()

        assert version == importlib.metadata.version("pytest")

    def test_reports_an_unknown_version_for_a_distribution_that_is_not_installed(
        self,
    ) -> None:
        version = InstalledVersion(ABSENT_DISTRIBUTION).read()

        assert version == UNKNOWN_VERSION

    def test_reports_an_unknown_version_for_an_empty_distribution_name(self) -> None:
        version = InstalledVersion("").read()

        assert version == UNKNOWN_VERSION

    @pytest.mark.parametrize("name", WHITESPACE_DISTRIBUTION_NAMES)
    def test_reports_an_unknown_version_for_a_whitespace_only_distribution_name(
        self, name: str
    ) -> None:
        version = InstalledVersion(name).read()

        assert version == UNKNOWN_VERSION


class TestBuildingFromAnS3Config:
    def test_holds_a_contract_for_every_configured_table(self, lake: MotoLake) -> None:
        runtime = ColdStart(runtime_environment()).build()

        names = [contract.name for contract in runtime.registry.contracts]

        assert names == [INVENTORY, RATES]
        assert runtime.config.deployment == DEPLOYMENT

    def test_creates_one_session(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        cold_start.build()

        assert cold_start.session_requests == 1

    @pytest.mark.parametrize(
        ("overrides", "is_dry_run"),
        [
            pytest.param({}, False, id="by-default"),
            pytest.param({DRY_RUN_VARIABLE: "true"}, True, id="when-enabled"),
            pytest.param({DRY_RUN_VARIABLE: "false"}, False, id="when-disabled"),
        ],
    )
    def test_takes_the_dry_run_flag_from_the_environment(
        self, lake: MotoLake, overrides: Mapping[str, str], is_dry_run: bool
    ) -> None:
        runtime = ColdStart(runtime_environment(overrides)).build()

        assert runtime.dry_run is is_dry_run

    def test_archives_under_the_archive_of_the_environment(
        self, lake: MotoLake
    ) -> None:
        archive_uri = f"s3://example-lake/{EXPORT_PREFIX}"
        runtime = ColdStart(
            runtime_environment({ARCHIVE_URI_VARIABLE: archive_uri})
        ).build()

        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

        stored = lake.read_text(f"{EXPORT_PREFIX}{EXPORT_NAME}")
        assert stored.encode() == EXPORT_BYTES

    def test_reads_time_from_the_system_clock(self, lake: MotoLake) -> None:
        runtime = ColdStart(runtime_environment()).build()
        before = datetime.now(UTC)

        now = runtime.clock.now()

        assert before <= now <= datetime.now(UTC)

    def test_builds_a_runtime_that_ingests_new_objects(self, lake: MotoLake) -> None:
        lake.put_config(config_document(evolution=BOOTSTRAP_EVOLUTION))
        runtime = ColdStart(runtime_environment()).build()
        event = created_event(lake.store_inventory_object())

        outcomes = runtime.ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}

    def test_reads_a_byte_order_marked_config_stored_under_an_awkward_key(
        self, lake: MotoLake
    ) -> None:
        document = json.dumps(INVENTORY_AND_RATES).encode()
        lake.s3.put_object(
            Bucket=BUCKET, Key=AWKWARD_CONFIG_KEY, Body=codecs.BOM_UTF8 + document
        )
        location = f"s3://{BUCKET}/{AWKWARD_CONFIG_KEY}"

        runtime = ColdStart(
            runtime_environment({CONFIG_URI_VARIABLE: location})
        ).build()

        assert runtime.config.deployment == DEPLOYMENT

    def test_calls_aws_only_to_read_the_config(self, lake: MotoLake) -> None:
        session = new_session()
        operations = RequestedOperations(session)
        cold_start = ColdStart(runtime_environment(), session_source=lambda: session)

        cold_start.build()

        assert operations.names == ["s3:GetObject"]

    @pytest.mark.parametrize("variable", [STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE])
    def test_defers_a_missing_dynamodb_table_to_the_first_use(
        self, lake: MotoLake, variable: str
    ) -> None:
        lake.put_config(config_document(evolution=BOOTSTRAP_EVOLUTION))
        runtime = ColdStart(runtime_environment({variable: MISSING_TABLE})).build()
        event = created_event(lake.store_inventory_object())

        outcomes = runtime.ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.RETRY}


class TestBuildingFromALocalConfig:
    def test_holds_a_contract_for_every_configured_table(self, tmp_path: Path) -> None:
        path = write_local_config(tmp_path, INVENTORY_AND_RATES)
        environment = runtime_environment({CONFIG_URI_VARIABLE: str(path)})

        runtime = ColdStart(environment).build()

        names = [contract.name for contract in runtime.registry.contracts]
        assert names == [INVENTORY, RATES]

    def test_calls_no_aws_service(self, tmp_path: Path) -> None:
        session = new_session()
        operations = RequestedOperations(session)
        path = write_local_config(tmp_path, INVENTORY_AND_RATES)
        environment = runtime_environment({CONFIG_URI_VARIABLE: str(path)})

        ColdStart(environment, session_source=lambda: session).build()

        assert operations.names == []


class TestRuntimeReadyLog:
    def test_writes_one_single_line_json_record(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        cold_start.build()

        [entry] = cold_start.ready_entries()
        assert entry["level"] == "INFO"
        assert entry["logger"] == BUILDER_LOGGER_NAME

    def test_reports_the_deployment_the_table_count_and_the_dry_run_flag(
        self, lake: MotoLake
    ) -> None:
        cold_start = ColdStart(runtime_environment({DRY_RUN_VARIABLE: "true"}))

        cold_start.build()

        [entry] = cold_start.ready_entries()
        assert entry["deployment"] == DEPLOYMENT
        assert entry["tables"] == 2
        assert entry["dry_run"] is True

    def test_reports_the_installed_crawlio_version(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        cold_start.build()

        [entry] = cold_start.ready_entries()
        assert entry["crawlio_version"] == importlib.metadata.version("crawlio")

    def test_reports_an_unknown_version_when_crawlio_is_not_installed(
        self, lake: MotoLake
    ) -> None:
        version = InstalledVersion(ABSENT_DISTRIBUTION)
        cold_start = ColdStart(runtime_environment(), version)

        cold_start.build()

        [entry] = cold_start.ready_entries()
        assert entry["crawlio_version"] == UNKNOWN_VERSION

    def test_writes_nothing_but_json_lines(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        cold_start.build()

        assert all(
            isinstance(json.loads(line), dict) for line in cold_start.log_lines()
        )

    def test_is_suppressed_by_a_warning_log_level(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment({LOG_LEVEL_VARIABLE: "WARNING"}))

        cold_start.build()

        assert cold_start.ready_entries() == []

    def test_counts_shadow_tables_among_the_configured_tables(
        self, lake: MotoLake
    ) -> None:
        lake.put_config(WITH_A_SHADOW_TABLE)
        cold_start = ColdStart(runtime_environment())

        cold_start.build()

        [entry] = cold_start.ready_entries()
        assert entry["tables"] == 3

    def test_goes_to_standard_output_when_no_stream_is_given(
        self, lake: MotoLake, capsys: pytest.CaptureFixture[str]
    ) -> None:
        builder = LambdaRuntimeBuilder(runtime_environment(), new_session)

        with restored_root_logger():
            builder.build()

        lines = capsys.readouterr().out.splitlines()
        assert [json.loads(line)["message"] for line in lines] == [READY_MESSAGE]

    def test_is_written_once_per_build_when_built_again(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        with restored_root_logger():
            cold_start.builder.build()
            cold_start.builder.build()

        assert len(cold_start.ready_entries()) == 2


class TestLogLevel:
    def probe_entries(
        self,
        environment: Mapping[str, str],
        logger_name: str,
        record_level: int = logging.DEBUG,
    ) -> list[dict[str, object]]:
        cold_start = ColdStart(environment)

        with restored_root_logger():
            cold_start.builder.build()
            logging.getLogger(logger_name).log(record_level, "probe")

        return cold_start.entries_of(logger_name)

    def test_emits_crawlio_debug_records_when_the_level_is_debug(
        self, lake: MotoLake
    ) -> None:
        environment = runtime_environment({LOG_LEVEL_VARIABLE: "DEBUG"})

        [entry] = self.probe_entries(environment, CRAWLIO_PROBE_LOGGER_NAME)

        assert entry["level"] == "DEBUG"

    def test_drops_crawlio_debug_records_at_the_default_level(
        self, lake: MotoLake
    ) -> None:
        entries = self.probe_entries(runtime_environment(), CRAWLIO_PROBE_LOGGER_NAME)

        assert entries == []

    def test_drops_third_party_debug_records_when_the_level_is_debug(
        self, lake: MotoLake
    ) -> None:
        environment = runtime_environment({LOG_LEVEL_VARIABLE: "DEBUG"})

        entries = self.probe_entries(environment, THIRD_PARTY_PROBE_LOGGER_NAME)

        assert entries == []

    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_keeps_third_party_warnings_at_every_level(
        self, lake: MotoLake, level: LogLevel
    ) -> None:
        environment = runtime_environment({LOG_LEVEL_VARIABLE: str(level)})

        [entry] = self.probe_entries(
            environment, THIRD_PARTY_PROBE_LOGGER_NAME, logging.WARNING
        )

        assert entry["level"] == "WARNING"

    def test_never_writes_the_session_token_when_the_level_is_debug(
        self, lake: MotoLake
    ) -> None:
        cold_start = ColdStart(
            runtime_environment({LOG_LEVEL_VARIABLE: "DEBUG"}),
            session_source=lambda: new_session(session_token=EXAMPLE_SESSION_TOKEN),
        )

        cold_start.build()

        assert EXAMPLE_SESSION_TOKEN not in cold_start.log_stream.getvalue()


class TestDeliveringEvents:
    @pytest.fixture(params=LOG_LEVELS, ids=str)
    def delivery(self, lake: MotoLake, request: pytest.FixtureRequest) -> Delivery:
        level: LogLevel = request.param
        lake.events.create_event_bus(Name=OTHER_BUS_NAME)
        inboxes = {name: BusInbox.create(new_session(), name) for name in BUS_NAMES}
        sinks = [log_sink(), *(event_bus_sink(name) for name in BUS_NAMES)]
        lake.put_config(config_document(sinks=sinks, evolution=BOOTSTRAP_EVOLUTION))
        cold_start = ColdStart(
            runtime_environment({LOG_LEVEL_VARIABLE: str(level)}),
            session_source=lambda: new_session(
                access_key_id=EXAMPLE_ACCESS_KEY_ID, session_token=EXAMPLE_SESSION_TOKEN
            ),
        )
        event = created_event(lake.store_inventory_object())

        with restored_root_logger():
            cold_start.builder.build().ingest.handle_batch([event])

        return Delivery(
            level,
            cold_start.log_stream.getvalue(),
            cold_start.entries(),
            cold_start.logged_envelope_ids(),
            {name: inbox.delivered_envelope_ids() for name, inbox in inboxes.items()},
        )

    def test_logs_one_json_line_for_every_envelope(self, delivery: Delivery) -> None:
        assert len(delivery.logged_ids) == len(BOOTSTRAP_EVENT_TYPES)
        assert len(set(delivery.logged_ids)) == len(delivery.logged_ids)

    @pytest.mark.parametrize("bus_name", BUS_NAMES)
    def test_delivers_every_logged_envelope_to_each_bus(
        self, delivery: Delivery, bus_name: str
    ) -> None:
        assert delivery.bus_ids[bus_name] == delivery.logged_ids

    def test_writes_no_record_that_the_level_or_the_allow_list_excludes(
        self, delivery: Delivery
    ) -> None:
        excluded = [
            entry
            for entry in delivery.entries
            if not admitted_by_the_allow_list(entry, delivery.level)
        ]

        assert excluded == []

    @pytest.mark.parametrize("secret", [EXAMPLE_SESSION_TOKEN, EXAMPLE_ACCESS_KEY_ID])
    def test_never_writes_the_credentials_while_ingesting(
        self, delivery: Delivery, secret: str
    ) -> None:
        assert secret not in delivery.log_text


class TestFailingToBuild:
    @pytest.mark.parametrize("environment", BROKEN_ENVIRONMENTS)
    def test_rejects_an_invalid_environment(
        self, environment: Mapping[str, str]
    ) -> None:
        cold_start = ColdStart(environment)

        with pytest.raises(RuntimeSettingsError):
            cold_start.build()

    @pytest.mark.parametrize("environment", BROKEN_ENVIRONMENTS)
    def test_does_nothing_else_for_an_invalid_environment(
        self, environment: Mapping[str, str]
    ) -> None:
        cold_start = ColdStart(environment)

        with restored_root_logger() as root:
            handlers_before = root.handlers[:]
            with pytest.raises(RuntimeSettingsError):
                cold_start.builder.build()

            assert root.handlers == handlers_before
        assert cold_start.session_requests == 0
        assert cold_start.log_lines() == []

    def test_names_the_location_of_a_config_object_that_does_not_exist(
        self, lake: MotoLake
    ) -> None:
        lake.s3.delete_object(Bucket=BUCKET, Key=CONFIG_KEY)

        with pytest.raises(ConfigSourceError, match=re.escape(CONFIG_URI)):
            ColdStart(runtime_environment()).build()

    def test_names_the_path_of_a_local_config_that_does_not_exist(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "absent.config.json"
        environment = runtime_environment({CONFIG_URI_VARIABLE: str(path)})

        with pytest.raises(ConfigSourceError, match=re.escape(str(path))):
            ColdStart(environment).build()

    def test_rejects_an_invalid_config_document(self, lake: MotoLake) -> None:
        lake.put_text(CONFIG_KEY, INVALID_CONFIG_TEXT)

        with pytest.raises(ConfigError):
            ColdStart(runtime_environment()).build()

    def test_does_not_announce_a_runtime_that_could_not_be_built(
        self, lake: MotoLake
    ) -> None:
        lake.put_text(CONFIG_KEY, INVALID_CONFIG_TEXT)
        cold_start = ColdStart(runtime_environment())

        with pytest.raises(ConfigError):
            cold_start.build()

        assert cold_start.ready_entries() == []

    def test_propagates_a_session_without_a_region(
        self, lake: MotoLake, without_region: None
    ) -> None:
        cold_start = ColdStart(
            runtime_environment(), session_source=environment_region_session
        )

        with pytest.raises(NoRegionError):
            cold_start.build()

        assert cold_start.ready_entries() == []

    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_keeps_json_logging_for_the_failure_a_handler_reports(
        self, lake: MotoLake, level: LogLevel
    ) -> None:
        lake.s3.delete_object(Bucket=BUCKET, Key=CONFIG_KEY)
        cold_start = ColdStart(runtime_environment({LOG_LEVEL_VARIABLE: str(level)}))

        with restored_root_logger():
            with pytest.raises(ConfigSourceError) as failure:
                cold_start.builder.build()
            logging.getLogger(HANDLER_LOGGER_NAME).error(
                "cold start failed", exc_info=failure.value
            )

        [entry] = cold_start.entries_of(HANDLER_LOGGER_NAME)
        assert entry["level"] == "ERROR"
        assert CONFIG_URI in str(entry["exception"])


class TestRecoveringFromAFailedColdStart:
    def test_builds_once_the_missing_config_object_appears(
        self, lake: MotoLake
    ) -> None:
        lake.s3.delete_object(Bucket=BUCKET, Key=CONFIG_KEY)
        cold_start = ColdStart(runtime_environment())
        holder = LazyRuntime(cold_start.build)
        with pytest.raises(ConfigSourceError):
            holder.get()

        lake.put_config(INVENTORY_AND_RATES)
        runtime = holder.get()

        assert runtime.config.deployment == DEPLOYMENT
        assert holder.get() is runtime
        assert cold_start.session_requests == 2

    def test_builds_once_the_environment_is_corrected(self, lake: MotoLake) -> None:
        environment = dict(runtime_environment())
        del environment[STATE_TABLE_VARIABLE]
        cold_start = ColdStart(environment)
        holder = LazyRuntime(cold_start.build)
        with pytest.raises(RuntimeSettingsError):
            holder.get()

        environment[STATE_TABLE_VARIABLE] = STATE_TABLE
        runtime = holder.get()

        assert runtime.config.deployment == DEPLOYMENT
        assert cold_start.session_requests == 1

    def test_builds_once_the_region_is_configured(
        self,
        lake: MotoLake,
        without_region: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cold_start = ColdStart(
            runtime_environment(), session_source=environment_region_session
        )
        holder = LazyRuntime(cold_start.build)
        with pytest.raises(NoRegionError):
            holder.get()

        monkeypatch.setenv(REGION_VARIABLE, REGION)
        runtime = holder.get()

        assert runtime.config.deployment == DEPLOYMENT


class TestLazyRuntime:
    def test_builds_nothing_until_asked_for_the_runtime(self) -> None:
        factory = RuntimeFactory()

        LazyRuntime(factory)

        assert factory.build_count == 0

    def test_builds_the_runtime_on_the_first_get(self) -> None:
        factory = RuntimeFactory()

        runtime = LazyRuntime(factory).get()

        assert isinstance(runtime, CrawlioRuntime)
        assert factory.build_count == 1

    def test_returns_the_same_runtime_on_later_gets(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        first = holder.get()
        second = holder.get()

        assert second is first
        assert factory.build_count == 1

    def test_returns_a_given_runtime_without_building(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        given = new_memory_ports().runtime(inventory_config())

        holder.use(given)

        assert holder.get() is given
        assert factory.build_count == 0

    def test_prefers_a_given_runtime_over_one_it_already_built(self) -> None:
        holder = LazyRuntime(RuntimeFactory())
        holder.get()
        given = new_memory_ports().runtime(inventory_config())

        holder.use(given)

        assert holder.get() is given

    def test_builds_again_after_a_reset(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        first = holder.get()

        holder.reset()
        second = holder.get()

        assert second is not first
        assert factory.build_count == 2

    def test_forgets_a_given_runtime_on_reset(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        given = new_memory_ports().runtime(inventory_config())
        holder.use(given)

        holder.reset()

        assert holder.get() is not given
        assert factory.build_count == 1

    def test_builds_nothing_when_reset_before_the_first_get(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        holder.reset()

        assert factory.build_count == 0

    def test_builds_once_for_gets_that_follow_a_reset_before_the_first_get(
        self,
    ) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        holder.reset()

        first = holder.get()
        second = holder.get()

        assert second is first
        assert factory.build_count == 1

    def test_serves_a_given_runtime_after_a_build_that_failed(self) -> None:
        factory = RuntimeFactory(failures_before_success=1)
        holder = LazyRuntime(factory)
        with pytest.raises(ConfigSourceError):
            holder.get()
        given = new_memory_ports().runtime(inventory_config())

        holder.use(given)

        assert holder.get() is given
        assert factory.build_count == 1

    def test_builds_after_a_reset_that_follows_a_build_that_failed(self) -> None:
        factory = RuntimeFactory(failures_before_success=1)
        holder = LazyRuntime(factory)
        with pytest.raises(ConfigSourceError):
            holder.get()

        holder.reset()

        assert isinstance(holder.get(), CrawlioRuntime)
        assert factory.build_count == 2

    def test_retries_a_build_that_failed(self) -> None:
        factory = RuntimeFactory(failures_before_success=1)
        holder = LazyRuntime(factory)
        with pytest.raises(ConfigSourceError):
            holder.get()

        runtime = holder.get()

        assert isinstance(runtime, CrawlioRuntime)
        assert factory.build_count == 2

    def test_keeps_the_runtime_built_by_a_retry(self) -> None:
        factory = RuntimeFactory(failures_before_success=2)
        holder = LazyRuntime(factory)
        for _ in range(2):
            with pytest.raises(ConfigSourceError):
                holder.get()

        first = holder.get()
        second = holder.get()

        assert second is first
        assert factory.build_count == 3


class TestLazyRuntimeDeadline:
    def test_has_unlimited_time_before_any_invocation_begins(self) -> None:
        holder = LazyRuntime(RuntimeFactory())

        assert holder.deadline.remaining() == UNLIMITED

    def test_passes_its_own_deadline_to_the_build(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        holder.get()

        [built_with] = factory.deadlines
        assert built_with is holder.deadline

    def test_leaves_the_deadline_unlimited_when_the_runtime_is_got_without_beginning(
        self,
    ) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        holder.get()

        assert holder.deadline.remaining() == UNLIMITED
        assert factory.time_left_at_build == [UNLIMITED]

    def test_sets_the_deadline_from_the_context_when_an_invocation_begins(
        self,
    ) -> None:
        holder = LazyRuntime(RuntimeFactory())

        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert holder.deadline.remaining() == FIRST_INVOCATION_TIME

    def test_sets_the_deadline_before_building_the_runtime(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert factory.time_left_at_build == [FIRST_INVOCATION_TIME]

    def test_returns_the_runtime_it_built(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        runtime = holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert runtime is holder.get()
        assert factory.build_count == 1

    def test_builds_once_across_invocations(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)

        first = holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))
        second = holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert second is first
        assert factory.build_count == 1

    def test_updates_the_deadline_on_every_later_invocation(self) -> None:
        holder = LazyRuntime(RuntimeFactory())
        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert holder.deadline.remaining() == SECOND_INVOCATION_TIME

    def test_keeps_one_deadline_slot_across_invocations(self) -> None:
        holder = LazyRuntime(RuntimeFactory())
        slot = holder.deadline

        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))
        holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert holder.deadline is slot

    def test_follows_the_time_the_context_reports_as_the_invocation_goes_on(
        self,
    ) -> None:
        holder = LazyRuntime(RuntimeFactory())
        context = FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS)
        holder.begin(context)

        context.remaining_milliseconds = SECOND_INVOCATION_MILLISECONDS

        assert holder.deadline.remaining() == SECOND_INVOCATION_TIME

    def test_reports_no_time_for_a_context_that_has_run_out(self) -> None:
        holder = LazyRuntime(RuntimeFactory())

        holder.begin(FakeLambdaContext(0))

        assert holder.deadline.remaining() == NO_TIME

    def test_keeps_the_deadline_of_an_invocation_whose_build_failed(self) -> None:
        holder = LazyRuntime(RuntimeFactory(failures_before_success=1))

        with pytest.raises(ConfigSourceError):
            holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert holder.deadline.remaining() == FIRST_INVOCATION_TIME

    def test_retries_a_failed_build_with_the_deadline_of_the_next_invocation(
        self,
    ) -> None:
        factory = RuntimeFactory(failures_before_success=1)
        holder = LazyRuntime(factory)
        with pytest.raises(ConfigSourceError):
            holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        runtime = holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert isinstance(runtime, CrawlioRuntime)
        assert factory.time_left_at_build == [
            FIRST_INVOCATION_TIME,
            SECOND_INVOCATION_TIME,
        ]

    def test_returns_a_given_runtime_when_an_invocation_begins(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        given = new_memory_ports().runtime(inventory_config())
        holder.use(given)

        runtime = holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert runtime is given
        assert factory.build_count == 0

    def test_sets_the_deadline_when_an_invocation_begins_on_a_given_runtime(
        self,
    ) -> None:
        holder = LazyRuntime(RuntimeFactory())
        holder.use(new_memory_ports().runtime(inventory_config()))

        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert holder.deadline.remaining() == FIRST_INVOCATION_TIME

    def test_clears_the_deadline_on_reset(self) -> None:
        holder = LazyRuntime(RuntimeFactory())
        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        holder.reset()

        assert holder.deadline.remaining() == UNLIMITED

    def test_builds_again_after_a_reset_with_the_deadline_of_the_next_invocation(
        self,
    ) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))
        holder.reset()

        holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert factory.time_left_at_build == [
            FIRST_INVOCATION_TIME,
            SECOND_INVOCATION_TIME,
        ]

    @pytest.mark.parametrize("milliseconds", NO_TIME_LEFT_MILLISECONDS)
    def test_reports_no_time_for_a_context_whose_time_is_not_positive(
        self, milliseconds: int
    ) -> None:
        holder = LazyRuntime(RuntimeFactory())

        holder.begin(FakeLambdaContext(milliseconds))

        assert holder.deadline.remaining() == NO_TIME

    def test_keeps_the_deadline_of_a_failed_invocation_for_a_get_without_beginning(
        self,
    ) -> None:
        factory = RuntimeFactory(failures_before_success=1)
        holder = LazyRuntime(factory)
        with pytest.raises(ConfigSourceError):
            holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        holder.get()

        assert factory.time_left_at_build == [
            FIRST_INVOCATION_TIME,
            FIRST_INVOCATION_TIME,
        ]

    def test_retries_the_build_on_every_begin_until_one_succeeds(self) -> None:
        factory = RuntimeFactory(failures_before_success=2)
        holder = LazyRuntime(factory)
        for milliseconds in (
            FIRST_INVOCATION_MILLISECONDS,
            SECOND_INVOCATION_MILLISECONDS,
        ):
            with pytest.raises(ConfigSourceError):
                holder.begin(FakeLambdaContext(milliseconds))

        holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))
        holder.begin(FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS))

        assert factory.time_left_at_build == [
            FIRST_INVOCATION_TIME,
            SECOND_INVOCATION_TIME,
            FIRST_INVOCATION_TIME,
        ]

    def test_forgets_the_runtime_and_the_deadline_together_on_reset(self) -> None:
        factory = RuntimeFactory()
        holder = LazyRuntime(factory)
        first = holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        holder.reset()
        second = holder.get()

        assert second is not first
        assert factory.time_left_at_build == [FIRST_INVOCATION_TIME, UNLIMITED]

    def test_clears_the_deadline_of_an_invocation_whose_build_failed_on_reset(
        self,
    ) -> None:
        holder = LazyRuntime(RuntimeFactory(failures_before_success=1))
        with pytest.raises(ConfigSourceError):
            holder.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        holder.reset()

        assert holder.deadline.remaining() == UNLIMITED


class TestColdStartDeadline:
    def test_reads_the_config_while_time_is_left(self, lake: MotoLake) -> None:
        cold_start = ColdStart(runtime_environment())

        runtime = cold_start.build(deadline_with(PLENTY_OF_TIME))

        assert runtime.config.deployment == DEPLOYMENT

    def test_refuses_to_read_the_config_once_the_deadline_has_expired(
        self, lake: MotoLake
    ) -> None:
        cold_start = ColdStart(runtime_environment())

        with pytest.raises(TransientError) as refusal:
            cold_start.build(deadline_with(NO_TIME))

        assert refusal.value.operation == DEADLINE_OPERATION
        assert cold_start.ready_entries() == []

    def test_gives_the_clients_of_the_runtime_the_deadline_it_was_given(
        self, lake: MotoLake
    ) -> None:
        slot = CurrentDeadline()
        slot.begin(deadline_with(PLENTY_OF_TIME))
        runtime = ColdStart(runtime_environment()).build(slot)

        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

    def test_builds_a_runtime_whose_clients_ignore_time_when_given_no_deadline(
        self, lake: MotoLake
    ) -> None:
        runtime = ColdStart(exporting_environment()).build()

        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

        assert lake.read_text(f"{EXPORT_PREFIX}{EXPORT_NAME}") == EXPORT_BYTES.decode()


class TestInvocationDeadlineOfTheLambdaRuntime:
    def test_refuses_an_invocation_with_no_time_for_the_cold_start(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(runtime_environment()).build)

        with pytest.raises(TransientError) as refusal:
            holder.begin(FakeLambdaContext(0))

        assert refusal.value.operation == DEADLINE_OPERATION

    def test_cold_starts_on_the_next_invocation_that_has_time(
        self, lake: MotoLake
    ) -> None:
        cold_start = ColdStart(runtime_environment())
        holder = LazyRuntime(cold_start.build)
        with pytest.raises(TransientError):
            holder.begin(FakeLambdaContext(0))

        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))

        assert runtime.config.deployment == DEPLOYMENT
        assert cold_start.session_requests == 2

    def test_lets_a_warm_invocation_with_time_left_reach_aws(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))

        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))

        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)
        assert lake.read_text(f"{EXPORT_PREFIX}{EXPORT_NAME}") == EXPORT_BYTES.decode()

    def test_refuses_aws_calls_of_a_warm_invocation_that_is_out_of_time(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(runtime_environment()).build)
        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))
        holder.begin(FakeLambdaContext(0))

        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

    def test_lets_aws_calls_through_again_on_the_next_invocation_with_time_left(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))
        holder.begin(FakeLambdaContext(0))
        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

        holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))

        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)
        assert lake.read_text(f"{EXPORT_PREFIX}{EXPORT_NAME}") == EXPORT_BYTES.decode()

    @pytest.mark.parametrize("milliseconds", NO_TIME_LEFT_MILLISECONDS)
    def test_refuses_the_cold_start_of_an_invocation_whose_time_is_not_positive(
        self, lake: MotoLake, milliseconds: int
    ) -> None:
        holder = LazyRuntime(ColdStart(runtime_environment()).build)

        with pytest.raises(TransientError) as refusal:
            holder.begin(FakeLambdaContext(milliseconds))

        assert refusal.value.operation == DEADLINE_OPERATION

    @pytest.mark.parametrize("milliseconds", NO_TIME_LEFT_MILLISECONDS)
    def test_refuses_aws_calls_of_a_warm_invocation_whose_time_is_not_positive(
        self, lake: MotoLake, milliseconds: int
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))
        holder.begin(FakeLambdaContext(milliseconds))

        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

    def test_refuses_aws_calls_of_a_warm_invocation_with_less_than_the_reserve_left(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))
        holder.begin(FakeLambdaContext(RESERVE_MILLISECONDS - 1))

        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

    def test_lets_aws_calls_of_a_warm_invocation_with_exactly_the_reserve_left_through(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        runtime = holder.begin(FakeLambdaContext(PLENTY_OF_MILLISECONDS))
        holder.begin(FakeLambdaContext(RESERVE_MILLISECONDS))

        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

        assert lake.read_text(f"{EXPORT_PREFIX}{EXPORT_NAME}") == EXPORT_BYTES.decode()

    def test_refuses_the_next_call_once_the_running_invocation_drops_below_the_reserve(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        context = FakeLambdaContext(PLENTY_OF_MILLISECONDS)
        runtime = holder.begin(context)
        runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

        context.remaining_milliseconds = RESERVE_MILLISECONDS - 1

        with pytest.raises(TransientError):
            runtime.archive.put(EXPORT_NAME, EXPORT_BYTES)

    def test_consults_only_the_context_of_the_current_invocation_for_each_call(
        self, lake: MotoLake
    ) -> None:
        holder = LazyRuntime(ColdStart(exporting_environment()).build)
        contexts = [
            CountingLambdaContext(PLENTY_OF_MILLISECONDS)
            for _ in range(MANY_INVOCATIONS)
        ]
        for context in contexts:
            holder.begin(context)
        before = [context.consultations for context in contexts]

        holder.get().archive.put(EXPORT_NAME, EXPORT_BYTES)

        consulted = [
            context.consultations - earlier
            for context, earlier in zip(contexts, before, strict=True)
        ]
        assert consulted == [0] * (MANY_INVOCATIONS - 1) + [1]


class TestEveryLambdaEntryPoint:
    @pytest.fixture
    def unconfigured_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for variable in CRAWLIO_VARIABLES:
            monkeypatch.delenv(variable, raising=False)

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_begins_the_invocation_before_rejecting_a_bad_event(
        self, lambda_runtime: LazyRuntime, entry_point: EntryPoint
    ) -> None:
        lambda_runtime.use(new_memory_ports().runtime(inventory_config()))

        with pytest.raises(REJECTED_EVENT_ERRORS):
            entry_point(NOT_A_MAPPING, FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert lambda_runtime.deadline.remaining() == FIRST_INVOCATION_TIME

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_begins_the_invocation_before_building_the_runtime(
        self,
        lambda_runtime: LazyRuntime,
        unconfigured_environment: None,
        entry_point: EntryPoint,
    ) -> None:
        with pytest.raises(RuntimeSettingsError):
            entry_point(NOT_A_MAPPING, FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert lambda_runtime.deadline.remaining() == FIRST_INVOCATION_TIME

    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_follows_the_next_invocation_after_one_that_rejected_its_event(
        self, lambda_runtime: LazyRuntime, entry_point: EntryPoint
    ) -> None:
        lambda_runtime.use(new_memory_ports().runtime(inventory_config()))
        with pytest.raises(REJECTED_EVENT_ERRORS):
            entry_point(NOT_A_MAPPING, FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        with pytest.raises(REJECTED_EVENT_ERRORS):
            entry_point(
                NOT_A_MAPPING, FakeLambdaContext(SECOND_INVOCATION_MILLISECONDS)
            )

        assert lambda_runtime.deadline.remaining() == SECOND_INVOCATION_TIME

    @pytest.mark.parametrize("milliseconds", NO_TIME_LEFT_MILLISECONDS)
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    def test_reports_no_time_for_a_context_whose_time_is_not_positive(
        self, lambda_runtime: LazyRuntime, entry_point: EntryPoint, milliseconds: int
    ) -> None:
        lambda_runtime.use(new_memory_ports().runtime(inventory_config()))

        with pytest.raises(REJECTED_EVENT_ERRORS):
            entry_point(NOT_A_MAPPING, FakeLambdaContext(milliseconds))

        assert lambda_runtime.deadline.remaining() == NO_TIME


class TestLambdaRuntime:
    @pytest.fixture
    def clean_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for variable in CRAWLIO_VARIABLES:
            monkeypatch.delenv(variable, raising=False)

    def test_is_a_lazy_runtime(self, lambda_runtime: LazyRuntime) -> None:
        assert isinstance(lambda_runtime, LazyRuntime)

    def test_serves_the_runtime_given_by_a_test(
        self, lambda_runtime: LazyRuntime
    ) -> None:
        given = new_memory_ports().runtime(inventory_config())

        lambda_runtime.use(given)

        assert lambda_runtime.get() is given

    def test_has_unlimited_time_before_any_invocation_begins(
        self, lambda_runtime: LazyRuntime
    ) -> None:
        assert lambda_runtime.deadline.remaining() == UNLIMITED

    def test_serves_the_runtime_given_by_a_test_to_an_invocation(
        self, lambda_runtime: LazyRuntime
    ) -> None:
        given = new_memory_ports().runtime(inventory_config())
        lambda_runtime.use(given)

        runtime = lambda_runtime.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        assert runtime is given
        assert lambda_runtime.deadline.remaining() == FIRST_INVOCATION_TIME

    def test_clears_the_deadline_of_the_invocation_on_reset(
        self, lambda_runtime: LazyRuntime
    ) -> None:
        lambda_runtime.use(new_memory_ports().runtime(inventory_config()))
        lambda_runtime.begin(FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS))

        lambda_runtime.reset()

        assert lambda_runtime.deadline.remaining() == UNLIMITED

    def test_forgets_the_given_runtime_on_reset_and_builds_from_the_environment(
        self, lambda_runtime: LazyRuntime, clean_environment: None
    ) -> None:
        lambda_runtime.use(new_memory_ports().runtime(inventory_config()))

        lambda_runtime.reset()

        with pytest.raises(RuntimeSettingsError):
            lambda_runtime.get()

    def test_builds_once_from_the_process_environment(
        self,
        lambda_runtime: LazyRuntime,
        clean_environment: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = write_local_config(tmp_path, INVENTORY_AND_RATES)
        environment = runtime_environment({CONFIG_URI_VARIABLE: str(path)})
        for variable, value in environment.items():
            monkeypatch.setenv(variable, value)

        with restored_root_logger():
            first = lambda_runtime.get()
            second = lambda_runtime.get()

        assert first.config.deployment == DEPLOYMENT
        assert second is first

    def test_imports_without_any_crawlio_variable_in_the_environment(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", IMPORT_SCRIPT],
            env=environment_without_crawlio_variables(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "LazyRuntime"

    def test_installs_no_logging_and_creates_no_session_on_import(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", IMPORT_SIDE_EFFECTS_SCRIPT],
            env=environment_without_crawlio_variables(),
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "handlers": 0,
            "level": logging.WARNING,
            "default_session": True,
        }


class TestMetricsAreAlwaysLogged:
    def cold_start_logging_at(
        self, level: LogLevel
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        cold_start = ColdStart(runtime_environment({LOG_LEVEL_VARIABLE: str(level)}))
        metrics = EmbeddedMetrics(
            logging.getLogger(METRICS_LOGGER_NAME), ManualClock(NOW)
        )

        with restored_root_logger():
            cold_start.builder.build()
            logging.getLogger(CRAWLIO_PROBE_LOGGER_NAME).info("probe")
            metrics.record(MetricName.STUCK_CHANGES, 2)

        return (
            cold_start.entries_of(CRAWLIO_PROBE_LOGGER_NAME),
            cold_start.entries_of(METRICS_LOGGER_NAME),
        )

    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_writes_one_metric_line_at_every_log_level(
        self, lake: MotoLake, level: LogLevel
    ) -> None:
        _, [entry] = self.cold_start_logging_at(level)

        assert entry["level"] == "INFO"
        assert entry["message"] == MetricName.STUCK_CHANGES.value
        assert entry[MetricName.STUCK_CHANGES.value] == 2
        assert "_aws" in entry

    def test_writes_a_metric_at_error_while_dropping_other_crawlio_info_records(
        self, lake: MotoLake
    ) -> None:
        probe_entries, metric_entries = self.cold_start_logging_at(LogLevel.ERROR)

        assert probe_entries == []
        assert len(metric_entries) == 1
