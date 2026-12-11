from dataclasses import replace

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import Sequencer

from .ingest_fixtures import NOT_PARQUET
from .integrity_fixtures import DATA, ETAG, SHA256, notified
from .rewrite_fixtures import (
    REDELIVERY,
    Rewriting,
    publish_fails_second_time,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
UNUSABLE_SEQUENCERS = [None, "not-hex"]
REJECTED_OBJECTS = [
    pytest.param(ETAG, NOT_PARQUET, True, id="etag-not-parquet"),
    pytest.param(SHA256, NOT_PARQUET, True, id="sha256-not-parquet"),
    pytest.param(SHA256, DATA, False, id="sha256-checksum-missing"),
]


class TestARegisteredReceiptCarriesTheWriteEvidence:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_completed_receipt_carries_sequencer_and_last_modified(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()

        outcome = scene.deliver(first)

        expected = scene.committed_receipt(first)
        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.completed == [expected]
        assert scene.stored_receipt(scene.identified(first)) == expected

    @pytest.mark.parametrize("mode", MODES)
    def test_a_rewrite_is_completed_under_its_own_evidence_and_ordinal(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        expected = scene.committed_receipt(rewrite, write_ordinal=1)
        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.completed == [
            scene.committed_receipt(first),
            expected,
        ]
        assert scene.stored_receipt(scene.identified(rewrite)) == expected
        assert expected.last_modified != scene.committed_receipt(first).last_modified

    @pytest.mark.parametrize("mode", MODES)
    def test_the_staged_intended_receipt_carries_the_evidence_and_ordinal(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[publish_fails_second_time()])
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is IngestOutcome.RETRY
        staged = scene.receipts.intents[-1]
        assert staged.write_ordinal == 1
        assert staged.intended_receipt == scene.committed_receipt(
            rewrite, write_ordinal=1
        )

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("notified_sequencer", UNUSABLE_SEQUENCERS)
    def test_an_unusable_notified_sequencer_is_not_stamped(
        self, mode: IntegrityMode, notified_sequencer: str | None
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()

        outcome = scene.deliver_verbatim(
            replace(notified(first), sequencer=notified_sequencer)
        )

        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.completed == [
            replace(scene.committed_receipt(first), sequencer=None)
        ]

    @pytest.mark.parametrize("mode", MODES)
    def test_a_short_lowercase_sequencer_is_stamped_normalised(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()

        outcome = scene.deliver_verbatim(replace(notified(first), sequencer="ab"))

        assert outcome is IngestOutcome.REGISTERED
        assert scene.receipts.completed == [
            replace(scene.committed_receipt(first), sequencer=Sequencer("AB"))
        ]


class TestARejectedReceiptCarriesTheFencedLastModified:
    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_the_rejection_is_stamped_with_sequencer_and_last_modified(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(data, checksummed=checksummed)

        outcome = scene.deliver(first)

        expected = scene.rejected_receipt(first)
        assert outcome is IngestOutcome.REJECTED
        assert expected.last_modified is not None
        assert scene.receipts.completed == [expected]
        assert scene.stored_receipt(scene.identified(first)) == expected

    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_a_rewritten_rejected_object_is_rejected_again_under_new_evidence(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(data, checksummed=checksummed)
        scene.deliver(first)
        rewrite = scene.write(data, checksummed=checksummed)

        outcome = scene.deliver(rewrite, REDELIVERY)

        expected = scene.rejected_receipt(rewrite, write_ordinal=1)
        assert outcome is IngestOutcome.REJECTED
        assert scene.receipts.completed == [
            scene.rejected_receipt(first),
            expected,
        ]
        assert scene.stored_receipt(scene.identified(rewrite)) == expected
