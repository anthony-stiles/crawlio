from collections import Counter

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode

from .integrity_fixtures import DATA, ETAG, OTHER_DATA, SHA256, notified
from .rewrite_fixtures import (
    NO_CALLS,
    REDELIVERY,
    THIRD_DELIVERY,
    Calls,
    Rewriting,
    announcement_ids,
    announcement_of,
    publish_fails_second_time,
    write_evidence,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
REDELIVERED_OLDER_WRITE = 0
REDELIVERED_LATEST_WRITE = 1
STALE_REDELIVERIES = [
    pytest.param(ETAG, REDELIVERED_OLDER_WRITE, NO_CALLS, id="etag-older"),
    pytest.param(ETAG, REDELIVERED_LATEST_WRITE, NO_CALLS, id="etag-equal"),
    pytest.param(SHA256, REDELIVERED_OLDER_WRITE, NO_CALLS, id="sha256-older"),
    pytest.param(SHA256, REDELIVERED_LATEST_WRITE, NO_CALLS, id="sha256-equal"),
]


class TestARepeatedGenerationIsReinspectedAfterItWasReplaced:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_to_b_to_a_announces_the_returning_bytes_under_w1(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        a = scene.write(DATA)
        outcomes = [scene.deliver(a)]
        b = scene.write(OTHER_DATA)
        outcomes.append(scene.deliver(b, REDELIVERY))
        returning = scene.write(DATA)
        outcomes.append(scene.deliver(returning, THIRD_DELIVERY))

        a_version = scene.identified(a)
        b_version = scene.identified(b)
        assert outcomes == [IngestOutcome.REGISTERED] * 3
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, a_version),
            announcement_of(scene.contract, b_version),
            announcement_of(scene.contract, a_version, write_ordinal=1),
        ]
        assert scene.stored_receipt(a_version) == scene.committed_receipt(
            returning, write_ordinal=1
        )
        assert scene.stored_receipt(b_version) == scene.committed_receipt(b, rows=5)
        assert scene.receipts.acquired_ordinals() == [0, 0, 1]

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "removal_notified", [False, True], ids=["silent-delete", "announced-delete"]
    )
    def test_an_identical_rewrite_after_a_delete_is_announced_under_w1(
        self, mode: IntegrityMode, removal_notified: bool
    ) -> None:
        scene = Rewriting(mode)
        original = scene.write()
        assert scene.deliver(original) is IngestOutcome.REGISTERED
        scene.remove()
        if removal_notified:
            scene.deliver_removal(REDELIVERY)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        version = scene.identified(original)
        assert outcome is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )

    @pytest.mark.parametrize(("mode", "redelivered", "expected"), STALE_REDELIVERIES)
    def test_a_stale_redelivery_after_the_rewrite_is_a_duplicate_without_s3_or_glue(
        self, mode: IntegrityMode, redelivered: int, expected: Calls
    ) -> None:
        scene = Rewriting(mode)
        writes = [scene.write()]
        scene.deliver(writes[0])
        writes.append(scene.write())
        assert scene.deliver(writes[1], REDELIVERY) is IngestOutcome.REGISTERED
        before = scene.calls()

        outcome = scene.deliver(writes[redelivered], THIRD_DELIVERY)

        version = scene.identified(writes[0])
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == expected
        assert len(announcement_ids(scene.lake)) == 2
        assert scene.stored_receipt(version) == scene.committed_receipt(
            writes[1], write_ordinal=1
        )
        assert scene.receipts.acquired_ordinals() == [0, 1]


class TestConcurrentReopens:
    @pytest.mark.parametrize("mode", MODES)
    def test_two_workers_reopening_one_rewrite_have_one_winner_and_one_new_id(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.meet_after_finalized_claims(2)

        outcomes = scene.deliver_concurrently(notified(rewrite), 2)

        assert Counter(outcomes) == Counter(
            [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        )
        assert sorted(item.reopened for item in scene.receipts.reopenings) == [
            False,
            True,
        ]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert scene.receipts.completed == [
            scene.committed_receipt(rewrite, write_ordinal=1)
        ]
        assert scene.receipts.acquired_ordinals() == [1]


class TestAStagedResumeOfAReopenedClaim:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_resume_publishes_the_staged_ordinal_id_without_touching_s3_or_glue(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()
        assert scene.deliver(rewrite, REDELIVERY) is IngestOutcome.RETRY
        staged = scene.receipts.intents[-1]
        before = scene.calls()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        version = scene.identified(first)
        reopened_id = announcement_of(scene.contract, version, write_ordinal=1)
        assert outcome is IngestOutcome.REGISTERED
        assert staged.envelope_ids == (reopened_id,)
        assert scene.calls() - before == NO_CALLS
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            reopened_id,
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )
        assert scene.receipts.acquired_ordinals() == [0, 1, 1]
