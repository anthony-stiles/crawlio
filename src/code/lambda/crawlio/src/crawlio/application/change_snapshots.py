from crawlio.domain.catalog import CatalogTable
from crawlio.domain.state import ArchivedSnapshot, InlineSnapshot, SnapshotRef
from crawlio.ports.archive import Archive

INLINE_SNAPSHOT_LIMIT_BYTES = 300 * 1024


class SnapshotPreserver:
    def __init__(
        self,
        archive: Archive,
        inline_limit_bytes: int = INLINE_SNAPSHOT_LIMIT_BYTES,
    ) -> None:
        self._archive = archive
        self._inline_limit_bytes = inline_limit_bytes

    def preserve(self, table: CatalogTable, change_id: str) -> SnapshotRef:
        inline = InlineSnapshot.of(table.snapshot)
        if len(inline.compressed) <= self._inline_limit_bytes:
            return inline

        return self._archive_snapshot(table, change_id)

    def _archive_snapshot(self, table: CatalogTable, change_id: str) -> SnapshotRef:
        name = f"snapshots/{table.ref.database}/{table.ref.name}/{change_id}.json"

        return ArchivedSnapshot(self._archive.put(name, table.snapshot.encode()))
