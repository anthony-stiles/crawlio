from collections.abc import Mapping
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import MappingProxyType

from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.cli.environment import CliResources
from crawlio.config.document import CrawlioConfig
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.handlers.config_source import ConfigSource, StoredConfigObjects
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.table_versions import TableVersions

NO_ENVIRONMENT: Mapping[str, str] = MappingProxyType({})
CORRELATION_ID_PREFIX = "cli-"


class MemoryCliEnvironment:
    def __init__(
        self, ports: InMemoryPorts, environment: Mapping[str, str] = NO_ENVIRONMENT
    ) -> None:
        self._ports = ports
        self._environment = environment
        self._exports: dict[S3Location, InMemoryArchive] = {}
        self._correlation_numbers = count(1)
        self._config_source = ConfigSource(StoredConfigObjects(ports.objects))

    @property
    def exports(self) -> Mapping[S3Location, InMemoryArchive]:
        return MappingProxyType(self._exports)

    def read_config(self, location: ObjectKey | Path) -> CrawlioConfig:
        return self._config_source.load(location)

    def catalog_ports(self, offline: bool) -> RuntimePorts:
        ports = self._ports.ports()
        if offline:
            return replace(ports, catalog=InMemoryCatalog())

        return ports

    def full_ports(self, _resources: CliResources) -> RuntimePorts:
        return self._ports.ports()

    def table_versions(self) -> TableVersions:
        return self._ports.table_versions

    def export_archive(self, location: S3Location) -> InMemoryArchive:
        if location not in self._exports:
            self._exports[location] = InMemoryArchive(location)

        return self._exports[location]

    def correlation_id(self) -> str:
        return f"{CORRELATION_ID_PREFIX}{next(self._correlation_numbers)}"

    def resources(
        self,
        state_table: str | None,
        objects_table: str | None,
        archive: str | None,
    ) -> CliResources:
        return CliResources.resolve(
            self._environment, state_table, objects_table, archive
        )
