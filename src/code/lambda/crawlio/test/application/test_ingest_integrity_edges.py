from collections.abc import Callable
from datetime import timedelta

import pytest
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import (
    Disposition,
    IngestOutcome,
    LocatedWork,
    ObjectWork,
)
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.parallel_inspection import ParallelInspection
from crawlio.config.registry import LocatedObject
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.identity import (
    SHA256_GENERATION_PREFIX,
    VERSION_ID_GENERATION_PREFIX,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.byte_source import ObjectGenerationChanged

from .application_fixtures import Lake
from .ingest_fixtures import TABLE_REF, ScriptedSink
from .integrity_fixtures import (
    CHECKSUM,
    COMPOSITE_CHECKSUM,
    DATA,
    ETAG,
    OTHER_CHECKSUM,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    OTHER_PART_COUNT_CHECKSUM,
    ROWS,
    SHA256,
    Ingestion,
    ObservedObjects,
    Step,
    announced_keys,
    announcement_id,
    integrity_contract,
    notified,
    observed_lake,
    published_ids,
    put_object,
    receipt_count,
    receipt_generations,
    rejection_id,
)

SHA256_CONTRACT = integrity_contract("inventory", SHA256)
ETAG_CONTRACT = integrity_contract("inventory", ETAG)
SHA256_PREFIX = SHA256_GENERATION_PREFIX
WORKER_COUNTS = [1, 2, 8]
VERSIONING = [
    pytest.param(False, id="unversioned"),
    pytest.param(True, id="versioned"),
]
REMOVALS = [
    pytest.param(Lake.removed, id="removed"),
    pytest.param(Lake.expired, id="lifecycle-expired"),
]
MIXED_TABLES = [
    pytest.param(
        integrity_contract("inventory", SHA256),
        integrity_contract("rates", ETAG),
        id="inventory-sha256-rates-etag",
    ),
    pytest.param(
        integrity_contract("rates", SHA256),
        integrity_contract("inventory", ETAG),
        id="rates-sha256-inventory-etag",
    ),
]


def committed_generations(ingestion: Ingestion) -> list[str]:
    return receipt_generations(ingestion.lake, TABLE_REF, ReceiptStatus.COMMITTED)


def listed_version(
    ingestion: Ingestion, contract: TableContract, key: ObjectKey
) -> ObjectVersion:
    listed = ingestion.lake.objects.list_objects(contract.location)

    return next(version for version in listed if version.key == key)


def handled(
    ingestion: Ingestion, version: ObjectVersion, origin: EventOrigin
) -> IngestOutcome:
    event = ingestion.lake.created(version, "message-listing")

    return ingestion.service.handle_batch([event], origin)[event]


def located_work(
    lake: Lake, contract: TableContract, version: ObjectVersion
) -> LocatedWork:
    key = version.key
    resolution = lake.registry(contract).resolve(key.bucket, key.key)
    assert isinstance(resolution, LocatedObject)
    work = ObjectWork(lake.created(version), EventOrigin.NOTIFICATION)

    return LocatedWork(work, version, resolution)


def integrity_over(objects: ObservedObjects) -> ObjectIntegrity:
    return ObjectIntegrity(objects, InspectorFactory(PyArrowFooterDecoder()))


class TestVersionedSourceWithChecksum:
    def test_registers_a_version_overwritten_since_its_notification_under_its_version_id(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        original = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", OTHER_DATA, OTHER_DATA_CHECKSUM
        )

        outcomes = ingestion.notify(notified(original))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert ingestion.claimed_generations() == [
            VERSION_ID_GENERATION_PREFIX + str(original.version_id)
        ]
        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == [
            announcement_id(SHA256_CONTRACT, original)
        ]

    def test_supersedes_a_version_whose_checksum_changed_between_the_heads(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(stored))
        redelivered = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert redelivered == [IngestOutcome.DUPLICATE]
        assert ingestion.lake.sink.published == ()
        assert ingestion.completed_statuses() == [ReceiptStatus.SUPERSEDED]
        assert ingestion.superseded_generations() == [
            VERSION_ID_GENERATION_PREFIX + str(stored.version_id)
        ]


class TestCompositeChecksum:
    def test_registers_the_object_under_the_generation_with_its_part_count(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", checksum=COMPOSITE_CHECKSUM
        )

        outcomes = ingestion.notify(notified(stored))

        expected = [SHA256_PREFIX + COMPOSITE_CHECKSUM.sha256]
        assert outcomes == [IngestOutcome.REGISTERED]
        assert ingestion.claimed_generations() == expected
        assert committed_generations(ingestion) == expected
        assert expected[0].endswith("-3")

    def test_supersedes_an_object_whose_part_count_changed_between_the_heads(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", checksum=COMPOSITE_CHECKSUM
        )
        ingestion.objects.report_checksums(
            COMPOSITE_CHECKSUM, OTHER_PART_COUNT_CHECKSUM
        )

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert ingestion.lake.sink.published == ()

    def test_treats_the_same_digest_with_another_part_count_as_another_generation(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        first = ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", checksum=COMPOSITE_CHECKSUM
        )
        ingestion.notify(notified(first))
        replacement = ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", DATA, OTHER_PART_COUNT_CHECKSUM
        )

        outcomes = ingestion.notify(notified(replacement))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert committed_generations(ingestion) == sorted(
            [
                SHA256_PREFIX + COMPOSITE_CHECKSUM.sha256,
                SHA256_PREFIX + OTHER_PART_COUNT_CHECKSUM.sha256,
            ]
        )


