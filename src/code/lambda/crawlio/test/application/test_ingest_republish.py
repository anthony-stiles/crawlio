from collections import Counter
from dataclasses import replace

import pytest
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome, RepublishOutcome
from crawlio.domain.contract import TableContract
from crawlio.domain.state import ClaimStatus, ReceiptStatus
from crawlio.ports.errors import TransientError

from .fate_fixtures import LEASE_EXPIRY
from .ingest_fixtures import (
    CONTRACT,
    NOT_PARQUET,
    OTHER_VALUES,
    QUANTITY_FILE,
    STRICT_CONTRACT,
    TABLE_REF,
    THIRD_VALUES,
    inventory_rows,
)
from .republish_fixtures import Bench, ids_of, staged_without_intent

REPUBLISHED = RepublishOutcome.REPUBLISHED
ALREADY_FINAL = RepublishOutcome.ALREADY_FINAL
BUSY = RepublishOutcome.BUSY
NOT_STAGED = RepublishOutcome.NOT_STAGED
FAILED = RepublishOutcome.FAILED
FOURTH_VALUES = ("2026", "10", "28", "18")
FIFTH_VALUES = ("2026", "10", "28", "19")
STAGED_KINDS = [
    pytest.param(CONTRACT, inventory_rows(3), ReceiptStatus.COMMITTED, id="committed"),
    pytest.param(CONTRACT, NOT_PARQUET, ReceiptStatus.REJECTED, id="rejected"),
    pytest.param(
        STRICT_CONTRACT, QUANTITY_FILE, ReceiptStatus.QUARANTINED, id="quarantined"
    ),
]


class TestRepublishedVersion:
    def test_publishes_the_staged_envelopes_unchanged(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: REPUBLISHED}
        assert staged
        assert ids_of(bench.sink.accepted) == ids_of(staged)
        assert sorted(bench.sink.accepted, key=lambda each: each.id) == sorted(
            staged, key=lambda each: each.id
        )

    def test_finalizes_the_receipt_with_the_intent_staged_at_ingest(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        intent = bench.intent(version)
        assert intent is not None

        bench.republisher().republish([version])

        final = bench.final_receipt(version)
        assert final is not None
        assert replace(final, completed_at=None) == replace(intent, completed_at=None)
        assert final.status is ReceiptStatus.COMMITTED
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("contract", "data", "status"), STAGED_KINDS)
    def test_finalizes_each_kind_of_staged_outcome_with_its_table(
        self, contract: TableContract, data: bytes, status: ReceiptStatus
    ) -> None:
        bench = Bench.create(contract)
        (version,) = bench.stage(bench.put("a.parquet", data=data))

        outcomes = bench.republisher().republish([version])

        final = bench.final_receipt(version)
        assert dict(outcomes) == {version: REPUBLISHED}
        assert final is not None
        assert (final.status, final.table) == (status, TABLE_REF)
        assert list(bench.lake.receipts.receipts_for_table(TABLE_REF, status)) == [
            final
        ]

    @pytest.mark.parametrize(("contract", "data", "status"), STAGED_KINDS)
    def test_infers_the_receipt_from_the_staged_envelopes_when_no_intent_was_staged(
        self, contract: TableContract, data: bytes, status: ReceiptStatus
    ) -> None:
        bench = Bench.create(contract)
        (version,) = bench.stage(bench.put("a.parquet", data=data))
        staged_without_intent(bench.lake, version)
        assert bench.intent(version) is None

        outcomes = bench.republisher().republish([version])

        final = bench.final_receipt(version)
        assert dict(outcomes) == {version: REPUBLISHED}
        assert final is not None
        assert (final.version, final.status, final.table) == (
            version,
            status,
            TABLE_REF,
        )

    def test_republishes_after_the_object_was_deleted(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        bench.lake.objects.delete(version.key)

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: REPUBLISHED}
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_republishes_envelopes_that_were_published_but_never_completed(
        self,
    ) -> None:
        bench = Bench.create()
        version = bench.put("a.parquet")
        bench.receipts.fail("complete", version, TransientError("receipts", "SlowDown"))
        failure = bench.ingest_outcomes(version)
        published = ids_of(bench.sink.accepted)
        bench.receipts.recover()

        outcomes = bench.republisher().republish([version])

        assert failure == [IngestOutcome.RETRY]
        assert dict(outcomes) == {version: REPUBLISHED}
        assert published
        assert Counter(each.id for each in bench.sink.accepted) == Counter(
            published + published
        )
        assert bench.claim_status(version) is ClaimStatus.FINALIZED


