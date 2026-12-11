import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import ObjectVersion, WriteEvidence

from .ingest_fixtures import NOT_PARQUET
from .integrity_fixtures import DATA, ETAG, SHA256
from .rewrite_fixtures import (
    CHECKSUM_HEADS_PER_REGISTRATION,
    REDELIVERY,
    THIRD_DELIVERY,
    Rewriting,
    announcement_ids,
    announcement_of,
    golden_announcement_id,
    golden_rejection_id,
    rejection_ids,
    rejection_of,
    reopen_response_is_lost,
    write_evidence,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
CHECKSUM_HEADS_OF_AN_IN_FLIGHT_RESUME = {ETAG: 0, SHA256: 1}
REJECTED_OBJECTS = [
    pytest.param(ETAG, NOT_PARQUET, True, id="etag-not-parquet"),
    pytest.param(SHA256, NOT_PARQUET, True, id="sha256-not-parquet"),
    pytest.param(SHA256, DATA, False, id="sha256-checksum-missing"),
]


def reopened_token(version: ObjectVersion, ordinal: int) -> str:
    return f"{version.generation}#w{ordinal}"


class TestOrdinalZeroIdsAreByteIdenticalToToday:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_first_announcement_keeps_its_id(self, mode: IntegrityMode) -> None:
        scene = Rewriting(mode)
        first = scene.write()

        outcome = scene.deliver(first)

        version = scene.identified(first)
        assert outcome is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            golden_announcement_id(version, version.generation)
        ]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version)
        ]

    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_the_first_rejection_keeps_its_id(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(data, checksummed=checksummed)

        outcome = scene.deliver(first)

        version = scene.identified(first)
        assert outcome is IngestOutcome.REJECTED
        assert rejection_ids(scene.lake) == [
            golden_rejection_id(version, version.generation)
        ]
        assert rejection_ids(scene.lake) == [rejection_of(version)]


class TestEveryReopenedWriteGetsItsOwnOrdinalId:
    @pytest.mark.parametrize("mode", MODES)
    def test_announcements_are_suffixed_w1_then_w2(self, mode: IntegrityMode) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.deliver(first)
        second = scene.write()
        scene.deliver(second, REDELIVERY)
        third = scene.write()
        scene.deliver(third, THIRD_DELIVERY)

        version = scene.identified(first)
        assert announcement_ids(scene.lake) == [
            golden_announcement_id(version, version.generation),
            golden_announcement_id(version, reopened_token(version, 1)),
            golden_announcement_id(version, reopened_token(version, 2)),
        ]
        assert announcement_ids(scene.lake)[1:] == [
            announcement_of(scene.contract, version, write_ordinal=1),
            announcement_of(scene.contract, version, write_ordinal=2),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1, 2]

    @pytest.mark.parametrize(("mode", "data", "checksummed"), REJECTED_OBJECTS)
    def test_rejections_are_suffixed_w1_then_w2(
        self, mode: IntegrityMode, data: bytes, checksummed: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(data, checksummed=checksummed)
        scene.deliver(first)
        second = scene.write(data, checksummed=checksummed)
        scene.deliver(second, REDELIVERY)
        third = scene.write(data, checksummed=checksummed)
        scene.deliver(third, THIRD_DELIVERY)

        version = scene.identified(first)
        assert rejection_ids(scene.lake) == [
            golden_rejection_id(version, version.generation),
            golden_rejection_id(version, reopened_token(version, 1)),
            golden_rejection_id(version, reopened_token(version, 2)),
        ]
        assert rejection_ids(scene.lake)[1:] == [
            rejection_of(version, write_ordinal=1),
            rejection_of(version, write_ordinal=2),
        ]


class TestTheInFlightClaimOfAReopenedWrite:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_lost_reopen_response_is_resumed_without_an_identifying_head(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[reopen_response_is_lost()])
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        assert scene.deliver(rewrite, REDELIVERY) is IngestOutcome.RETRY
        before = scene.calls()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert delta.heads == 0
        assert delta.checksum_heads == CHECKSUM_HEADS_OF_AN_IN_FLIGHT_RESUME[mode]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert [reopening.reopened for reopening in scene.receipts.reopenings] == [True]
        assert scene.receipts.acquired_ordinals() == [1]

    @pytest.mark.parametrize("mode", MODES)
    def test_a_reconcile_reopen_has_no_sequencer_so_the_notification_identifies(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        reconcile_evidence = WriteEvidence(last_modified=rewrite.last_modified)
        assert scene.lake.receipts.reopen_rewritten(stored, reconcile_evidence)
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        delta = scene.calls() - before
        assert outcome is IngestOutcome.REGISTERED
        assert delta.heads == 0
        assert delta.checksum_heads == CHECKSUM_HEADS_PER_REGISTRATION[mode]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert scene.receipts.acquired_ordinals() == [1]
