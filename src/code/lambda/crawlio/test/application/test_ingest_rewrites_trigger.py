from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import WriteEvidence
from crawlio.domain.state import ClaimStatus, ReceiptStatus

from .integrity_fixtures import (
    CHECKSUM,
    ETAG,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    SHA256,
    notified,
)
from .rewrite_fixtures import (
    CHECKSUM_HEADS_PER_REGISTRATION,
    IDENTIFYING_CALLS,
    NO_CALLS,
    REDELIVERY,
    REWRITE_GAP,
    THIRD_DELIVERY,
    Calls,
    Reopening,
    Rewriting,
    announcement_ids,
    announcement_of,
    last_modified_evidence_leading,
    sequencer_of,
    write_evidence,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
PLAIN_HEADS_THAT_SUPPLY_LAST_MODIFIED = {ETAG: 1, SHA256: 0}
UNUSABLE_SEQUENCERS = [None, "not-hex"]
STORED_SEQUENCER = "0000000000000009"
OLDER_SEQUENCER = "0000000000000003"
STALE_REDELIVERIES = [
    pytest.param(ETAG, OLDER_SEQUENCER, NO_CALLS, id="etag-older"),
    pytest.param(ETAG, STORED_SEQUENCER, NO_CALLS, id="etag-equal"),
    pytest.param(SHA256, OLDER_SEQUENCER, NO_CALLS, id="sha256-older"),
    pytest.param(SHA256, STORED_SEQUENCER, NO_CALLS, id="sha256-equal"),
]


def remove_object(scene: Rewriting) -> None:
    scene.remove()


def overwrite_object(scene: Rewriting) -> None:
    scene.overwrite_with(OTHER_DATA)


class TestAVersionedGenerationIsNeverReopened:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_redelivery_with_a_greater_sequencer_stays_duplicate(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, versioned=True)
        first = scene.write()
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        before = scene.calls()
        greater = replace(notified(first), sequencer=scene.next_sequencer())

        outcome = scene.deliver_verbatim(greater, REDELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == IDENTIFYING_CALLS[mode]
        assert scene.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 0
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, scene.identified(first))
        ]


