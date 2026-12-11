import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import ceil

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.domain.events import Envelope, EventType, PartitionAvailable
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import Lake
from .ingest_fixtures import (
    CONTRACT,
    OTHER_VALUES,
    QUANTITY_FILE,
    TABLE_REF,
    VALUES,
    CountingCatalog,
    CountingSink,
    RecordingReceipts,
    counting_lake,
    ingest_service,
    inventory_rows,
    partition_available,
    type_counts,
    wrapped,
)

ROWS = 3
LARGE_BATCH = 500
SMALL_BATCH = 100


@dataclass(frozen=True, slots=True)
class BatchRun:
    lake: Lake
    catalog: CountingCatalog
    sink: CountingSink
    receipts: RecordingReceipts
    versions: tuple[ObjectVersion, ...]
    correlation_ids: Mapping[ObjectVersion, str]
    outcomes: Mapping[ObjectEvent, IngestOutcome]

    def announcements(self) -> dict[ObjectVersion, Envelope]:
        return announcements_for(self.lake, VALUES, self.versions, self.correlation_ids)


def chunk_envelope(
    lake: Lake,
    values: tuple[str, ...],
    chunk: Sequence[ObjectVersion],
    correlation_id: str,
) -> Envelope:
    available = partition_available(
        CONTRACT, values, *((version, ROWS) for version in chunk)
    )

    return wrapped(lake, available, CONTRACT, correlation_id)


def announcements_for(
    lake: Lake,
    values: tuple[str, ...],
    versions: Sequence[ObjectVersion],
    correlation_ids: Mapping[ObjectVersion, str],
) -> dict[ObjectVersion, Envelope]:
    ordered = sorted(versions, key=lambda version: (version.key.uri, version.etag))
    announced: dict[ObjectVersion, Envelope] = {}
    for start in range(0, len(ordered), PartitionAvailable.MAX_OBJECTS):
        chunk = ordered[start : start + PartitionAvailable.MAX_OBJECTS]
        envelope = chunk_envelope(lake, values, chunk, correlation_ids[chunk[0]])
        announced.update(dict.fromkeys(chunk, envelope))

    return announced


def ingest_objects(count: int, *, reverse: bool = False) -> BatchRun:
    lake, catalog = counting_lake(CONTRACT)
    data = inventory_rows(ROWS)
    versions = tuple(
        lake.put_in_partition(CONTRACT, VALUES, f"part-{number:04d}.parquet", data)
        for number in range(count)
    )
    correlation_ids = {
        version: f"message-{number:04d}" for number, version in enumerate(versions)
    }
    arrival = tuple(reversed(versions)) if reverse else versions
    events = [lake.created(version, correlation_ids[version]) for version in arrival]
    sink = CountingSink()
    receipts = RecordingReceipts(lake.receipts)

    outcomes = ingest_service(
        lake, CONTRACT, sink=sink, receipts=receipts, max_workers=8
    ).handle_batch(events)

    return BatchRun(lake, catalog, sink, receipts, versions, correlation_ids, outcomes)


def largest_staged_size(run: BatchRun) -> int:
    return max(
        len(json.dumps([envelope.to_dict() for envelope in staged]))
        for calls in run.receipts.staged.values()
        for staged in calls
    )


def receipts_staging_something_else(run: BatchRun) -> list[str]:
    announced = run.announcements()

    return [
        version.key.key
        for version in run.versions
        if run.receipts.staged[version] != [(announced[version],)]
    ]


@pytest.fixture(scope="module")
def large_run() -> BatchRun:
    return ingest_objects(LARGE_BATCH)


@pytest.fixture(scope="module")
def small_run() -> BatchRun:
    return ingest_objects(SMALL_BATCH)


@pytest.fixture(scope="module")
def just_over_run() -> BatchRun:
    return ingest_objects(PartitionAvailable.MAX_OBJECTS + 1, reverse=True)


