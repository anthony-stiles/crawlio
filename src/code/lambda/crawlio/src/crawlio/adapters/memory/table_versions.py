from collections.abc import Iterator, Sequence
from itertools import count

from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.clock import Clock


class InMemoryTableVersions:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._version_numbers = count(1)
        self._versions: dict[TableRef, dict[str, TableVersion]] = {}

    def add(self, ref: TableRef, snapshot: str) -> TableVersion:
        version = TableVersion(
            str(next(self._version_numbers)), self._clock.now(), snapshot
        )
        self._versions.setdefault(ref, {})[version.version_id] = version

        return version

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        yield from tuple(self._versions.get(ref, {}).values())

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        versions = self._versions.get(ref, {})
        for version_id in version_ids:
            versions.pop(version_id, None)
