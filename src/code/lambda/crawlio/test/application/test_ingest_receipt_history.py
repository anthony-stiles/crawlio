from dataclasses import replace

import pytest
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.state import ReceiptStatus

from .fate_fixtures import (
    OPERATOR,
    RECEIPT_HISTORY_LOOKUP,
    TRANSIENT,
    UNCLASSIFIED,
    Failure,
    Scene,
    failing,
)
from .history_fixtures import (
    HEADS_OF_A_FRESH_OBJECT,
    REDELIVERY,
    Aftermath,
    committed,
    each_aftermath,
)
from .integrity_fixtures import (
    CHECKSUM,
    DATA,
    ETAG,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    SHA256,
    announced_keys,
)

LOOKUP_FAILURES = (TRANSIENT, OPERATOR, UNCLASSIFIED)
FIRST_LOOKUP = 1
SECOND_LOOKUP = 2


class TestFinalReceiptOfTheNotifiedGeneration:
    @each_aftermath()
    def test_reports_a_redelivery_as_a_duplicate_and_registers_the_batch_mate(
        self, aftermath: Aftermath
    ) -> None:
        scene = committed(aftermath)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.REGISTERED]
        assert announced_keys(scene.lake) == {
            scene.target.key.key,
            scene.mate.key.key,
        }

    @each_aftermath()
    def test_makes_no_head_request_for_the_object(self, aftermath: Aftermath) -> None:
        scene = committed(aftermath)
        heads_before = scene.heads()

        scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT

    @each_aftermath()
    def test_neither_claims_nor_writes_anything_for_the_object(
        self, aftermath: Aftermath
    ) -> None:
        scene = committed(aftermath)
        before = scene.target_trace()

        scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert scene.target_trace() == before
        assert [receipt.status for receipt in before.receipts] == [
            ReceiptStatus.COMMITTED
        ]


class TestNotificationWithoutAVersionId:
    def test_matches_a_versioned_receipt_of_the_same_write(self) -> None:
        scene = Scene.create(SHA256, versioned=True)
        scene.notify(scene.target)
        unversioned = replace(scene.announced(scene.target), version_id=None)
        heads_before = scene.heads()

        outcomes = scene.notify(unversioned, scene.mate, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT


class TestGenerationsThatDoNotMatchAreIgnored:
    def test_registers_an_overwritten_object_under_its_new_generation(self) -> None:
        scene = Scene.create(SHA256)
        scene.notify(scene.target)
        rewritten = scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)
        heads_before = scene.heads()

        outcomes = scene.notify(rewritten, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT
        assert [receipt.status for receipt in scene.final_receipts(rewritten)] == [
            ReceiptStatus.COMMITTED
        ]

    def test_registers_a_rewrite_of_identical_bytes_under_its_new_version_id(
        self,
    ) -> None:
        scene = Scene.create(SHA256, versioned=True)
        scene.notify(scene.target)
        rewritten = scene.objects.put(scene.target.key, DATA, CHECKSUM)
        heads_before = scene.heads()

        outcomes = scene.notify(rewritten, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT

    @pytest.mark.parametrize("versioned", [False, True], ids=["plain", "versioned"])
    def test_is_not_blocked_by_a_live_claim_on_the_older_generation(
        self, versioned: bool
    ) -> None:
        scene = Scene.create(SHA256, versioned=versioned)
        scene.lake.receipts.claim(scene.target, DEFAULT_LEASE)
        rewritten = scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)

        outcomes = scene.notify(rewritten)

        assert outcomes == [IngestOutcome.REGISTERED]


class TestOneLookupPerObject:
    def test_looks_up_each_object_of_a_batch_once(self) -> None:
        scene = Scene.create(SHA256)

        scene.notify(*scene.batch)

        assert scene.lookups() == len(scene.batch)

    def test_looks_up_again_on_every_redelivery(self) -> None:
        scene = Scene.create(SHA256)
        scene.notify(*scene.batch)

        scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert scene.lookups() == 2 * len(scene.batch)


class TestEtagMode:
    def test_never_looks_up_the_receipt_history(self) -> None:
        scene = Scene.create(ETAG)

        scene.notify(*scene.batch)
        scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert scene.lookups() == 0


def lookup_failing(failure: Failure, occurrence: int = FIRST_LOOKUP) -> Scene:
    return Scene.create(
        SHA256,
        failing(
            RECEIPT_HISTORY_LOOKUP,
            lambda _target: failure.raised_by(RECEIPT_HISTORY_LOOKUP.value),
            occurrence=occurrence,
        ),
    )


@pytest.mark.parametrize("failure", LOOKUP_FAILURES, ids=lambda failure: failure.label)
class TestReceiptLookupFailure:
    def test_maps_the_error_to_its_outcome_and_registers_the_batch_mate(
        self, failure: Failure
    ) -> None:
        scene = lookup_failing(failure)

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [failure.outcome, IngestOutcome.REGISTERED]
        assert outcomes[0].disposition is failure.disposition

    def test_claims_reads_and_writes_nothing_for_the_object(
        self, failure: Failure
    ) -> None:
        scene = lookup_failing(failure)
        before = scene.target_trace()

        scene.notify(*scene.batch)

        assert scene.receipts.claimed == [scene.mate]
        assert scene.target_trace() == before
        assert scene.objects.steps_of(scene.target.key) == []

    def test_registers_the_object_when_the_batch_is_redelivered(
        self, failure: Failure
    ) -> None:
        scene = lookup_failing(failure)
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]

    def test_leaves_the_object_alone_when_only_the_batch_mate_fails(
        self, failure: Failure
    ) -> None:
        scene = lookup_failing(failure, SECOND_LOOKUP)

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [IngestOutcome.REGISTERED, failure.outcome]
        assert scene.receipts.claimed == [scene.target]
        assert scene.objects.steps_of(scene.mate.key) == []
