from bisect import bisect_left
from functools import cache
from random import Random

import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.state import ArchivedSnapshot, InlineSnapshot
from crawlio.ports.archive import ArchivedObjectNotFound

from .application_fixtures import (
    ADDITIVE,
    BUCKET,
    DATABASE,
    INVENTORY_WITH_QUANTITY,
    Lake,
    table_contract,
)
from .schema_committer_fixtures import Scene

DEFAULT_INLINE_LIMIT_BYTES = 300 * 1024
CANDIDATE_NOTES = Random(7).randbytes(DEFAULT_INLINE_LIMIT_BYTES).hex()
NOTES_SEARCH_WINDOW = 32


def archive_uri_for(change_id: str) -> str:
    return (
        f"s3://{BUCKET}/crawlio-archive/snapshots/{DATABASE}/inventory/{change_id}.json"
    )


def compressed_size_of(table: CatalogTable) -> int:
    return len(InlineSnapshot.of(table.snapshot).compressed)


def snapshot_size_with_notes_of_length(length: int) -> int:
    parameters = {"notes": CANDIDATE_NOTES[:length]}
    table = Lake.create().create_table(table_contract(), parameters=parameters)

    return compressed_size_of(table)


@cache
def notes_length_reaching_the_default_limit() -> int:
    return bisect_left(
        range(len(CANDIDATE_NOTES)),
        DEFAULT_INLINE_LIMIT_BYTES,
        key=snapshot_size_with_notes_of_length,
    )


def notes_compressing_to(compressed_bytes: int) -> str:
    start = notes_length_reaching_the_default_limit()
    lengths = range(start - NOTES_SEARCH_WINDOW, start + NOTES_SEARCH_WINDOW)
    length = next(
        candidate
        for candidate in lengths
        if snapshot_size_with_notes_of_length(candidate) == compressed_bytes
    )

    return CANDIDATE_NOTES[:length]


class TestPreviousSnapshot:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))

    def test_keeps_a_small_snapshot_inline_and_decompressible(self) -> None:
        before = self.scene.create_table()
        change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, before)

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        snapshot = self.scene.changes()[0].previous_snapshot
        assert isinstance(snapshot, InlineSnapshot)
        assert snapshot.snapshot == before.snapshot
        with pytest.raises(ArchivedObjectNotFound):
            self.scene.lake.archive.get(archive_uri_for(change_id))

    def test_keeps_a_snapshot_inline_when_it_is_exactly_the_limit(self) -> None:
        before = self.scene.create_table()
        self.scene.use_inline_limit(compressed_size_of(before))

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        snapshot = self.scene.changes()[0].previous_snapshot
        assert snapshot == InlineSnapshot.of(before.snapshot)

    def test_archives_a_snapshot_that_is_one_byte_over_the_limit(self) -> None:
        before = self.scene.create_table()
        change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, before)
        self.scene.use_inline_limit(compressed_size_of(before) - 1)

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        uri = archive_uri_for(change_id)
        assert self.scene.changes()[0].previous_snapshot == ArchivedSnapshot(uri)
        assert self.scene.lake.archive.get(uri) == before.snapshot.encode()

    def test_archives_a_table_whose_compressed_snapshot_exceeds_300_kb(self) -> None:
        random_text = Random(7).randbytes(500_000).hex()
        before = self.scene.create_table(parameters={"notes": random_text})
        change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, before)
        assert compressed_size_of(before) > DEFAULT_INLINE_LIMIT_BYTES

        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        uri = archive_uri_for(change_id)
        assert result.decision is CommitDecision.EVOLVED
        assert self.scene.changes()[0].previous_snapshot == ArchivedSnapshot(uri)
        assert self.scene.lake.archive.get(uri) == before.snapshot.encode()


class TestPreviousSnapshotAtTheDefaultLimit:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))

    def test_keeps_a_snapshot_inline_when_it_compresses_to_exactly_300_kb(self) -> None:
        notes = notes_compressing_to(DEFAULT_INLINE_LIMIT_BYTES)
        before = self.scene.create_table(parameters={"notes": notes})
        assert compressed_size_of(before) == DEFAULT_INLINE_LIMIT_BYTES

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        snapshot = self.scene.changes()[0].previous_snapshot
        assert snapshot == InlineSnapshot.of(before.snapshot)

    def test_archives_a_snapshot_that_compresses_to_one_byte_over_300_kb(self) -> None:
        notes = notes_compressing_to(DEFAULT_INLINE_LIMIT_BYTES + 1)
        before = self.scene.create_table(parameters={"notes": notes})
        change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, before)
        assert compressed_size_of(before) == DEFAULT_INLINE_LIMIT_BYTES + 1

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        uri = archive_uri_for(change_id)
        assert self.scene.changes()[0].previous_snapshot == ArchivedSnapshot(uri)
        assert self.scene.lake.archive.get(uri) == before.snapshot.encode()
