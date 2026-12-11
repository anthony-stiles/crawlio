import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from io import StringIO
from typing import NamedTuple

from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.system.json_logging import CRAWLIO_LOGGER_NAME
from crawlio.cli import main
from crawlio.cli.environment import CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)

CLI_RESOURCE_ENVIRONMENT: Mapping[str, str] = {
    STATE_TABLE_VARIABLE: "crawlio-state",
    OBJECTS_TABLE_VARIABLE: "crawlio-objects",
    ARCHIVE_URI_VARIABLE: DEFAULT_ARCHIVE_LOCATION.uri,
}


class CliResult(NamedTuple):
    exit_code: int
    stdout: str
    stderr: str

    def report(self) -> dict[str, object]:
        report = json.loads(self.stdout)
        assert isinstance(report, dict)

        return report

    def logged_messages(self) -> list[str]:
        records = [json.loads(line) for line in self.stderr.splitlines()]

        return [str(record["message"]) for record in records]


class WorldCliEnvironment(MemoryCliEnvironment):
    def __init__(
        self, memory: InMemoryPorts, ports: Callable[[], RuntimePorts]
    ) -> None:
        super().__init__(memory, CLI_RESOURCE_ENVIRONMENT)
        self._world_ports = ports

    def catalog_ports(self, offline: bool) -> RuntimePorts:
        ports = self._world_ports()
        if offline:
            return replace(ports, catalog=InMemoryCatalog())

        return ports

    def full_ports(self, _resources: CliResources) -> RuntimePorts:
        return self._world_ports()


class LoggerSnapshot:
    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._level = logger.level
        self._handlers = logger.handlers.copy()
        self._filters = logger.filters.copy()
        self._propagate = logger.propagate
        self._disabled = logger.disabled

    def restore(self) -> None:
        self._logger.setLevel(self._level)
        self._logger.handlers[:] = self._handlers
        self._logger.filters[:] = self._filters
        self._logger.propagate = self._propagate
        self._logger.disabled = self._disabled


@contextmanager
def restored_cli_logging() -> Iterator[None]:
    loggers = (logging.getLogger(), logging.getLogger(CRAWLIO_LOGGER_NAME))
    snapshots = [LoggerSnapshot(logger) for logger in loggers]
    try:
        yield
    finally:
        for snapshot in snapshots:
            snapshot.restore()


def run_cli(environment: WorldCliEnvironment, *argv: str) -> CliResult:
    stdout, stderr = StringIO(), StringIO()
    with restored_cli_logging():
        exit_code = main(
            list(argv), environment=environment, stdout=stdout, stderr=stderr
        )

    return CliResult(exit_code, stdout.getvalue(), stderr.getvalue())
