import importlib.metadata
import logging
import os
import sys
from collections.abc import Callable, Mapping
from typing import Protocol, TextIO

import boto3

from crawlio.adapters.aws.lambda_deadline import (
    LambdaContextDeadline,
    RemainingTimeSource,
)
from crawlio.adapters.system.clock import SystemClock
from crawlio.adapters.system.embedded_metrics import METRICS_LOGGER_NAME
from crawlio.adapters.system.json_logging import JsonLogging
from crawlio.config.document import CrawlioConfig
from crawlio.handlers.aws_runtime import EVENTS_LOGGER_NAME, AwsClients, AwsPorts
from crawlio.handlers.config_source import ConfigSource, S3ConfigObjects
from crawlio.handlers.invocation_deadline import NO_DEADLINE, CurrentDeadline
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.handlers.settings import RuntimeSettings
from crawlio.ports.deadline import InvocationDeadline

UNKNOWN_VERSION = "0+unknown"
READY_MESSAGE = "crawlio runtime ready"
ALWAYS_LOGGED = (EVENTS_LOGGER_NAME, METRICS_LOGGER_NAME)

LOGGER = logging.getLogger(__name__)


class LambdaContext(Protocol):
    aws_request_id: str

    def get_remaining_time_in_millis(self) -> int: ...


class InstalledVersion:
    def __init__(self, distribution: str = "crawlio") -> None:
        self._distribution = distribution

    def read(self) -> str:
        if not self._distribution.strip():
            return UNKNOWN_VERSION
        try:
            return importlib.metadata.version(self._distribution)
        except importlib.metadata.PackageNotFoundError:
            return UNKNOWN_VERSION


class LambdaRuntimeBuilder:
    def __init__(
        self,
        environment: Mapping[str, str],
        session_factory: Callable[[], boto3.Session] = boto3.Session,
        log_stream: TextIO | None = None,
        version: InstalledVersion | None = None,
    ) -> None:
        self._environment = environment
        self._session_factory = session_factory
        self._log_stream = log_stream
        self._version = version if version is not None else InstalledVersion()

    def build(self, deadline: InvocationDeadline = NO_DEADLINE) -> CrawlioRuntime:
        settings = RuntimeSettings.from_environment(self._environment)
        JsonLogging(self._stream(), ALWAYS_LOGGED).install(settings.log_level)
        clients = AwsClients.from_session(self._session_factory(), deadline)
        config = ConfigSource(S3ConfigObjects(lambda: clients.s3)).load(
            settings.config_location
        )
        crawlio_version = self._version.read()
        runtime = self._runtime_of(config, clients, settings, crawlio_version)
        self._announce(runtime, crawlio_version)

        return runtime

    def _stream(self) -> TextIO:
        if self._log_stream is None:
            return sys.stdout

        return self._log_stream

    def _runtime_of(
        self,
        config: CrawlioConfig,
        clients: AwsClients,
        settings: RuntimeSettings,
        crawlio_version: str,
    ) -> CrawlioRuntime:
        ports = AwsPorts(clients, settings, SystemClock()).ports()

        return CrawlioRuntime(config, ports, settings.dry_run, crawlio_version)

    def _announce(self, runtime: CrawlioRuntime, crawlio_version: str) -> None:
        LOGGER.info(
            READY_MESSAGE,
            extra={
                "deployment": runtime.config.deployment,
                "tables": len(runtime.config.tables),
                "dry_run": runtime.dry_run,
                "crawlio_version": crawlio_version,
            },
        )


class LazyRuntime:
    def __init__(self, build: Callable[[InvocationDeadline], CrawlioRuntime]) -> None:
        self._build = build
        self._current_deadline = CurrentDeadline()
        self._runtime: CrawlioRuntime | None = None

    @property
    def deadline(self) -> InvocationDeadline:
        return self._current_deadline

    def begin(self, context: RemainingTimeSource) -> CrawlioRuntime:
        self._current_deadline.begin(LambdaContextDeadline(context))

        return self.get()

    def get(self) -> CrawlioRuntime:
        if self._runtime is None:
            self._runtime = self._build(self._current_deadline)

        return self._runtime

    def use(self, runtime: CrawlioRuntime) -> None:
        self._runtime = runtime

    def reset(self) -> None:
        self._runtime = None
        self._current_deadline.clear()


LAMBDA_RUNTIME = LazyRuntime(LambdaRuntimeBuilder(os.environ).build)
