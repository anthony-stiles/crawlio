from collections import Counter
from dataclasses import replace

import pytest
from crawlio.adapters.faults.crash_plan import PortCall, SimulatedCrash
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome, RepublishOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import EventOrigin
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ClaimStatus, ReceiptStatus
from crawlio.ports.errors import TransientError

from .fate_fixtures import Scene, by_id, crashing, failing, uninterrupted_receipts
from .history_fixtures import (
    REDELIVERY,
    Aftermath,
    committed,
    crashed_at,
    each_aftermath,
    held_by_another_worker,
)
from .integrity_fixtures import ETAG, SHA256

REPUBLISHED = RepublishOutcome.REPUBLISHED
STAGING_CORRELATION = "message-9"
MODES = pytest.mark.parametrize("mode", [ETAG, SHA256], ids=["etag", "sha256"])
EVERY_ORIGIN = pytest.mark.parametrize("origin", list(EventOrigin))
REPUBLISH_CALLS = Counter(
    {
        PortCall.RECEIPTS_CLAIM: 1,
        PortCall.SINK_PUBLISH: 1,
        PortCall.RECEIPTS_COMPLETE: 1,
    }
)


def slow_down(_target: object) -> Exception:
    return TransientError("sink.publish", "SlowDown")


def in_flight(scene: Scene, version: ObjectVersion) -> ObjectVersion:
    (stored,) = scene.lake.receipts.receipts_for_object(version.key).in_flight

    return stored


def calls_made(scene: Scene) -> Counter[PortCall]:
    return Counter({call: scene.plan.calls_to(call) for call in PortCall})


def staged_by_a_failed_publish(mode: IntegrityMode, shared: bool = False) -> Scene:
    scene = Scene.create(
        mode, failing(PortCall.SINK_PUBLISH, slow_down), shared_partition=shared
    )
    scene.notify(*scene.batch if shared else (scene.target,))

    return scene


def crashed_before_publishing_for(origin: EventOrigin) -> Scene:
    scene = Scene.create(SHA256, crashing(PortCall.SINK_PUBLISH))
    event = scene.lake.created(scene.announced(scene.target), STAGING_CORRELATION)
    with pytest.raises(SimulatedCrash):
        scene.service.handle_batch([event], origin=origin)
    scene.expire_leases()

    return scene