class TestRedeliveryOfARegisteredObject:
    @pytest.mark.parametrize("versioned", VERSIONING)
    def test_a_second_notification_is_a_duplicate_that_only_heads_the_object(
        self, versioned: bool
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=versioned)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.notify(notified(stored))
        published = ingestion.lake.sink.published
        completed = list(ingestion.receipts.completed)
        calls_so_far = ingestion.objects.call_count()

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.DUPLICATE]
        assert ingestion.objects.steps_since(calls_so_far) == [Step.CHECKSUM_HEAD]
        assert ingestion.lake.sink.published == published
        assert ingestion.receipts.completed == completed
        assert ingestion.lake.catalog_partition_values(SHA256_CONTRACT) == {("emea",)}

    @pytest.mark.parametrize("versioned", VERSIONING)
    def test_a_listing_after_the_notification_is_the_same_generation(
        self, versioned: bool
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=versioned)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.notify(notified(stored))
        listed = listed_version(ingestion, SHA256_CONTRACT, stored.key)

        outcome = handled(ingestion, listed, EventOrigin.RECONCILE)

        assert outcome is IngestOutcome.DUPLICATE
        assert len(ingestion.receipts.completed) == 1
        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == [
            announcement_id(SHA256_CONTRACT, stored)
        ]

    @pytest.mark.parametrize("versioned", VERSIONING)
    def test_a_notification_after_a_listing_is_the_same_generation(
        self, versioned: bool
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=versioned)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        listed = listed_version(ingestion, SHA256_CONTRACT, stored.key)
        handled(ingestion, listed, EventOrigin.RECONCILE)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.DUPLICATE]
        assert len(ingestion.receipts.completed) == 1
        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == [
            announcement_id(SHA256_CONTRACT, stored)
        ]


class TestChecksumMissingRejectionIsSingle:
    def test_a_rejection_the_sink_refused_is_replayed_under_the_same_event_id(
        self,
    ) -> None:
        sink = ScriptedSink()
        sink.rejected_types.add(EventType.OBJECT_REJECTED)
        ingestion = Ingestion.over(SHA256_CONTRACT, sink=sink)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)
        first = ingestion.notify(notified(stored))
        sink.recover()
        ingestion.lake.clock.advance(timedelta(hours=1))

        second = ingestion.notify(notified(stored))

        assert first == [IngestOutcome.RETRY]
        assert second == [IngestOutcome.REJECTED]
        assert [envelope.id for envelope in sink.accepted] == [
            rejection_id(notified(stored))
        ]

    def test_a_replayed_rejection_is_not_published_again_once_final(self) -> None:
        sink = ScriptedSink()
        sink.rejected_types.add(EventType.OBJECT_REJECTED)
        ingestion = Ingestion.over(SHA256_CONTRACT, sink=sink)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)
        ingestion.notify(notified(stored))
        sink.recover()
        ingestion.notify(notified(stored))

        third = ingestion.notify(notified(stored))

        assert third == [IngestOutcome.DUPLICATE]
        assert len(sink.accepted) == 1
        assert len(ingestion.receipts.completed) == 1

    def test_a_repeated_notification_in_one_batch_rejects_the_object_once(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(stored), notified(stored))

        assert outcomes == [IngestOutcome.REJECTED, IngestOutcome.DUPLICATE]
        assert published_ids(ingestion.lake, EventType.OBJECT_REJECTED) == [
            rejection_id(notified(stored))
        ]
        assert len(ingestion.receipts.completed) == 1

    def test_an_object_another_invocation_holds_is_not_rejected(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)
        ingestion.lake.receipts.claim(notified(stored), DEFAULT_LEASE)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.BUSY]
        assert ingestion.lake.sink.published == ()
        assert ingestion.receipts.completed == []


class TestClaimOnTheIdentifiedGeneration:
    def test_an_object_another_invocation_holds_under_its_checksum_is_not_read(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        holder = ingestion.lake.receipts
        holder.claim(ingestion.objects.head(notified(stored), True), DEFAULT_LEASE)
        calls_so_far = ingestion.objects.call_count()

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.BUSY]
        assert ingestion.objects.steps_since(calls_so_far) == [Step.CHECKSUM_HEAD]
        assert ingestion.lake.sink.published == ()


