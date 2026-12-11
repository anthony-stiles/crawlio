from dataclasses import replace

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.state import ReceiptStatus

from .integrity_fixtures import DATA, ETAG, OTHER_DATA, SHA256, notified
from .rewrite_fixtures import (
    CHECKSUM_HEADS_PER_REGISTRATION,
    NO_CALLS,
    REDELIVERY,
    THIRD_DELIVERY,
    Calls,
    Rewriting,
    announcement_ids,
    announcement_of,
    write_evidence,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
LATE_REDELIVERY = "message-4"
LOWEST_SEQUENCER = "0000000000000003"
BELOW_SEQUENCER = "0000000000000007"
MARK_SEQUENCER = "0000000000000008"
ABOVE_SEQUENCER = "0000000000000009"
FINAL_STATUSES = [
    ReceiptStatus.COMMITTED,
    ReceiptStatus.QUARANTINED,
    ReceiptStatus.REJECTED,
    ReceiptStatus.IGNORED,
    ReceiptStatus.SUPERSEDED,
    ReceiptStatus.REMOVED,
]
HEADS_THAT_FIND_NO_REWRITE = {
    ETAG: Calls(heads=1),
    SHA256: Calls(checksum_heads=1),
}
LATE_FIRST_DELIVERY_CALLS = {
    ETAG: Calls(opens=1),
    SHA256: Calls(checksum_heads=1),
}


class TestAStaleRedeliveryNeedsNoObjectCallsOnceALaterWriteIsFinal:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "redelivered", [0, 1, 2], ids=["first-write", "second-write", "third-write"]
    )
    def test_a_to_b_to_a_redeliveries_are_duplicates_without_s3_or_glue_calls(
        self, mode: IntegrityMode, redelivered: int
    ) -> None:
        scene = Rewriting(mode)
        writes = [scene.write(DATA)]
        outcomes = [scene.deliver(writes[0])]
        writes.append(scene.write(OTHER_DATA))
        outcomes.append(scene.deliver(writes[1], REDELIVERY))
        writes.append(scene.write(DATA))
        outcomes.append(scene.deliver(writes[2], THIRD_DELIVERY))
        before = scene.calls()

        outcome = scene.deliver(writes[redelivered], LATE_REDELIVERY)

        a_version = scene.identified(writes[0])
        b_version = scene.identified(writes[1])
        assert outcomes == [IngestOutcome.REGISTERED] * 3
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, a_version),
            announcement_of(scene.contract, b_version),
            announcement_of(scene.contract, a_version, write_ordinal=1),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 0, 1]
        assert scene.stored_receipt(a_version) == scene.committed_receipt(
            writes[2], write_ordinal=1
        )
        assert scene.stored_receipt(b_version) == scene.committed_receipt(
            writes[1], rows=5
        )

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "removal_notified", [False, True], ids=["silent-delete", "announced-delete"]
    )
    def test_the_original_write_after_a_delete_and_restore_is_a_duplicate_without_calls(
        self, mode: IntegrityMode, removal_notified: bool
    ) -> None:
        scene = Rewriting(mode)
        original = scene.write()
        assert scene.deliver(original) is IngestOutcome.REGISTERED
        scene.remove()
        if removal_notified:
            scene.deliver_removal(REDELIVERY)
        restored = scene.write()
        assert scene.deliver(restored, THIRD_DELIVERY) is IngestOutcome.REGISTERED
        before = scene.calls()

        outcome = scene.deliver(original, LATE_REDELIVERY)

        version = scene.identified(original)
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            restored, write_ordinal=1
        )
        assert scene.receipts.acquired_ordinals() == [0, 1]


class TestAFinalReceiptOfAnyStatusWithAGreaterMark:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_makes_a_stale_redelivery_a_duplicate_without_s3_or_glue_calls(
        self, mode: IntegrityMode, status: ReceiptStatus
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write(sequencer=MARK_SEQUENCER)
        stored = scene.seed(written, write_evidence(written), status)
        receipt_before = scene.stored_receipt(stored)
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=BELOW_SEQUENCER), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored) == receipt_before


class TestABatchOfStaleRedeliveries:
    @pytest.mark.parametrize("mode", MODES)
    def test_is_all_duplicates_without_s3_or_glue_calls(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write(sequencer=MARK_SEQUENCER)
        stored = scene.seed(written, write_evidence(written))
        receipt_before = scene.stored_receipt(stored)
        before = scene.calls()

        outcomes = scene.deliver_batch(
            replace(notified(written), sequencer=BELOW_SEQUENCER),
            replace(notified(written), sequencer=LOWEST_SEQUENCER),
            correlation_id=REDELIVERY,
        )

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE]
        assert scene.calls() - before == NO_CALLS
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored) == receipt_before


class TestTheStaleShortcutNeverHidesAWrite:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_greater_sequencer_still_takes_the_rewrite_path_after_a_stale_one(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=MARK_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write(sequencer=ABOVE_SEQUENCER)
        before = scene.calls()
        stale = scene.deliver_verbatim(
            replace(notified(first), sequencer=BELOW_SEQUENCER), REDELIVERY
        )
        assert stale is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        version = scene.identified(first)
        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert delta.heads == 0
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )

    @pytest.mark.parametrize("mode", MODES)
    def test_a_first_delivery_of_a_write_without_a_receipt_keeps_the_identify_head(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        late = scene.write(OTHER_DATA, sequencer=BELOW_SEQUENCER)
        current = scene.write(DATA, sequencer=MARK_SEQUENCER)
        assert scene.deliver(current) is IngestOutcome.REGISTERED
        before = scene.calls()

        outcome = scene.deliver(late, REDELIVERY)

        assert outcome is IngestOutcome.SUPERSEDED
        assert scene.calls() - before == LATE_FIRST_DELIVERY_CALLS[mode]
        assert len(announcement_ids(scene.lake)) == 1


class TestOnlyAMatchingMarkWithASequencerShortcuts:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_moment_only_mark_keeps_the_identify_head(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=MARK_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write(sequencer=ABOVE_SEQUENCER)
        scene.settle_by_reconcile(first, rewrite)
        version = scene.identified(first)
        receipt_before = scene.stored_receipt(version)
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(first), sequencer=BELOW_SEQUENCER), REDELIVERY
        )

        assert receipt_before.sequencer is None
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == HEADS_THAT_FIND_NO_REWRITE[mode]
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(version) == receipt_before

    @pytest.mark.parametrize("mode", MODES)
    def test_the_sequencer_of_the_claimed_version_never_stands_in_for_the_mark(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write()
        version = scene.seed_moment_only_mark_claimed_under(written, MARK_SEQUENCER)
        receipt_before = scene.stored_receipt(version)
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=BELOW_SEQUENCER), REDELIVERY
        )

        assert receipt_before.sequencer is None
        assert receipt_before.version.sequencer == MARK_SEQUENCER
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == HEADS_THAT_FIND_NO_REWRITE[mode]
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(version) == receipt_before

    @pytest.mark.parametrize("mode", MODES)
    def test_another_version_id_is_not_matched_by_the_stale_shortcut(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, versioned=True)
        first = scene.write(sequencer=MARK_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        second = scene.write(sequencer=BELOW_SEQUENCER)
        before = scene.calls()

        outcome = scene.deliver(second, REDELIVERY)

        delta = scene.calls() - before
        assert second.version_id != first.version_id
        assert outcome is IngestOutcome.REGISTERED
        assert delta.heads == 0
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, scene.identified(first)),
            announcement_of(scene.contract, scene.identified(second)),
        ]
