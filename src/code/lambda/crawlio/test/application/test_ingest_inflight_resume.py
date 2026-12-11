from dataclasses import replace

from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.state import ReceiptStatus

from .fate_fixtures import Scene, by_id, uninterrupted_receipts
from .history_fixtures import (
    HEADS_OF_A_FRESH_OBJECT,
    READABLE_AFTERMATHS,
    REDELIVERY,
    UNREADABLE_AFTERMATHS,
    Aftermath,
    crashed_at,
    each_aftermath,
    held_by_another_worker,
)
from .integrity_fixtures import SHA256, Step, announced_keys


class TestLiveClaimOnTheNotifiedGeneration:
    @each_aftermath()
    def test_reports_busy_without_a_head_request_and_registers_the_batch_mate(
        self, aftermath: Aftermath
    ) -> None:
        scene = held_by_another_worker(aftermath)
        heads_before = scene.heads()

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [IngestOutcome.BUSY, IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT

    @each_aftermath()
    def test_claims_the_stored_generation_and_writes_nothing_else_for_the_object(
        self, aftermath: Aftermath
    ) -> None:
        scene = held_by_another_worker(aftermath)
        before = scene.target_trace()

        scene.notify(*scene.batch)

        assert scene.receipts.claimed == [scene.target, scene.mate]
        assert scene.target_trace() == replace(before, claims=before.claims + 1)


def crashed_before_publishing(aftermath: Aftermath) -> Scene:
    return crashed_at(PortCall.SINK_PUBLISH, aftermath)


class TestExpiredClaimWithStagedEnvelopes:
    @each_aftermath()
    def test_makes_no_head_request_for_the_object(self, aftermath: Aftermath) -> None:
        scene = crashed_before_publishing(aftermath)
        heads_before = scene.heads()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert scene.heads() == heads_before

    @each_aftermath()
    def test_resumes_the_object_and_registers_the_batch_mate(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_publishing(aftermath)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.REGISTERED]
        assert announced_keys(scene.lake) == {
            scene.target.key.key,
            scene.mate.key.key,
        }

    @each_aftermath()
    def test_replays_the_staged_envelopes_unchanged(self, aftermath: Aftermath) -> None:
        scene = crashed_before_publishing(aftermath)
        (staged,) = scene.staged_for_target()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert sorted(scene.published_for_target(), key=by_id) == sorted(
            staged, key=by_id
        )

    @each_aftermath()
    def test_finalizes_the_receipt_as_committed_once_the_sinks_accept_them(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_publishing(aftermath)

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert [receipt.status for receipt in scene.final_receipts(scene.target)] == [
            ReceiptStatus.COMMITTED
        ]

    @each_aftermath()
    def test_neither_reads_nor_registers_the_object_again(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_publishing(aftermath)
        before = scene.footprint()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        after = scene.footprint()
        assert (after.reads, after.creations) == (before.reads, before.creations)

    @each_aftermath()
    def test_completes_with_the_receipt_an_uninterrupted_delivery_writes(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_publishing(aftermath)

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert scene.timeless_receipts(scene.target) == uninterrupted_receipts(
            SHA256, aftermath.versioned
        )


def crashed_before_reading(aftermath: Aftermath) -> Scene:
    return crashed_at(PortCall.OBJECTS_OPEN, aftermath)


class TestExpiredClaimBeforeTheRead:
    @each_aftermath(among=READABLE_AFTERMATHS)
    def test_reads_the_stored_generation_without_identifying_it_first(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_reading(aftermath)
        calls_before = scene.objects.call_count()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert scene.object_steps_since(calls_before) == [Step.READ, Step.CHECKSUM_HEAD]

    @each_aftermath(among=READABLE_AFTERMATHS)
    def test_registers_the_object_from_the_new_inspection(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_reading(aftermath)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert [receipt.status for receipt in scene.final_receipts(scene.target)] == [
            ReceiptStatus.COMMITTED
        ]
        assert announced_keys(scene.lake) == {scene.target.key.key}

    @each_aftermath(among=UNREADABLE_AFTERMATHS)
    def test_concludes_with_the_fate_of_the_generation_that_is_gone(
        self, aftermath: Aftermath
    ) -> None:
        scene = crashed_before_reading(aftermath)
        before = scene.target_trace()
        heads_before = scene.heads()

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        fate = aftermath.required_fate
        assert outcomes == [fate.outcome]
        assert [receipt.status for receipt in scene.final_receipts(scene.target)] == [
            fate.status
        ]
        assert scene.target_trace().creations == before.creations
        assert scene.heads() == heads_before
