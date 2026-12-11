from collections import Counter

import pytest
from crawlio.application.ingest_work import Disposition, IngestOutcome, table_of
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType, RejectionReason
from crawlio.domain.identity import (
    ETAG_GENERATION_PREFIX,
    SHA256_GENERATION_PREFIX,
    VERSION_ID_GENERATION_PREFIX,
    ObjectKey,
)
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import BUCKET
from .ingest_fixtures import NOT_PARQUET, TABLE_REF, type_counts
from .integrity_fixtures import (
    CHECKSUM,
    DATA,
    ETAG,
    OTHER_CHECKSUM,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    SHA256,
    Ingestion,
    Step,
    announced_keys,
    announcement_id,
    integrity_contract,
    notified,
    published_ids,
    receipt_count,
    receipt_generations,
    rejection_id,
    with_checksum,
)

SHA256_CONTRACT = integrity_contract("inventory", SHA256)
ETAG_CONTRACT = integrity_contract("inventory", ETAG)
SHA256_PREFIX = SHA256_GENERATION_PREFIX
ONLY_REJECTION = Counter({EventType.OBJECT_REJECTED: 1})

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

SAME_CONTENT_OUTCOMES = [
    pytest.param(SHA256_CONTRACT, IngestOutcome.REGISTERED, id="sha256"),
    pytest.param(ETAG_CONTRACT, IngestOutcome.DUPLICATE, id="etag"),
]


def committed_generations(ingestion: Ingestion) -> list[str]:
    return receipt_generations(ingestion.lake, TABLE_REF, ReceiptStatus.COMMITTED)


