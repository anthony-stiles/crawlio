from dataclasses import replace

import pytest
from crawlio.adapters.faults.crash_plan import CrashTiming, FailurePoint, PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import Sequencer, WriteEvidence
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.errors import TransientError

from .integrity_fixtures import ETAG, SHA256, notified
from .rewrite_fixtures import (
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
STORED_SEQUENCER = "00000000000000AB"
OLDER_SEQUENCER = "0000000000000003"
GREATER_SEQUENCER = "00000000000000FF"
UNUSABLE_SEQUENCERS = [None, "not-hex", "0x00AB", "1" + "0" * 32]
SAME_AS_STORED = ["ab", "AB", "00AB", "00000000000000ab", "0" * 16 + STORED_SEQUENCER]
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


def head_fails_transiently() -> FailurePoint:
    return FailurePoint(
        PortCall.OBJECTS_HEAD, CrashTiming.BEFORE, TransientError("head", "SlowDown")
    )


class TestAnEtagHeadThatCannotAnswerLeavesTheReceiptAlone:
    @pytest.mark.parametrize("notified_sequencer", UNUSABLE_SEQUENCERS)
    def test_a_transient_head_failure_retries_and_the_redelivery_reopens(
        self, notified_sequencer: str | None
    ) -> None:
        scene = Rewriting(ETAG, failures=[head_fails_transiently()])
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        receipt_before = scene.stored_receipt(stored)
        rewrite = scene.write()
        notification = replace(notified(rewrite), sequencer=notified_sequencer)

        failed = scene.deliver_verbatim(notification, REDELIVERY)

        assert failed is IngestOutcome.RETRY
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored) == receipt_before
        assert scene.lake.sink.published == ()
        before = scene.calls()
        retried = scene.deliver_verbatim(notification, THIRD_DELIVERY)
        assert retried is IngestOutcome.REGISTERED
        assert (scene.calls() - before).heads == 1
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]


class TestSequencersAreComparedByValueNotBySpelling:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("spelling", SAME_AS_STORED)
    def test_another_spelling_of_the_stored_sequencer_is_a_duplicate_without_a_reopen(
        self, mode: IntegrityMode, spelling: str
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write(sequencer=STORED_SEQUENCER)
        stored = scene.seed(written, write_evidence(written))
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=spelling), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored).write_ordinal == 0

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("spelling", ["b", "B", "0B", "9"])
    def test_a_short_sequencer_that_is_numerically_smaller_is_not_a_rewrite(
        self, mode: IntegrityMode, spelling: str
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write(sequencer=STORED_SEQUENCER)
        scene.seed(written, write_evidence(written))

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=spelling), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.receipts.reopenings == []

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("spelling", ["1000", "ff", "FF", "00FF"])
    def test_a_short_sequencer_that_is_numerically_greater_reopens_with_its_value(
        self, mode: IntegrityMode, spelling: str
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=STORED_SEQUENCER)
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        identified_last_modified = rewrite.last_modified if mode is SHA256 else None

        outcome = scene.deliver_verbatim(
            replace(notified(rewrite), sequencer=spelling), REDELIVERY
        )

        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.reopenings == [
            Reopening(
                stored,
                WriteEvidence(Sequencer(spelling), identified_last_modified),
                True,
            )
        ]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]


class TestTheSequencerOutranksLastModified:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_greater_sequencer_reopens_although_the_stored_write_is_newer_in_time(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=STORED_SEQUENCER)
        rewrite = scene.write(sequencer=GREATER_SEQUENCER)
        stored = scene.seed(
            first,
            replace(
                last_modified_evidence_leading(rewrite, REWRITE_GAP),
                sequencer=sequencer_of(first),
            ),
        )

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.REGISTERED
        assert [item.reopened for item in scene.receipts.reopenings] == [True]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]

    @pytest.mark.parametrize("mode", MODES)
    def test_an_older_sequencer_is_a_duplicate_although_the_object_is_newer_in_time(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=STORED_SEQUENCER)
        stored = scene.seed(first, write_evidence(first))
        newer_object = scene.write(sequencer=OLDER_SEQUENCER)
        before = scene.calls()

        outcome = scene.deliver(newer_object, REDELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored).write_ordinal == 0


class TestWithAStoredSequencerAndNoUsableNotifiedOne:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("notified_sequencer", UNUSABLE_SEQUENCERS)
    def test_last_modified_decides_and_an_unchanged_object_is_a_duplicate(
        self, mode: IntegrityMode, notified_sequencer: str | None
    ) -> None:
        scene = Rewriting(mode)
        written = scene.write()
        stored = scene.seed(written, write_evidence(written))
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(written), sequencer=notified_sequencer), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == HEADS_THAT_FIND_NO_REWRITE[mode]
        assert scene.receipts.reopenings == []
        assert scene.stored_receipt(stored).write_ordinal == 0

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("notified_sequencer", UNUSABLE_SEQUENCERS)
    def test_a_newer_object_is_reopened_under_last_modified_alone(
        self, mode: IntegrityMode, notified_sequencer: str | None
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()

        outcome = scene.deliver_verbatim(
            replace(notified(rewrite), sequencer=notified_sequencer), REDELIVERY
        )

        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.reopenings == [
            Reopening(stored, WriteEvidence(last_modified=rewrite.last_modified), True)
        ]


class TestAnyFinalReceiptCanBeReopened:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("status", FINAL_STATUSES)
    def test_a_greater_sequencer_registers_the_rewrite_under_w1(
        self, mode: IntegrityMode, status: ReceiptStatus
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first), status)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert scene.stored_receipt(stored) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )


VERSIONED_REDELIVERIES = [
    pytest.param(ETAG, None, NO_CALLS, id="etag-none"),
    pytest.param(ETAG, "not-hex", NO_CALLS, id="etag-not-hex"),
    pytest.param(ETAG, OLDER_SEQUENCER, NO_CALLS, id="etag-older"),
    pytest.param(ETAG, GREATER_SEQUENCER, NO_CALLS, id="etag-greater"),
    pytest.param(SHA256, None, Calls(checksum_heads=1), id="sha256-none"),
    pytest.param(SHA256, "not-hex", Calls(checksum_heads=1), id="sha256-not-hex"),
    pytest.param(SHA256, OLDER_SEQUENCER, NO_CALLS, id="sha256-older"),
    pytest.param(
        SHA256, GREATER_SEQUENCER, Calls(checksum_heads=1), id="sha256-greater"
    ),
]


class TestAVersionedGenerationNeverReachesTheReopen:
    @pytest.mark.parametrize(
        ("mode", "notified_sequencer", "expected"), VERSIONED_REDELIVERIES
    )
    def test_no_sequencer_makes_a_final_versioned_write_reopen(
        self, mode: IntegrityMode, notified_sequencer: str | None, expected: Calls
    ) -> None:
        scene = Rewriting(mode, versioned=True)
        first = scene.write(sequencer=STORED_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        before = scene.calls()

        outcome = scene.deliver_verbatim(
            replace(notified(first), sequencer=notified_sequencer), REDELIVERY
        )

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.receipts.reopenings == []
        assert scene.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 0
        assert scene.calls() - before == expected

    @pytest.mark.parametrize("mode", MODES)
    def test_a_rewrite_of_a_versioned_key_is_a_new_generation_at_ordinal_zero(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, versioned=True)
        first = scene.write()
        second = scene.write()

        outcomes = [scene.deliver(first), scene.deliver(second, REDELIVERY)]

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, scene.identified(first)),
            announcement_of(scene.contract, scene.identified(second)),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 0]
        assert scene.receipts.reopenings == []
