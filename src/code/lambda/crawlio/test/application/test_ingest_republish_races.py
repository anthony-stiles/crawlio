from crawlio.application.ingest_work import IngestOutcome, RepublishOutcome
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ChangeStatus, ClaimStatus, ReceiptStatus
from crawlio.ports.errors import TransientError

from .fate_fixtures import LEASE_EXPIRY
from .ingest_fixtures import QUANTITY_FILE, TABLE_REF, ScriptedSink, ingest_service
from .republish_fixtures import Bench, ids_of

REPUBLISHED = RepublishOutcome.REPUBLISHED
FAILED = RepublishOutcome.FAILED
BUSY = RepublishOutcome.BUSY


def slow_down() -> TransientError:
    return TransientError("receipts", "SlowDown")


class TestRepublishRacingAnIngestResume:
    def test_turns_a_redelivery_away_while_it_holds_the_claim(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)
        redelivery: list[IngestOutcome] = []
        sink = ScriptedSink(
            on_publish=lambda: redelivery.extend(bench.ingest_outcomes(version))
        )

        outcomes = bench.republisher(sink).republish([version])

        assert dict(outcomes) == {version: REPUBLISHED}
        assert redelivery == [IngestOutcome.BUSY]
        assert bench.sink.attempts == []
        assert ids_of(sink.accepted) == ids_of(staged)
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_is_turned_away_while_an_ingest_resume_holds_the_claim(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)
        racing = bench.republisher()
        raced: dict[ObjectVersion, RepublishOutcome] = {}
        resumed = ScriptedSink(
            on_publish=lambda: raced.update(racing.republish([version]))
        )
        event = bench.lake.created(version)

        outcomes = ingest_service(
            bench.lake, *bench.contracts, sink=resumed
        ).handle_batch([event])

        assert outcomes[event] is IngestOutcome.REGISTERED
        assert raced == {version: BUSY}
        assert bench.sink.attempts == []
        assert ids_of(resumed.accepted) == ids_of(staged)
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_fails_when_the_lease_lapsed_and_another_worker_finalized_the_version(
        self,
    ) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)
        takeover: list[IngestOutcome] = []

        def lapse_and_redeliver() -> None:
            bench.lake.clock.advance(LEASE_EXPIRY)
            takeover.extend(bench.ingest_outcomes(version))

        sink = ScriptedSink(on_publish=lapse_and_redeliver)

        outcomes = bench.republisher(sink).republish([version])

        final = bench.final_receipt(version)
        assert takeover == [IngestOutcome.REGISTERED]
        assert dict(outcomes) == {version: FAILED}
        assert final is not None
        assert final.status is ReceiptStatus.COMMITTED
        assert len(bench.receipts.completed) == 1
        assert ids_of(sink.accepted) == ids_of(bench.sink.accepted) == ids_of(staged)


class TestRepublishAfterAnotherPathConfirmedTheChange:
    def test_republishes_a_version_whose_change_an_earlier_republish_confirmed(
        self,
    ) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        bench.receipts.fail("complete", version, slow_down())
        service = bench.republisher()
        first = service.republish([version])
        confirmed = bench.state.change_statuses(TABLE_REF)
        bench.receipts.recover()

        second = service.republish([version])

        assert dict(first) == {version: FAILED}
        assert confirmed == [ChangeStatus.APPLIED]
        assert dict(second) == {version: REPUBLISHED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_republishes_a_version_whose_change_an_ingest_resume_confirmed(
        self,
    ) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        bench.receipts.fail("complete", version, slow_down())
        resumed = bench.ingest_outcomes(version)
        confirmed = bench.state.change_statuses(TABLE_REF)
        bench.receipts.recover()

        outcomes = bench.republisher().republish([version])

        assert resumed == [IngestOutcome.RETRY]
        assert confirmed == [ChangeStatus.APPLIED]
        assert dict(outcomes) == {version: REPUBLISHED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert bench.claim_status(version) is ClaimStatus.FINALIZED
