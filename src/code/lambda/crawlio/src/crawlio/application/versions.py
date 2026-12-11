from dataclasses import dataclass
from datetime import datetime

from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.archive import Archive
from crawlio.ports.table_versions import TableVersions


class VersionPruneError(ValueError):
    pass


def _recency(version: TableVersion) -> tuple[datetime, bool, int, str]:
    version_id = version.version_id
    is_numeric = version_id.isdecimal()
    number = int(version_id) if is_numeric else 0

    return version.updated_at, is_numeric, number, version_id


def _ids_of(versions: list[TableVersion]) -> tuple[str, ...]:
    return tuple(version.version_id for version in versions)


@dataclass(frozen=True, slots=True)
class VersionPrunePlan:
    table: TableRef
    keep: tuple[str, ...]
    prune: tuple[str, ...]

    def lines(self) -> tuple[str, ...]:
        return (
            *(f"keep {version_id}" for version_id in self.keep),
            *(f"prune {version_id}" for version_id in self.prune),
        )


class VersionPruner:
    MINIMUM_KEEP = 2

    def __init__(self, versions: TableVersions, archive: Archive) -> None:
        self._versions = versions
        self._archive = archive

    def plan(self, table: TableRef, keep: int) -> VersionPrunePlan:
        kept, pruned = self._split(table, keep)

        return VersionPrunePlan(table, _ids_of(kept), _ids_of(pruned))

    def apply(self, table: TableRef, keep: int) -> VersionPrunePlan:
        kept, pruned = self._split(table, keep)
        self._export_then_delete(table, pruned)

        return VersionPrunePlan(table, _ids_of(kept), _ids_of(pruned))

    def _split(
        self, table: TableRef, keep: int
    ) -> tuple[list[TableVersion], list[TableVersion]]:
        self._require_enough_to_keep(keep)
        newest_first = sorted(
            self._versions.list_versions(table), key=_recency, reverse=True
        )

        return newest_first[:keep], newest_first[keep:]

    def _require_enough_to_keep(self, keep: int) -> None:
        if keep < self.MINIMUM_KEEP:
            raise VersionPruneError(
                f"at least {self.MINIMUM_KEEP} versions must be kept, got {keep}"
            )

    def _export_then_delete(self, table: TableRef, pruned: list[TableVersion]) -> None:
        if not pruned:
            return
        for version in pruned:
            self._export(table, version)
        self._versions.delete_versions(table, _ids_of(pruned))

    def _export(self, table: TableRef, version: TableVersion) -> None:
        name = f"versions/{table.database}/{table.name}/{version.version_id}.json"
        self._archive.put(name, version.snapshot.encode())
