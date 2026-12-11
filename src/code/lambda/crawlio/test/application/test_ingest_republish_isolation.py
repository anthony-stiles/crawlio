from collections import Counter
from collections.abc import Callable

import pytest
from crawlio.application.ingest_work import RepublishOutcome
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ClaimStatus
from crawlio.ports.errors import OperatorActionRequired, TransientError
from crawlio.ports.receipt_store import ReceiptFenced

from .fate_fixtures import LEASE_EXPIRY
from .ingest_fixtures import Operation
from .republish_fixtures import Bench, ids_of

REPUBLISHED = RepublishOutcome.REPUBLISHED
ALREADY_FINAL = RepublishOutcome.ALREADY_FINAL
FAILED = RepublishOutcome.FAILED

type ErrorOf = Callable[[ObjectVersion], Exception]

ERRORS = [
    pytest.param(
        lambda _version: TransientError("receipts", "SlowDown"), id="transient"
    ),
    pytest.param(
        lambda _version: OperatorActionRequired("receipts", "AccessDenied"),
        id="operator-action",
    ),
    pytest.param(
        lambda _version: RuntimeError("receipt store is down"), id="unexpected"
    ),
    pytest.param(ReceiptFenced, id="fenced"),
]


class TestPartialSinkRejection:
    def test_only_the_version_with_a_rejected_envelope_stays_publishing(self) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = bench.pending(first)
        intent = bench.intent(first)
        bench.sink.rejected_ids = set(ids_of(staged))

        outcomes = bench.republisher().republish([first, second])

        probe = bench.probe(first)
        assert dict(outcomes) == {first: FAILED, second: REPUBLISHED}
        assert (probe.status, probe.pending, probe.intended_receipt) == (
            ClaimStatus.ACQUIRED,
            staged,
            intent,
        )
        assert bench.claim_status(second) is ClaimStatus.FINALIZED

    def test_sends_every_replayed_envelope_in_one_attempt(self) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = [*bench.pending(first), *bench.pending(second)]
        bench.sink.rejected_ids = set(ids_of(bench.pending(first)))

        bench.republisher().republish([first, second])

        (attempt,) = bench.sink.attempts
        assert ids_of(attempt) == ids_of(staged)

    def test_republishes_only_the_rejected_version_once_the_sink_recovers(
        self,
    ) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = [*bench.pending(first), *bench.pending(second)]
        bench.sink.rejected_ids = set(ids_of(bench.pending(first)))
        service = bench.republisher()
        service.republish([first, second])
        bench.sink.recover()

        outcomes = service.republish([first, second])

        assert dict(outcomes) == {first: REPUBLISHED, second: ALREADY_FINAL}
        assert Counter(each.id for each in bench.sink.accepted) == Counter(
            each.id for each in staged
        )
        assert bench.claim_status(first) is ClaimStatus.FINALIZED

    def test_fails_every_version_sharing_a_rejected_announcement(self) -> None:
        bench = Bench.create()
        first, second = bench.stage(bench.put("a.parquet"), bench.put("b.parquet"))
        shared = bench.pending(first)
        assert ids_of(bench.pending(second)) == ids_of(shared)
        bench.sink.rejected_ids = set(ids_of(shared))
        service = bench.republisher()

        failure = service.republish([first, second])
        bench.sink.recover()
        recovery = service.republish([first, second])

        assert dict(failure) == {first: FAILED, second: FAILED}
        assert dict(recovery) == {first: REPUBLISHED, second: REPUBLISHED}
        assert set(ids_of(bench.sink.accepted)) == set(ids_of(shared))

    def test_fails_every_version_when_the_sink_is_down(self) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = {first: bench.pending(first), second: bench.pending(second)}
        bench.sink.raising = True
        service = bench.republisher()

        failure = service.republish([first, second])
        bench.sink.recover()
        recovery = service.republish([first, second])

        assert dict(failure) == {first: FAILED, second: FAILED}
        assert dict(recovery) == {first: REPUBLISHED, second: REPUBLISHED}
        assert ids_of(bench.sink.accepted) == ids_of([*staged[first], *staged[second]])


class TestPortErrors:
    @pytest.mark.parametrize("operation", ["claim", "complete"])
    @pytest.mark.parametrize("error_of", ERRORS)
    def test_isolates_a_failing_receipt_store_call_to_its_version(
        self, operation: Operation, error_of: ErrorOf
    ) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = bench.pending(first)
        bench.receipts.fail(operation, first, error_of(first))
        service = bench.republisher()

        outcomes = service.republish([first, second])

        probe = bench.probe(first)
        assert dict(outcomes) == {first: FAILED, second: REPUBLISHED}
        assert (probe.status, probe.pending) == (ClaimStatus.ACQUIRED, staged)
        assert bench.claim_status(second) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("operation", ["claim", "complete"])
    @pytest.mark.parametrize("error_of", ERRORS)
    def test_republishes_the_version_once_the_receipt_store_recovers(
        self, operation: Operation, error_of: ErrorOf
    ) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged = bench.pending(first)
        bench.receipts.fail(operation, first, error_of(first))
        service = bench.republisher()
        service.republish([first, second])
        bench.receipts.recover()

        outcomes = service.republish([first, second])

        assert dict(outcomes) == {first: REPUBLISHED, second: ALREADY_FINAL}
        assert set(ids_of(bench.sink.accepted)) >= set(ids_of(staged))
        assert bench.claim_status(first) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("error_of", ERRORS)
    def test_isolates_a_failing_release_to_its_version(self, error_of: ErrorOf) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        bench.sink.rejected_ids = set(ids_of(bench.pending(first)))
        bench.receipts.fail("release", first, error_of(first))
        service = bench.republisher()

        outcomes = service.republish([first, second])

        assert dict(outcomes) == {first: FAILED, second: REPUBLISHED}
        assert bench.claim_status(second) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("error_of", ERRORS)
    def test_republishes_the_version_whose_release_failed_after_its_lease_expires(
        self, error_of: ErrorOf
    ) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        bench.sink.rejected_ids = set(ids_of(bench.pending(first)))
        bench.receipts.fail("release", first, error_of(first))
        service = bench.republisher()
        service.republish([first, second])
        bench.sink.recover()
        bench.receipts.recover()
        bench.lake.clock.advance(LEASE_EXPIRY)

        outcomes = service.republish([first, second])

        assert dict(outcomes) == {first: REPUBLISHED, second: ALREADY_FINAL}