class TestRepublishAfterACrashBeforePublishing:
    @each_aftermath()
    def test_publishes_the_staged_envelopes_unchanged(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_at(PortCall.SINK_PUBLISH, aftermath)
        (staged,) = scene.staged_for_target()
        target = in_flight(scene, scene.target)

        outcomes = scene.service.republish([target])

        assert dict(outcomes) == {target: REPUBLISHED}
        assert sorted(scene.published_for_target(), key=by_id) == sorted(
            staged, key=by_id
        )

    @each_aftermath()
    def test_completes_with_the_receipt_an_uninterrupted_delivery_writes(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_at(PortCall.SINK_PUBLISH, aftermath)

        scene.service.republish([in_flight(scene, scene.target)])

        assert scene.timeless_receipts(scene.target) == uninterrupted_receipts(
            SHA256, aftermath.versioned
        )

    @each_aftermath()
    def test_makes_only_the_claim_publish_and_completion_calls(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_at(PortCall.SINK_PUBLISH, aftermath)
        before = calls_made(scene)
        footprint = scene.footprint()

        scene.service.republish([in_flight(scene, scene.target)])

        after = scene.footprint()
        assert calls_made(scene) - before == REPUBLISH_CALLS
        assert (after.reads, after.creations) == (footprint.reads, footprint.creations)

    @each_aftermath()
    def test_finalizes_the_claim_so_that_a_redelivery_publishes_nothing_more(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_at(PortCall.SINK_PUBLISH, aftermath)
        target = in_flight(scene, scene.target)
        scene.service.republish([target])
        published = scene.published_for_target()

        outcomes = scene.service.republish([target])

        assert dict(outcomes) == {target: RepublishOutcome.ALREADY_FINAL}
        assert scene.claim_status(target) is ClaimStatus.FINALIZED
        assert scene.published_for_target() == published

    @EVERY_ORIGIN
    def test_keeps_the_origin_and_correlation_the_envelopes_were_staged_with(
        self, origin: EventOrigin
    ) -> None:
        scene = crashed_before_publishing_for(origin)
        (staged,) = scene.staged_for_target()

        scene.service.republish([in_flight(scene, scene.target)])

        published = scene.published_for_target()
        assert {(each.origin, each.correlation_id) for each in published} == {
            (origin, STAGING_CORRELATION)
        }
        assert sorted(published, key=by_id) == sorted(staged, key=by_id)


class TestRepublishOfAnIntendedReceipt:
    @MODES
    def test_completes_with_the_intent_of_the_latest_staging(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode)
        target = in_flight(scene, scene.target)
        receipts = scene.lake.receipts
        claim = receipts.claim(target, DEFAULT_LEASE)
        assert claim.intended_receipt is not None
        replacement = replace(
            claim.intended_receipt, record_count=RecordCount.exact(99)
        )
        receipts.stage(claim, claim.pending, replacement)
        receipts.release(claim)

        outcomes = scene.service.republish([target])

        assert dict(outcomes) == {target: REPUBLISHED}
        assert scene.timeless_receipts(scene.target) == [replacement]

    @MODES
    def test_infers_the_receipt_the_way_a_redelivery_does_when_no_intent_was_staged(
        self, mode: IntegrityMode
    ) -> None:
        republished = staged_by_a_failed_publish(mode)
        redelivered = staged_by_a_failed_publish(mode)
        for scene in (republished, redelivered):
            receipts = scene.lake.receipts
            claim = receipts.claim(in_flight(scene, scene.target), DEFAULT_LEASE)
            receipts.stage(claim, claim.pending, None)
            receipts.release(claim)

        republished.service.republish([in_flight(republished, republished.target)])
        redelivered.notify(redelivered.target, correlation_id=REDELIVERY)

        receipt = republished.timeless_receipts(republished.target)
        assert [each.status for each in receipt] == [ReceiptStatus.COMMITTED]
        assert receipt == redelivered.timeless_receipts(redelivered.target)

    @MODES
    def test_completes_each_object_staged_in_one_announcement_with_its_own_intent(
        self, mode: IntegrityMode
    ) -> None:
        scene = staged_by_a_failed_publish(mode, shared=True)
        target = in_flight(scene, scene.target)
        mate = in_flight(scene, scene.mate)

        outcomes = scene.service.republish([target, mate])

        uninterrupted = Scene.create(mode, shared_partition=True)
        uninterrupted.notify(*uninterrupted.batch)
        assert dict(outcomes) == {target: REPUBLISHED, mate: REPUBLISHED}
        assert scene.timeless_receipts(scene.target) == (
            uninterrupted.timeless_receipts(uninterrupted.target)
        )
        assert scene.timeless_receipts(scene.mate) == (
            uninterrupted.timeless_receipts(uninterrupted.mate)
        )


class TestRepublishOfAVersionThatCannotBeRepublished:
    @each_aftermath()
    def test_leaves_a_finalized_version_with_a_single_claim(
        self, aftermath: Aftermath
    ) -> None:
        scene = committed(aftermath)
        target = scene.sequenced(scene.target)
        published = scene.lake.sink.published
        before = calls_made(scene)

        outcomes = scene.service.republish([target])

        assert dict(outcomes) == {target: RepublishOutcome.ALREADY_FINAL}
        assert calls_made(scene) - before == Counter({PortCall.RECEIPTS_CLAIM: 1})
        assert scene.lake.sink.published == published

    @each_aftermath()
    def test_leaves_a_version_held_by_another_worker_with_a_single_claim(
        self, aftermath: Aftermath
    ) -> None:
        scene = held_by_another_worker(aftermath)
        target = scene.sequenced(scene.target)
        before = calls_made(scene)

        outcomes = scene.service.republish([target])

        assert dict(outcomes) == {target: RepublishOutcome.BUSY}
        assert calls_made(scene) - before == Counter({PortCall.RECEIPTS_CLAIM: 1})
        assert scene.lake.sink.published == ()

    def test_releases_the_claim_of_a_version_that_never_staged_its_envelopes(
        self,
    ) -> None:
        scene = Scene.create(SHA256, crashing(PortCall.RECEIPTS_STAGE))
        with pytest.raises(SimulatedCrash):
            scene.notify(scene.target)
        scene.expire_leases()
        target = scene.sequenced(scene.target)
        before = calls_made(scene)

        outcomes = scene.service.republish([target])
        redelivery = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert dict(outcomes) == {target: RepublishOutcome.NOT_STAGED}
        assert (calls_made(scene) - before)[PortCall.RECEIPTS_RELEASE] == 1
        assert redelivery == [IngestOutcome.REGISTERED]
        assert scene.timeless_receipts(scene.target) == uninterrupted_receipts(SHA256)
        assert scene.published_for_target() != []