class TestAlreadyFinalVersion:
    def test_leaves_a_finalized_version_untouched(self) -> None:
        bench = Bench.create()
        version = bench.put("a.parquet")
        bench.ingest(version)
        before = bench.final_receipt(version)
        published = list(bench.sink.accepted)
        attempts = len(bench.sink.attempts)

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: ALREADY_FINAL}
        assert before is not None
        assert bench.final_receipt(version) == before
        assert bench.sink.accepted == published
        assert len(bench.sink.attempts) == attempts

    def test_republishes_a_version_only_once(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        service = bench.republisher()

        first = service.republish([version])
        second = service.republish([version])

        assert dict(first) == {version: REPUBLISHED}
        assert dict(second) == {version: ALREADY_FINAL}
        assert len(bench.sink.attempts) == 1


class TestBusyVersion:
    def test_leaves_a_version_held_by_another_worker_alone(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        held = bench.lake.receipts.claim(version, DEFAULT_LEASE)
        assert held.is_acquired
        assert held.intended_receipt is not None

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: BUSY}
        assert bench.sink.attempts == []
        bench.lake.receipts.complete(held, held.intended_receipt)
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_claims_the_busy_version_once(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        bench.lake.receipts.claim(version, DEFAULT_LEASE)

        bench.republisher().republish([version])

        assert bench.receipts.claimed == [version]


class TestUnstagedVersion:
    def test_reports_an_object_that_was_never_ingested(self) -> None:
        bench = Bench.create()
        version = bench.put("a.parquet")

        outcomes = bench.republisher().republish([version])

        probe = bench.probe(version)
        assert dict(outcomes) == {version: NOT_STAGED}
        assert bench.sink.attempts == []
        assert (probe.status, probe.pending, probe.final_receipt) == (
            ClaimStatus.ACQUIRED,
            (),
            None,
        )

    def test_releases_the_claim_of_a_worker_that_died_before_staging(self) -> None:
        bench = Bench.create()
        version = bench.put("a.parquet")
        bench.lake.receipts.claim(version, DEFAULT_LEASE)
        bench.lake.clock.advance(LEASE_EXPIRY)

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: NOT_STAGED}
        assert bench.claim_status(version) is ClaimStatus.ACQUIRED


class TestFailedVersion:
    @pytest.mark.parametrize("sink_is_down", [False, True], ids=["rejects", "down"])
    def test_keeps_the_staged_envelopes_and_intent_when_the_sink_refuses_them(
        self, sink_is_down: bool
    ) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)
        intent = bench.intent(version)
        bench.sink.rejected_ids = set(ids_of(staged))
        bench.sink.raising = sink_is_down

        outcomes = bench.republisher().republish([version])

        probe = bench.probe(version)
        assert dict(outcomes) == {version: FAILED}
        assert bench.sink.accepted == []
        assert (probe.status, probe.pending, probe.intended_receipt) == (
            ClaimStatus.ACQUIRED,
            staged,
            intent,
        )

    def test_republishes_the_same_envelopes_once_the_sink_recovers(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet"))
        staged = bench.pending(version)
        bench.sink.rejected_ids = set(ids_of(staged))
        service = bench.republisher()
        failure = service.republish([version])
        bench.sink.recover()

        recovery = service.republish([version])

        assert dict(failure) == {version: FAILED}
        assert dict(recovery) == {version: REPUBLISHED}
        assert ids_of(bench.sink.accepted) == ids_of(staged)
        assert bench.claim_status(version) is ClaimStatus.FINALIZED


class TestRepublishedVersions:
    def test_handles_a_duplicated_version_once_in_input_order(self) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = [*bench.pending(first), *bench.pending(second)]

        outcomes = bench.republisher().republish([second, first, second])

        assert list(outcomes.items()) == [(second, REPUBLISHED), (first, REPUBLISHED)]
        assert bench.receipts.claimed == [second, first]
        assert ids_of(bench.sink.accepted) == ids_of(staged)

    def test_returns_nothing_for_no_versions(self) -> None:
        bench = Bench.create()

        outcomes = bench.republisher().republish([])

        assert dict(outcomes) == {}
        assert bench.receipts.claimed == []
        assert bench.sink.attempts == []

    def test_reports_every_outcome_in_one_call_in_input_order(self) -> None:
        bench = Bench.create()
        finalized = bench.put("a.parquet")
        bench.ingest(finalized)
        publishable, held, rejected = bench.stage(
            bench.put("b.parquet", OTHER_VALUES),
            bench.put("c.parquet", THIRD_VALUES),
            bench.put("d.parquet", FOURTH_VALUES),
        )
        unstaged = bench.put("e.parquet", FIFTH_VALUES)
        bench.lake.receipts.claim(held, DEFAULT_LEASE)
        staged = bench.pending(rejected)
        bench.sink.rejected_ids = set(ids_of(staged))

        outcomes = bench.republisher().republish(
            [finalized, publishable, held, unstaged, rejected]
        )

        assert list(outcomes.items()) == [
            (finalized, ALREADY_FINAL),
            (publishable, REPUBLISHED),
            (held, BUSY),
            (unstaged, NOT_STAGED),
            (rejected, FAILED),
        ]
        assert bench.pending(rejected) == staged