class TestTheNotifiedSequencerDecidesWithoutAnyHead:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_greater_sequencer_reopens_the_generation(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        identified_last_modified = rewrite.last_modified if mode is SHA256 else None
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.reopenings == [
            Reopening(
                stored,
                WriteEvidence(sequencer_of(rewrite), identified_last_modified),
                True,
            )
        ]
        assert delta.heads == 0
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]

    @pytest.mark.parametrize("mode", MODES)
    def test_winning_the_reopen_claims_again_with_the_next_ordinal(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.seed(first, write_evidence(first))
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.REGISTERED
        assert [claim.status for claim in scene.receipts.claims] == [
            ClaimStatus.FINALIZED,
            ClaimStatus.ACQUIRED,
        ]
        assert scene.receipts.acquired_ordinals() == [1]

    @pytest.mark.parametrize(
        ("mode", "notified_sequencer", "expected"), STALE_REDELIVERIES
    )
    def test_a_stale_or_equal_sequencer_is_a_duplicate_without_s3_or_glue_calls(
        self, mode: IntegrityMode, notified_sequencer: str, expected: Calls
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write(sequencer=STORED_SEQUENCER)
        stored = scene.seed(written, write_evidence(written))
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=notified_sequencer), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == expected
        assert not any(reopening.reopened for reopening in scene.receipts.reopenings)
        assert scene.stored_receipt(stored).write_ordinal == 0


class TestWithoutANotifiedSequencerOneHeadSuppliesLastModified:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("notified_sequencer", UNUSABLE_SEQUENCERS)
    def test_an_unusable_notified_sequencer_falls_back_to_last_modified(
        self, mode: IntegrityMode, notified_sequencer: str | None
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        notification = replace(notified(rewrite), sequencer=notified_sequencer)
        before = scene.calls()

        outcome = scene.deliver_verbatim(notification, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.reopenings == [
            Reopening(stored, WriteEvidence(last_modified=rewrite.last_modified), True)
        ]
        assert delta.heads == PLAIN_HEADS_THAT_SUPPLY_LAST_MODIFIED[mode]
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]

    @pytest.mark.parametrize("mode", MODES)
    def test_a_stored_receipt_without_a_sequencer_is_compared_by_last_modified(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, WriteEvidence(last_modified=first.last_modified))
        rewrite = scene.write()
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.reopenings == [
            Reopening(stored, write_evidence(rewrite), True)
        ]
        assert delta.heads == PLAIN_HEADS_THAT_SUPPLY_LAST_MODIFIED[mode]
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]

    @pytest.mark.parametrize(
        "stored_head_start", [timedelta(0), REWRITE_GAP], ids=["equal", "newer"]
    )
    def test_a_stored_last_modified_not_older_than_the_identify_head_is_a_duplicate(
        self, stored_head_start: timedelta
    ) -> None:
        scene = Rewriting(SHA256)
        first = scene.write()
        rewrite = scene.write()
        stored = scene.seed(
            first, last_modified_evidence_leading(rewrite, stored_head_start)
        )
        receipt_before = scene.stored_receipt(stored)
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == Calls(checksum_heads=1)
        assert not any(reopening.reopened for reopening in scene.receipts.reopenings)
        assert scene.stored_receipt(stored) == receipt_before
        assert scene.lake.sink.published == ()

    @pytest.mark.parametrize("change", [remove_object, overwrite_object])
    def test_a_head_that_finds_a_newer_write_is_a_duplicate_and_leaves_the_receipt(
        self, change: Callable[[Rewriting], None]
    ) -> None:
        scene = Rewriting(ETAG)
        first = scene.write()
        stored = scene.seed(first, WriteEvidence(last_modified=first.last_modified))
        receipt_before = scene.stored_receipt(stored)
        rewrite = scene.write()
        change(scene)
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == Calls(heads=1)
        assert scene.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 0
        assert scene.stored_receipt(stored) == receipt_before
        assert scene.lake.sink.published == ()


class TestWithoutComparableEvidenceTheReceiptIsLeftAlone:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_pre_aba_receipt_is_a_duplicate_without_calls(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, None)
        receipt_before = scene.stored_receipt(stored)
        rewrite = scene.write()
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == IDENTIFYING_CALLS[mode]
        assert scene.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 0
        assert scene.stored_receipt(stored) == receipt_before

    @pytest.mark.parametrize("mode", MODES)
    def test_an_unusable_sequencer_against_a_stored_sequencer_alone_is_a_duplicate(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.seed(first, WriteEvidence(sequencer=sequencer_of(first)))
        rewrite = scene.write()
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(rewrite), sequencer="not-hex"), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == IDENTIFYING_CALLS[mode]
        assert scene.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 0


class TestTheReopenDecidesWhoRegistersTheRewrite:
    @pytest.mark.parametrize("mode", MODES)
    def test_losing_the_reopen_is_a_duplicate_without_glue_calls(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.competing_reopen(stored, write_evidence(rewrite))
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.DUPLICATE
        assert [reopening.reopened for reopening in scene.receipts.reopenings] == [
            False
        ]
        assert [claim.status for claim in scene.receipts.claims] == [
            ClaimStatus.FINALIZED
        ]
        assert (delta.glue, delta.reads, delta.opens) == (0, 0, 0)
        assert scene.lake.sink.published == ()

    @pytest.mark.parametrize("mode", MODES)
    def test_a_competitor_claiming_after_the_reopen_makes_the_rewrite_busy(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.when_reopened(scene.competing_claim)

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.BUSY
        assert scene.lake.sink.published == ()
        assert scene.probe(stored).status is ClaimStatus.BUSY
        scene.expire_leases()
        assert scene.deliver(rewrite, THIRD_DELIVERY) is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]

    def test_an_object_overwritten_after_the_reopen_supersedes_the_rewrite_in_etag_mode(
        self,
    ) -> None:
        scene = Rewriting(ETAG)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.overwrite_when_reopened(OTHER_DATA)

        outcome = scene.deliver(rewrite, REDELIVERY)

        final = scene.final_receipt(stored)
        assert outcome is IngestOutcome.SUPERSEDED
        assert final is not None
        assert (final.status, final.write_ordinal) == (ReceiptStatus.SUPERSEDED, 1)
        assert scene.lake.sink.published == ()

    def test_a_checksum_that_changed_after_the_reopen_supersedes_the_rewrite_in_sha256_mode(
        self,
    ) -> None:
        scene = Rewriting(SHA256)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.objects.report_checksums(CHECKSUM, OTHER_DATA_CHECKSUM)

        outcome = scene.deliver(rewrite, REDELIVERY)

        final = scene.final_receipt(stored)
        assert outcome is IngestOutcome.SUPERSEDED
        assert final is not None
        assert (final.status, final.write_ordinal) == (ReceiptStatus.SUPERSEDED, 1)
        assert scene.lake.sink.published == ()
