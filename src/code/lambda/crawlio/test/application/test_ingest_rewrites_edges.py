from collections import Counter
from collections.abc import Callable
from dataclasses import replace

import pytest
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.state import ClaimStatus

from .ingest_fixtures import NOT_PARQUET
from .integrity_fixtures import DATA, ETAG, OTHER_DATA, SHA256, notified
from .rewrite_fixtures import (
    NO_CALLS,
    REDELIVERY,
    THIRD_DELIVERY,
    Calls,
    Reopening,
    Rewriting,
    announcement_ids,
    announcement_of,
    publish_fails_second_time,
    rejection_ids,
    rejection_of,
    write_evidence,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
CHECKSUM_HEADS_OF_AN_IN_FLIGHT_RESUME = {ETAG: 0, SHA256: 1}
MIDDLE_SEQUENCER = "0000000000000009"
OLDER_SEQUENCER = "0000000000000003"
NEWEST_SEQUENCER = "000000000000000F"
REJECTED_OBJECTS = [
    pytest.param(ETAG, NOT_PARQUET, True, id="etag-not-parquet"),
    pytest.param(SHA256, NOT_PARQUET, True, id="sha256-not-parquet"),
    pytest.param(SHA256, DATA, False, id="sha256-checksum-missing"),
]
STALE_AFTER_THREE_WRITES = [
    pytest.param(ETAG, 0, NO_CALLS, id="etag-first-write"),
    pytest.param(ETAG, 1, NO_CALLS, id="etag-second-write"),
    pytest.param(ETAG, 2, NO_CALLS, id="etag-latest-write"),
    pytest.param(SHA256, 0, NO_CALLS, id="sha256-first-write"),
    pytest.param(SHA256, 1, NO_CALLS, id="sha256-second-write"),
    pytest.param(SHA256, 2, NO_CALLS, id="sha256-latest-write"),
]


def finishing_as_a_competitor(scene: Rewriting) -> Callable[[Reopening], None]:
    def finish(reopening: Reopening) -> None:
        competitor = scene.lake.receipts.claim(reopening.version, DEFAULT_LEASE)
        scene.lake.receipts.complete(
            competitor,
            replace(
                scene.committed_receipt(reopening.version, write_ordinal=1),
                sequencer=reopening.evidence.sequencer,
                last_modified=reopening.evidence.last_modified,
            ),
        )

    return finish


class TestACompetitorFinishingTheReopenedWrite:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_rewrite_finished_between_the_reopen_and_the_claim_is_a_duplicate(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.when_reopened(finishing_as_a_competitor(scene))
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.DUPLICATE
        assert [claim.status for claim in scene.receipts.claims] == [
            ClaimStatus.FINALIZED,
            ClaimStatus.FINALIZED,
        ]
        assert (delta.reads, delta.opens, delta.glue) == (0, 0, 0)
        assert scene.lake.sink.published == ()
        assert scene.stored_receipt(stored).write_ordinal == 1

    @pytest.mark.parametrize("mode", MODES)
    def test_many_workers_reopening_one_rewrite_have_one_winner_and_one_new_id(
        self, mode: IntegrityMode
    ) -> None:
        workers = 4
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.meet_after_finalized_claims(workers)

        outcomes = scene.deliver_concurrently(notified(rewrite), workers)

        assert Counter(outcomes) == Counter(
            [IngestOutcome.REGISTERED] + [IngestOutcome.DUPLICATE] * (workers - 1)
        )
        assert Counter(item.reopened for item in scene.receipts.reopenings) == Counter(
            {True: 1, False: workers - 1}
        )
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert scene.receipts.acquired_ordinals() == [1]


class TestARejectedReopenedWriteIsStagedAndResumedUnderItsOrdinal:
    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_the_staged_intent_carries_the_rejection_id_and_the_new_evidence(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write(data, checksummed=checksummed)
        assert scene.deliver(first) is IngestOutcome.REJECTED
        rewrite = scene.write(data, checksummed=checksummed)

        outcome = scene.deliver(rewrite, REDELIVERY)

        version = scene.identified(first)
        staged = scene.receipts.intents[-1]
        assert outcome is IngestOutcome.RETRY
        assert staged.write_ordinal == 1
        assert staged.envelope_ids == (rejection_of(version, write_ordinal=1),)
        assert staged.intended_receipt == scene.rejected_receipt(
            rewrite, write_ordinal=1
        )

    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_the_resume_completes_the_rejection_without_reading_or_calling_glue(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write(data, checksummed=checksummed)
        scene.deliver(first)
        rewrite = scene.write(data, checksummed=checksummed)
        scene.deliver(rewrite, REDELIVERY)
        before = scene.calls()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        version = scene.identified(first)
        assert outcome is IngestOutcome.REJECTED
        assert scene.calls() - before == NO_CALLS
        assert rejection_ids(scene.lake) == [
            rejection_of(version),
            rejection_of(version, write_ordinal=1),
        ]
        assert scene.stored_receipt(version) == scene.rejected_receipt(
            rewrite, write_ordinal=1
        )
        assert scene.receipts.acquired_ordinals() == [0, 1, 1]


class TestAnEmptyEtagObjectIsRejectedWithoutAFencedLastModified:
    def test_a_rewrite_with_a_greater_sequencer_is_rejected_again_under_w1(
        self,
    ) -> None:
        scene = Rewriting(ETAG)
        first = scene.write(b"")
        assert scene.deliver(first) is IngestOutcome.REJECTED
        rewrite = scene.write(b"")
        version = scene.identified(first)
        first_receipt = replace(scene.rejected_receipt(first), last_modified=None)
        assert scene.stored_receipt(version) == first_receipt

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.REJECTED
        assert scene.stored_receipt(version) == replace(
            scene.rejected_receipt(rewrite, write_ordinal=1), last_modified=None
        )
        assert rejection_ids(scene.lake) == [
            rejection_of(version),
            rejection_of(version, write_ordinal=1),
        ]

    def test_a_rewrite_without_a_usable_sequencer_has_nothing_to_compare_and_is_a_duplicate(
        self,
    ) -> None:
        scene = Rewriting(ETAG)
        first = scene.write(b"")
        scene.deliver(first)
        rewrite = scene.write(b"")
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(rewrite), sequencer=None), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert scene.receipts.reopenings == []


class TestAStaleDeliveryResumingAStagedReopenedClaim:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_staged_newer_evidence_is_what_completes_the_claim(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write(sequencer=MIDDLE_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write(sequencer=NEWEST_SEQUENCER)
        assert scene.deliver(rewrite, REDELIVERY) is IngestOutcome.RETRY
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(first), sequencer=OLDER_SEQUENCER), THIRD_DELIVERY
        )

        version = scene.identified(first)
        reopened_id = announcement_of(scene.contract, version, write_ordinal=1)
        assert outcome is IngestOutcome.REGISTERED
        assert scene.calls() - before == Calls(
            checksum_heads=CHECKSUM_HEADS_OF_AN_IN_FLIGHT_RESUME[mode]
        )
        assert announcement_ids(scene.lake)[1:] == [reopened_id]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )

    @pytest.mark.parametrize("mode", MODES)
    def test_the_newest_notification_is_then_a_duplicate_without_calls(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write(sequencer=MIDDLE_SEQUENCER)
        scene.deliver(first)
        rewrite = scene.write(sequencer=NEWEST_SEQUENCER)
        scene.deliver(rewrite, REDELIVERY)
        scene.deliver_verbatim(
            replace(notified(first), sequencer=OLDER_SEQUENCER), THIRD_DELIVERY
        )
        before = scene.calls()

        outcome = scene.deliver(rewrite, "message-4")

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert [item.reopened for item in scene.receipts.reopenings] == [True]
        assert len(announcement_ids(scene.lake)) == 2


class TestRepeatedRewrites:
    @pytest.mark.parametrize("mode", MODES)
    def test_each_generation_counts_its_own_rewrites(self, mode: IntegrityMode) -> None:
        scene = Rewriting(mode)
        a_first = scene.write(DATA)
        scene.deliver(a_first)
        b_first = scene.write(OTHER_DATA)
        scene.deliver(b_first, REDELIVERY)
        a_again = scene.write(DATA)
        outcomes = [scene.deliver(a_again, THIRD_DELIVERY)]
        b_again = scene.write(OTHER_DATA)
        outcomes.append(scene.deliver(b_again, "message-4"))

        a_version = scene.identified(a_first)
        b_version = scene.identified(b_first)
        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, a_version),
            announcement_of(scene.contract, b_version),
            announcement_of(scene.contract, a_version, write_ordinal=1),
            announcement_of(scene.contract, b_version, write_ordinal=1),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 0, 1, 1]
        assert scene.stored_receipt(a_version).write_ordinal == 1
        assert scene.stored_receipt(b_version).write_ordinal == 1

    @pytest.mark.parametrize(
        ("mode", "redelivered", "expected"), STALE_AFTER_THREE_WRITES
    )
    def test_no_earlier_write_is_a_rewrite_after_the_second_rewrite(
        self, mode: IntegrityMode, redelivered: int, expected: Calls
    ) -> None:
        scene = Rewriting(mode)
        writes = [scene.write() for _ in range(3)]
        for number, written in enumerate(writes, 1):
            assert scene.deliver(written, f"write-{number}") is IngestOutcome.REGISTERED
        before = scene.calls()

        outcome = scene.deliver(writes[redelivered], "redelivery")

        version = scene.identified(writes[0])
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == expected
        assert len(announcement_ids(scene.lake)) == 3
        assert scene.receipts.acquired_ordinals() == [0, 1, 2]
        assert [item.reopened for item in scene.receipts.reopenings] == [True, True]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            writes[2], write_ordinal=2
        )