class TestHeadsAroundInspection:
    def test_sha256_heads_with_checksum_before_and_after_reading(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.objects.steps_of(stored.key) == [
            Step.CHECKSUM_HEAD,
            Step.READ,
            Step.CHECKSUM_HEAD,
        ]

    def test_sha256_issues_exactly_two_heads_per_object_and_both_ask_for_checksums(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.objects.head_flags() == [True, True]

    def test_sha256_identifies_every_object_of_a_batch_before_reading_any(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        first = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        second = ingestion.store(SHA256_CONTRACT, "part-1.parquet", OTHER_DATA)

        ingestion.notify(notified(first), notified(second))

        assert ingestion.objects.head_flags() == [True, True, True, True]
        assert ingestion.objects.first_steps(2) == [Step.CHECKSUM_HEAD] * 2

    def test_etag_issues_no_head_at_all(self) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT)
        stored = ingestion.store(ETAG_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.objects.steps_of(stored.key) == [Step.READ]
        assert ingestion.objects.head_flags() == []

    def test_sha256_never_touches_an_object_that_belongs_to_no_table(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        unrelated = ingestion.lake.objects.put(
            ObjectKey(BUCKET, "other/unrelated.parquet"), DATA, CHECKSUM
        )

        ingestion.notify(notified(unrelated))

        assert ingestion.objects.call_count() == 0

    def test_sha256_never_heads_for_a_removal(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.service.handle_batch([ingestion.lake.removed(stored.key)])

        assert ingestion.objects.call_count() == 0


class TestChecksumGenerations:
    def test_sha256_claims_the_object_under_its_checksum_generation(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.claimed_generations() == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_sha256_records_the_commit_under_the_checksum_generation(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert committed_generations(ingestion) == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_sha256_announces_the_object_under_its_checksum_generation(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == [
            announcement_id(SHA256_CONTRACT, with_checksum(stored))
        ]

    def test_sha256_announcement_differs_from_the_etag_based_one(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) != [
            announcement_id(SHA256_CONTRACT, notified(stored))
        ]

    def test_sha256_over_a_versioned_source_keeps_the_version_id_generation(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert ingestion.claimed_generations() == [
            VERSION_ID_GENERATION_PREFIX + str(stored.version_id)
        ]
        assert committed_generations(ingestion) == [
            VERSION_ID_GENERATION_PREFIX + str(stored.version_id)
        ]

    def test_sha256_over_a_versioned_source_still_heads_before_and_after_reading(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.objects.steps_of(stored.key) == [
            Step.CHECKSUM_HEAD,
            Step.READ,
            Step.CHECKSUM_HEAD,
        ]

    @pytest.mark.parametrize(("contract", "expected"), SAME_CONTENT_OUTCOMES)
    def test_a_replacement_with_the_same_content_but_another_checksum(
        self, contract: TableContract, expected: IngestOutcome
    ) -> None:
        ingestion = Ingestion.over(contract)
        first = ingestion.store(contract, "part-0.parquet")
        ingestion.notify(notified(first))
        replacement = ingestion.store(contract, "part-0.parquet", DATA, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(replacement))

        assert outcomes == [expected]

    def test_etag_keeps_the_etag_generation_even_when_a_checksum_is_stored(
        self,
    ) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT)
        stored = ingestion.store(ETAG_CONTRACT, "part-0.parquet")

        ingestion.notify(notified(stored))

        assert ingestion.claimed_generations() == [ETAG_GENERATION_PREFIX + stored.etag]
        assert committed_generations(ingestion) == [
            ETAG_GENERATION_PREFIX + stored.etag
        ]
        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == [
            announcement_id(ETAG_CONTRACT, notified(stored))
        ]

    def test_etag_registers_an_object_that_has_no_checksum(self) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT)
        stored = ingestion.store(ETAG_CONTRACT, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED]
        assert ingestion.claimed_generations() == [ETAG_GENERATION_PREFIX + stored.etag]


class TestObjectWithoutChecksum:
    def test_sha256_rejects_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REJECTED]

    def test_sha256_publishes_exactly_one_checksum_missing_rejection(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        ingestion.notify(notified(stored))

        published = ingestion.lake.sink.published
        assert type_counts(published) == ONLY_REJECTION
        assert [envelope.id for envelope in published] == [
            rejection_id(notified(stored))
        ]
        assert published[0].detail["reason"] == RejectionReason.CHECKSUM_MISSING.value

    def test_sha256_over_a_versioned_source_rejects_it_under_the_version_id(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REJECTED]
        assert published_ids(ingestion.lake, EventType.OBJECT_REJECTED) == [
            rejection_id(notified(stored))
        ]
        assert receipt_generations(
            ingestion.lake, TABLE_REF, ReceiptStatus.REJECTED
        ) == [VERSION_ID_GENERATION_PREFIX + str(stored.version_id)]

    def test_sha256_never_reads_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        ingestion.notify(notified(stored))

        assert ingestion.objects.steps_of(stored.key) == [Step.CHECKSUM_HEAD]

    def test_sha256_never_registers_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        ingestion.notify(notified(stored))

        assert ingestion.lake.catalog_partition_values(SHA256_CONTRACT) == set()
        assert committed_generations(ingestion) == []

    def test_sha256_acknowledges_it_with_a_rejected_receipt(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes[0].disposition is Disposition.TERMINAL
        assert receipt_generations(
            ingestion.lake, TABLE_REF, ReceiptStatus.REJECTED
        ) == [ETAG_GENERATION_PREFIX + stored.etag]

    def test_sha256_does_not_reject_it_again_when_it_is_redelivered(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", checksum=None)
        ingestion.notify(notified(stored))

        ingestion.notify(notified(stored))

        assert published_ids(ingestion.lake, EventType.OBJECT_REJECTED) == [
            rejection_id(notified(stored))
        ]

    def test_sha256_rejects_only_the_objects_without_a_checksum_in_a_batch(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        first = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        unchecked = ingestion.store(
            SHA256_CONTRACT, "part-1.parquet", OTHER_DATA, checksum=None
        )
        third = ingestion.store(
            SHA256_CONTRACT, "part-2.parquet", OTHER_DATA, OTHER_DATA_CHECKSUM
        )

        outcomes = ingestion.notify(
            notified(first), notified(unchecked), notified(third)
        )

        assert outcomes == [
            IngestOutcome.REGISTERED,
            IngestOutcome.REJECTED,
            IngestOutcome.REGISTERED,
        ]
        assert announced_keys(ingestion.lake) == {first.key.key, third.key.key}


class TestChecksumChangedBetweenHeads:
    def test_sha256_supersedes_the_object(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]

    def test_sha256_registers_nothing_for_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        ingestion.notify(notified(stored))

        assert published_ids(ingestion.lake, EventType.PARTITION_AVAILABLE) == []
        assert ingestion.lake.catalog_partition_values(SHA256_CONTRACT) == set()
        assert committed_generations(ingestion) == []

    def test_sha256_supersedes_an_object_whose_checksum_vanished(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.objects.report_checksums(CHECKSUM)
        ingestion.objects.put(stored.key, DATA)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert committed_generations(ingestion) == []


class TestUnparseableObject:
    def test_sha256_supersedes_it_when_its_checksum_changed_during_the_read(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]

    def test_sha256_completes_the_claim_as_superseded_when_its_checksum_changed_during_the_read(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        ingestion.notify(notified(stored))
        redelivered = ingestion.notify(notified(stored))

        assert redelivered == [IngestOutcome.DUPLICATE]
        assert published_ids(ingestion.lake, EventType.OBJECT_REJECTED) == []
        assert ingestion.lake.sink.published == ()
        assert ingestion.completed_statuses() == [ReceiptStatus.SUPERSEDED]
        assert ingestion.superseded_generations() == [SHA256_PREFIX + CHECKSUM.sha256]
        assert receipt_count(ingestion.lake, TABLE_REF) == 1

    def test_sha256_supersedes_it_when_its_checksum_vanished_during_the_read(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)
        ingestion.objects.report_checksums(CHECKSUM)
        ingestion.objects.put(stored.key, NOT_PARQUET)

        outcomes = ingestion.notify(notified(stored))
        ingestion.objects.report_checksums(CHECKSUM)
        redelivered = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert redelivered == [IngestOutcome.DUPLICATE]
        assert ingestion.lake.sink.published == ()
        assert ingestion.superseded_generations() == [SHA256_PREFIX + CHECKSUM.sha256]
        assert receipt_count(ingestion.lake, TABLE_REF) == 1

    def test_sha256_over_a_versioned_source_supersedes_it_when_its_checksum_changed(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT, versioned=True)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)
        ingestion.objects.report_checksums(CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(stored))
        redelivered = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.SUPERSEDED]
        assert redelivered == [IngestOutcome.DUPLICATE]
        assert ingestion.lake.sink.published == ()
        assert ingestion.superseded_generations() == [
            VERSION_ID_GENERATION_PREFIX + str(stored.version_id)
        ]
        assert receipt_count(ingestion.lake, TABLE_REF) == 1

    def test_sha256_still_registers_the_batch_mates_of_the_superseded_object(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        unparseable = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)
        mate = ingestion.store(SHA256_CONTRACT, "part-1.parquet")
        ingestion.objects.report_checksums(CHECKSUM, CHECKSUM, OTHER_CHECKSUM)

        outcomes = ingestion.notify(notified(unparseable), notified(mate))

        assert outcomes == [IngestOutcome.SUPERSEDED, IngestOutcome.REGISTERED]
        assert announced_keys(ingestion.lake) == {mate.key.key}

    def test_sha256_rejects_it_when_its_checksum_is_unchanged(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REJECTED]

    def test_sha256_heads_it_once_before_and_once_after_the_failed_read(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)

        ingestion.notify(notified(stored))

        assert ingestion.objects.heads_around_reads(stored.key) == (1, 1)

    def test_sha256_rejects_it_under_its_checksum_generation_with_the_parse_reason(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet", NOT_PARQUET)

        ingestion.notify(notified(stored))

        rejections = [
            envelope
            for envelope in ingestion.lake.sink.published
            if envelope.type is EventType.OBJECT_REJECTED
        ]
        assert len(rejections) == 1
        assert rejections[0].detail["reason"] != RejectionReason.CHECKSUM_MISSING.value
        assert receipt_generations(
            ingestion.lake, TABLE_REF, ReceiptStatus.REJECTED
        ) == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_etag_rejects_it_without_any_head(self) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT)
        stored = ingestion.store(ETAG_CONTRACT, "part-0.parquet", NOT_PARQUET)

        outcomes = ingestion.notify(notified(stored))

        assert outcomes == [IngestOutcome.REJECTED]
        assert ingestion.objects.steps_of(stored.key) == [Step.READ]
        assert ingestion.objects.head_flags() == []


class TestObjectReplacedBeforeIdentification:
    def test_sha256_supersedes_the_stale_notification(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stale = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", OTHER_DATA, OTHER_DATA_CHECKSUM
        )

        outcomes = ingestion.notify(notified(stale))

        assert outcomes == [IngestOutcome.SUPERSEDED]

    def test_sha256_writes_no_receipt_for_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stale = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", OTHER_DATA, OTHER_DATA_CHECKSUM
        )

        ingestion.notify(notified(stale))

        assert ingestion.receipts.claimed == []
        assert ingestion.receipts.completed == []
        assert receipt_count(ingestion.lake, TABLE_REF) == 0

    def test_sha256_publishes_and_reads_nothing_for_it(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stale = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.store(
            SHA256_CONTRACT, "part-0.parquet", OTHER_DATA, OTHER_DATA_CHECKSUM
        )

        ingestion.notify(notified(stale))

        assert ingestion.lake.sink.published == ()
        assert ingestion.objects.steps_of(stale.key) == [Step.CHECKSUM_HEAD]
        assert ingestion.lake.catalog_partition_values(SHA256_CONTRACT) == set()

    def test_sha256_reports_an_object_deleted_since_the_notification_as_removed(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stale = ingestion.store(SHA256_CONTRACT, "part-0.parquet")
        ingestion.lake.objects.delete(stale.key)

        outcomes = ingestion.notify(notified(stale))

        assert outcomes == [IngestOutcome.OBJECT_REMOVED]
        assert receipt_count(ingestion.lake, TABLE_REF) == 0

    def test_sha256_still_registers_the_fresh_objects_of_the_batch(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stale = ingestion.store(SHA256_CONTRACT, "part-0.parquet", OTHER_DATA)
        ingestion.store(SHA256_CONTRACT, "part-0.parquet", DATA, CHECKSUM)
        fresh = ingestion.store(SHA256_CONTRACT, "part-1.parquet")

        outcomes = ingestion.notify(notified(stale), notified(fresh))

        assert outcomes == [IngestOutcome.SUPERSEDED, IngestOutcome.REGISTERED]
        assert ingestion.claimed_generations() == [SHA256_PREFIX + CHECKSUM.sha256]
        assert announced_keys(ingestion.lake) == {fresh.key.key}


class TestTablesWithDifferentIntegrity:
    @pytest.mark.parametrize(("sha256_contract", "etag_contract"), MIXED_TABLES)
    def test_only_the_sha256_table_rejects_objects_without_a_checksum(
        self, sha256_contract: TableContract, etag_contract: TableContract
    ) -> None:
        ingestion = Ingestion.over(sha256_contract, etag_contract)
        strict = ingestion.store(sha256_contract, "part-0.parquet", checksum=None)
        lenient = ingestion.store(etag_contract, "part-0.parquet", checksum=None)

        outcomes = ingestion.notify(notified(strict), notified(lenient))

        assert outcomes == [IngestOutcome.REJECTED, IngestOutcome.REGISTERED]

    @pytest.mark.parametrize(("sha256_contract", "etag_contract"), MIXED_TABLES)
    def test_only_the_sha256_table_heads_its_objects(
        self, sha256_contract: TableContract, etag_contract: TableContract
    ) -> None:
        ingestion = Ingestion.over(sha256_contract, etag_contract)
        strict = ingestion.store(sha256_contract, "part-0.parquet", checksum=None)
        lenient = ingestion.store(etag_contract, "part-0.parquet", checksum=None)

        ingestion.notify(notified(strict), notified(lenient))

        assert ingestion.objects.steps_of(strict.key) == [Step.CHECKSUM_HEAD]
        assert ingestion.objects.steps_of(lenient.key) == [Step.READ]

    @pytest.mark.parametrize(("sha256_contract", "etag_contract"), MIXED_TABLES)
    def test_each_table_records_its_own_kind_of_generation(
        self, sha256_contract: TableContract, etag_contract: TableContract
    ) -> None:
        ingestion = Ingestion.over(sha256_contract, etag_contract)
        strict = ingestion.store(sha256_contract, "part-0.parquet")
        lenient = ingestion.store(etag_contract, "part-0.parquet")

        outcomes = ingestion.notify(notified(strict), notified(lenient))

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert receipt_generations(
            ingestion.lake, table_of(sha256_contract), ReceiptStatus.COMMITTED
        ) == [SHA256_PREFIX + CHECKSUM.sha256]
        assert receipt_generations(
            ingestion.lake, table_of(etag_contract), ReceiptStatus.COMMITTED
        ) == [ETAG_GENERATION_PREFIX + lenient.etag]


class TestDuplicatesAfterIdentification:
    def test_sha256_collapses_two_notifications_that_identify_the_same_object(
        self,
    ) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        outcomes = ingestion.notify(notified(stored), with_checksum(stored))

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert ingestion.claimed_generations() == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_sha256_collapses_a_repeated_notification_of_one_object(self) -> None:
        ingestion = Ingestion.over(SHA256_CONTRACT)
        stored = ingestion.store(SHA256_CONTRACT, "part-0.parquet")

        outcomes = ingestion.notify(notified(stored), notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert ingestion.claimed_generations() == [SHA256_PREFIX + CHECKSUM.sha256]

    def test_etag_collapses_a_repeated_notification_of_one_object(self) -> None:
        ingestion = Ingestion.over(ETAG_CONTRACT)
        stored = ingestion.store(ETAG_CONTRACT, "part-0.parquet")

        outcomes = ingestion.notify(notified(stored), notified(stored))

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert ingestion.claimed_generations() == [ETAG_GENERATION_PREFIX + stored.etag]
