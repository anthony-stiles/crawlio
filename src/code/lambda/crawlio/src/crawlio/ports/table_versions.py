from collections.abc import Iterator, Sequence
from typing import Protocol

from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef


class TableVersions(Protocol):
    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]: ...

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None: ...
