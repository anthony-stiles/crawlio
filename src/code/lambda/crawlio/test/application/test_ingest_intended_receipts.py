from dataclasses import replace

import pytest
from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.identity import ObjectVersion, Sequencer
from crawlio.domain.state import Receipt, ReceiptStatus
from crawlio.ports.errors import TransientError

from .fate_fixtures import Scene, failing, uninterrupted_receipts
from .ingest_fixtures import TABLE_REF
from .integrity_fixtures import ETAG, OTHER_DATA, OTHER_DATA_CHECKSUM, SHA256, Step

REDELIVERY = "message-2"
MODES = pytest.mark.parametrize("mode", [ETAG, SHA256], ids=["etag", "sha256"])
IMPOSSIBLE_RECORD_COUNT = RecordCount.exact(99)


def slow_down(_target: ObjectVersion) -> Exception:
    return TransientError("sink.publish", "SlowDown")


def staged_by_a_failed_publish(mode: IntegrityMode, shared: bool = False) -> Scene:
    scene = Scene.create(
        mode, failing(PortCall.SINK_PUBLISH, slow_down), shared_partition=shared
    )
    scene.notify(*scene.batch if shared else (scene.target,))

    return scene


def restaged(scene: Scene, intended_receipt: Receipt | None) -> None:
    receipts = scene.lake.receipts
    claim = receipts.claim(scene.sequenced(scene.target), DEFAULT_LEASE)
    receipts.stage(claim, claim.pending, intended_receipt)
    receipts.release(claim)


def intent_of_the_first_staging(scene: Scene) -> Receipt:
    claim = scene.lake.receipts.claim(scene.sequenced(scene.target), DEFAULT_LEASE)
    scene.lake.receipts.release(claim)
    assert claim.intended_receipt is not None

    return claim.intended_receipt


class TestRestagedIntent:
    @MODES
    def test_completes_with_the_intent_of_the_latest_staging(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode)
        replacement = replace(
            intent_of_the_first_staging(scene), record_count=IMPOSSIBLE_RECORD_COUNT
        )
        restaged(scene, replacement)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.timeless_receipts(scene.target) == [replacement]

    @MODES
    def test_infers_the_receipt_when_the_latest_staging_carries_no_intent(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode)
        restaged(scene, None)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        sequenced = scene.sequenced(scene.target)
        assert sequenced.sequencer is not None
        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.timeless_receipts(scene.target) == [
            Receipt(
                sequenced,
                ReceiptStatus.COMMITTED,
                table=TABLE_REF,
                sequencer=Sequencer(sequenced.sequencer),
                last_modified=sequenced.last_modified if mode is SHA256 else None,
            )
        ]


class TestObjectsStagedTogetherInOneAnnouncement:
    @MODES
    def test_each_completes_with_its_own_intended_receipt(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode, shared=True)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        uninterrupted = Scene.create(mode, shared_partition=True)
        uninterrupted.notify(*uninterrupted.batch)
        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert scene.timeless_receipts(scene.target) == (
            uninterrupted.timeless_receipts(uninterrupted.target)
        )
        assert scene.timeless_receipts(scene.mate) == (
            uninterrupted.timeless_receipts(uninterrupted.mate)
        )

    @MODES
    def test_each_still_completes_with_its_intent_after_one_of_them_changed(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode, shared=True)
        checksum = OTHER_DATA_CHECKSUM if mode is SHA256 else None
        scene.objects.put(scene.target.key, OTHER_DATA, checksum)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        uninterrupted = Scene.create(mode, shared_partition=True)
        uninterrupted.notify(*uninterrupted.batch)
        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert scene.timeless_receipts(scene.target) == (
            uninterrupted.timeless_receipts(uninterrupted.target)
        )


def quarantined(stored_sequencer: bool) -> Scene:
    scene = Scene.create(SHA256)
    stored = scene.sequenced(scene.target) if stored_sequencer else scene.target
    claim = scene.lake.receipts.claim(stored, DEFAULT_LEASE)
    scene.lake.receipts.complete(
        claim, Receipt(stored, ReceiptStatus.QUARANTINED, table=TABLE_REF)
    )

    return scene


def quarantined_then_reopened(stored_sequencer: bool) -> Scene:
    scene = quarantined(stored_sequencer)
    assert scene.lake.receipts.reopen(scene.sequenced(scene.target))

    return scene


class TestObjectQuarantinedBeforeRepair:
    def test_reports_a_redelivery_as_a_duplicate_without_identifying_the_object(
        self,
    ) -> None:
        scene = quarantined(stored_sequencer=True)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE]
        assert scene.heads() == 0


class TestObjectReopenedForRepair:
    def test_resumes_the_reopened_generation_without_identifying_it_first(
        self,
    ) -> None:
        scene = quarantined_then_reopened(stored_sequencer=True)
        calls_before = scene.objects.call_count()

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.object_steps_since(calls_before) == [Step.READ, Step.CHECKSUM_HEAD]

    def test_completes_with_the_receipt_an_uninterrupted_delivery_writes(
        self,
    ) -> None:
        scene = quarantined_then_reopened(stored_sequencer=True)

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert scene.timeless_receipts(scene.target) == uninterrupted_receipts(SHA256)

    def test_registers_a_reopened_generation_that_was_stored_without_a_sequencer(
        self,
    ) -> None:
        scene = quarantined_then_reopened(stored_sequencer=False)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert [receipt.status for receipt in scene.final_receipts(scene.target)] == [
            ReceiptStatus.COMMITTED
        ]