class TestIngestLargePartition:
    def test_registers_every_object_of_the_partition(self, large_run: BatchRun) -> None:
        assert Counter(large_run.outcomes.values()) == {
            IngestOutcome.REGISTERED: LARGE_BATCH
        }
        assert set(large_run.receipts.statuses) == set(large_run.versions)
        assert Counter(large_run.receipts.statuses.values()) == {
            ReceiptStatus.COMMITTED: LARGE_BATCH
        }

    def test_reads_and_creates_the_partition_once_for_the_whole_batch(
        self, large_run: BatchRun
    ) -> None:
        assert large_run.catalog.created_values() == [("inventory", {VALUES})]
        assert large_run.catalog.lookups == [TABLE_REF]

    def test_publishes_every_object_in_one_call_of_bounded_announcements(
        self, large_run: BatchRun
    ) -> None:
        announced = large_run.announcements()
        expected = list(dict.fromkeys(announced.values()))

        assert len(expected) == ceil(LARGE_BATCH / PartitionAvailable.MAX_OBJECTS)
        assert len(large_run.sink.calls) == 1
        assert list(large_run.sink.calls[0]) == expected
        assert type_counts(large_run.sink.published) == {
            EventType.PARTITION_AVAILABLE: len(expected)
        }

    def test_stages_on_each_receipt_only_the_announcement_listing_its_object(
        self, large_run: BatchRun
    ) -> None:
        assert receipts_staging_something_else(large_run) == []

    def test_bounds_the_staged_size_independently_of_the_batch_size(
        self, large_run: BatchRun, small_run: BatchRun
    ) -> None:
        assert largest_staged_size(large_run) <= largest_staged_size(small_run)


class TestIngestAnnouncementChunks:
    def test_splits_a_partition_just_over_the_limit_into_two_chunks(
        self, just_over_run: BatchRun
    ) -> None:
        full, rest = just_over_run.versions[:-1], just_over_run.versions[-1:]
        expected = {
            chunk_envelope(just_over_run.lake, VALUES, full, "message-0000"),
            chunk_envelope(
                just_over_run.lake, VALUES, rest, f"message-{len(full):04d}"
            ),
        }

        assert Counter(just_over_run.outcomes.values()) == {
            IngestOutcome.REGISTERED: PartitionAvailable.MAX_OBJECTS + 1
        }
        assert len(just_over_run.sink.calls) == 1
        assert len(just_over_run.sink.calls[0]) == 2
        assert set(just_over_run.sink.calls[0]) == expected

    def test_stages_on_each_receipt_the_chunk_listing_its_object(
        self, just_over_run: BatchRun
    ) -> None:
        assert receipts_staging_something_else(just_over_run) == []

    def test_stages_on_each_receipt_the_announcement_of_its_own_partition(
        self,
    ) -> None:
        lake, catalog = counting_lake(CONTRACT)
        data = inventory_rows(ROWS)
        first = lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", data)
        second = lake.put_in_partition(CONTRACT, VALUES, "part-1.parquet", data)
        other = lake.put_in_partition(CONTRACT, OTHER_VALUES, "part-0.parquet", data)
        events = [lake.created(version) for version in (first, second, other)]
        receipts = RecordingReceipts(lake.receipts)

        ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(events)

        shared = wrapped(
            lake, partition_available(CONTRACT, VALUES, (first, ROWS), (second, ROWS))
        )
        alone = wrapped(
            lake, partition_available(CONTRACT, OTHER_VALUES, (other, ROWS))
        )
        assert receipts.staged == {
            first: [(shared,)],
            second: [(shared,)],
            other: [(alone,)],
        }
        assert catalog.created_values() == [("inventory", {VALUES, OTHER_VALUES})]

    def test_stages_the_schema_events_only_on_the_receipt_that_produced_them(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT)
        evolving = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        plain = lake.put_in_partition(
            CONTRACT, VALUES, "b.parquet", inventory_rows(ROWS)
        )
        events = [lake.created(evolving), lake.created(plain)]
        receipts = RecordingReceipts(lake.receipts)

        ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(events)

        (staged_by_evolving,) = receipts.staged[evolving]
        (staged_by_plain,) = receipts.staged[plain]
        assert type_counts(staged_by_evolving) == {
            EventType.SCHEMA_CHANGED: 1,
            EventType.PARTITION_AVAILABLE: 1,
        }
        assert type_counts(staged_by_plain) == {EventType.PARTITION_AVAILABLE: 1}
        assert set(staged_by_plain) <= set(staged_by_evolving)