class TestRemovalsAreNeverHeaded:
    @pytest.mark.parametrize("make_event", REMOVALS)
    def test_sha256_acknowledges_the_removal_without_any_object_call(
        self, make_event: Callable[[Lake, ObjectKey], ObjectEvent]
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        event = make_event(ingestion.lake, stored.key)

        outcomes = ingestion.service.handle_batch([event])

        assert outcomes[event].disposition is Disposition.TERMINAL
        assert ingestion.objects.call_count() == 0

    @pytest.mark.parametrize("make_event", REMOVALS)
    def test_sha256_does_not_supersede_the_removal_of_an_object_already_gone(
        self, make_event: Callable[[Lake, ObjectKey], ObjectEvent]
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.lake.objects.delete(stored.key)
        event = make_event(ingestion.lake, stored.key)

        outcomes = ingestion.service.handle_batch([event])

        assert outcomes[event] is not IngestOutcome.SUPERSEDED
        assert outcomes[event].disposition is Disposition.TERMINAL
        assert ingestion.objects.call_count() == 0

    def test_sha256_heads_only_the_creation_of_a_mixed_batch(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        created = ingestion.store(SHA256_CONTRACT, "part-1.parquet")
        gone = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        events = [
            ingestion.lake.created(notified(created)),
            ingestion.lake.removed(gone.key),
        ]

        outcomes = ingestion.service.handle_batch(events)

        assert outcomes[events[0]] is IngestOutcome.REGISTERED
        assert ingestion.objects.head_flags() == [True, True]
        assert ingestion.objects.steps_of(gone.key) == []


class TestTablesWithDifferentIntegrityInOneBatch:
    @pytest.mark.parametrize(("sha256_contract", "etag_contract"), MIXED_TABLES)
    def test_a_superseded_sha256_object_does_not_hold_back_the_etag_table(
        self, sha256_contract: TableContract, etag_contract: TableContract
    ) -> None:
        ingestion = Ingestion.over(sha256_contract, etag_contract)
        strict = ingestion.store(sha256_contract, "part-0.parquet")
        lenient = ingestion.store(etag_contract, "part-0.parquet")
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(strict), notified(lenient))

        assert outcomes == [IngestOutcome.SUPERSEDED, IngestOutcome.REGISTERED]
        assert announced_keys(ingestion.lake) == {lenient.key.key}
        assert ingestion.objects.steps_of(lenient.key) == [Step.READ]

    @pytest.mark.parametrize(("sha256_contract", "etag_contract"), MIXED_TABLES)
    def test_an_unparseable_etag_object_does_not_disturb_the_sha256_table(
        self, sha256_contract: TableContract, etag_contract: TableContract
    ) -> None:
        ingestion = Ingestion.over(sha256_contract, etag_contract)
        strict = ingestion.store(sha256_contract, "part-0.parquet")
        broken = ingestion.store(etag_contract, "part-0.parquet", b"x" * 64)

        outcomes = ingestion.notify(notified(strict), notified(broken))

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REJECTED]
        assert ingestion.objects.heads_around_reads(strict.key) == (1, 1)
        assert ingestion.objects.steps_of(broken.key) == [Step.READ]


class TestUnexpectedHeadFailures:
    def test_a_failure_while_identifying_is_retried_before_any_claim(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.script_head_failures(RuntimeError("throttled"))

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.RETRY]
        assert ingestion.receipts.claimed == []
        assert ingestion.lake.sink.published == ()

    def test_a_retry_after_a_failure_while_identifying_registers_the_object(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.script_head_failures(RuntimeError("throttled"))
        ingestion.notify(notified(stored))

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert committed_generations(ingestion) == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_a_failure_of_the_second_head_is_retried_and_not_superseded(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.script_head_failures(None, RuntimeError("throttled"))

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.RETRY]
        assert outcomes[0].disposition is Disposition.RETRY
        assert ingestion.lake.sink.published == ()
        assert ingestion.receipts.completed == []
        assert ingestion.lake.catalog_partition_values(SHA256_CONTRACT) == set()

    def test_a_retry_after_a_failure_of_the_second_head_registers_the_object(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.script_head_failures(None, RuntimeError("throttled"))
        ingestion.notify(notified(stored))

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert committed_generations(ingestion) == [SHA256_PREFIX + CHECKSUM.sha256]


class TestVersionRemovedFromAVersionedSource:
    def test_a_version_gone_when_identifying_is_superseded_without_a_receipt(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        gone = ObjectGenerationChanged(stored.key.key, stored.generation)
        ingestion.objects.script_head_failures(gone)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert outcomes[0].disposition is Disposition.TERMINAL
        assert ingestion.receipts.claimed == []
        assert receipt_count(ingestion.lake, TABLE_REF) == 0
        assert ingestion.lake.sink.published == ()

    def test_a_version_gone_after_the_read_is_superseded_and_registers_nothing(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        gone = ObjectGenerationChanged(stored.key.key, stored.generation)
        ingestion.objects.script_head_failures(None, gone)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert ingestion.lake.sink.published == ()
        assert committed_generations(ingestion) == []


class TestHeadsPerObject:
    @pytest.mark.parametrize("max_workers", WORKER_COUNTS)
    def test_sha256_heads_each_object_once_before_and_once_after_its_reads(
        self, max_workers: int
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, max_workers=max_workers)
        stored = [
            ingestion.store(SHA256_CONTRACT, f"part-{number}.parquet")
            for number in range(4)
        ]

        outcomes = ingestion.notify(*(notified(version) for version in stored))

        assert outcomes == [IngestOutcome.REGISTERED] * 4
        assert [
            ingestion.objects.heads_around_reads(version.key) for version in stored
        ] == [(1, 1)] * 4
        assert len(ingestion.objects.head_flags()) == 8

    @pytest.mark.parametrize("max_workers", WORKER_COUNTS)
    def test_sha256_supersedes_every_changed_object_whatever_the_worker_count(
        self, max_workers: int
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, max_workers=max_workers)
        stored = [
            ingestion.store(SHA256_CONTRACT, f"part-{number}.parquet")
            for number in range(3)
        ]
        ingestion.objects.report_checksums(*[CHECKSUM] * 3, *[OTHER_CHECKSUM] * 3)

        outcomes = ingestion.notify(*(notified(version) for version in stored))

        assert outcomes == [IngestOutcome.SUPERSEDED] * 3
        assert ingestion.lake.sink.published == ()

    @pytest.mark.parametrize("max_workers", WORKER_COUNTS)
    def test_etag_issues_no_head_whatever_the_worker_count(
        self, max_workers: int
    ) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT, max_workers=max_workers)
        stored = [
            ingestion.store(ETAG_CONTRACT, f"part-{number}.parquet")
            for number in range(3)
        ]

        outcomes = ingestion.notify(*(notified(version) for version in stored))

        assert outcomes == [IngestOutcome.REGISTERED] * 3
        assert ingestion.objects.head_flags() == []

    def test_sha256_heads_after_the_reads_once_for_a_repeated_notification(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored), notified(stored))

        _, heads_after = ingestion.objects.heads_around_reads(stored.key)
        assert heads_after == 1


class TestParallelInspectionUsesTheSameIntegrity:
    @pytest.mark.parametrize("max_workers", [1, 3])
    def test_a_checksum_change_surfaces_as_a_generation_change_in_the_future(
        self, max_workers: int
    ) -> None:
        lake, objects = observed_lake(SHA256_CONTRACT)
        stored = put_object(lake, SHA256_CONTRACT, "part-0.parquet", DATA, CHECKSUM)
        item = located_work(lake, SHA256_CONTRACT, stored)
        objects.report_checksums(OTHER_CHECKSUM)

        futures = ParallelInspection(integrity_over(objects), max_workers).inspect_all(
            [item]
        )

        with pytest.raises(ObjectGenerationChanged):
            futures[0].result()

    def test_a_sha256_inspection_heads_once_after_reading_like_the_serial_path(
        self,
    ) -> None:
        lake, objects = observed_lake(SHA256_CONTRACT)
        stored = put_object(lake, SHA256_CONTRACT, "part-0.parquet", DATA, CHECKSUM)
        item = located_work(lake, SHA256_CONTRACT, stored)

        futures = ParallelInspection(integrity_over(objects), 2).inspect_all([item])

        assert objects.heads_around_reads(stored.key) == (0, 1)
        assert futures[0].result() == integrity_over(objects).inspect_fenced(
            SHA256_CONTRACT, stored
        )

    def test_an_etag_inspection_issues_no_head(self) -> None:
        lake, objects = observed_lake(ETAG_CONTRACT)
        stored = put_object(lake, ETAG_CONTRACT, "part-0.parquet", DATA, CHECKSUM)
        item = located_work(lake, ETAG_CONTRACT, notified(stored))

        futures = ParallelInspection(integrity_over(objects), 2).inspect_all([item])

        assert futures[0].result().result.record_count == RecordCount.exact(ROWS)
        assert objects.head_flags() == []


class TestEventsCarryNoChecksums:
    def test_published_events_never_expose_the_checksum_digest(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        published = ingestion.lake.sink.published
        assert published
        assert all(CHECKSUM.sha256 not in str(each.detail) for each in published)
