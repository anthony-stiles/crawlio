from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum, auto

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import ObjectVersion, Sequencer, WriteEvidence
from crawlio.domain.state import Receipt

from .integrity_fixtures import DATA, ETAG, SHA256, notified
from .rewrite_fixtures import (
    REDELIVERY,
    REWRITE_GAP,
    Calls,
    Reopening,
    Rewriting,
    announcement_ids,
    announcement_of,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
STALE_SEQUENCER = "0000000000000007"
MARK_SEQUENCER = "0000000000000005"
NEWEST_SEQUENCER = "0000000000000009"


class Delivered(Enum):
    NEWEST = auto()
    STALE = auto()


ORDERS = [
    pytest.param((Delivered.NEWEST, Delivered.STALE), id="newest-first"),
    pytest.param((Delivered.STALE, Delivered.NEWEST), id="newest-last"),
    pytest.param(
        (Delivered.STALE, Delivered.NEWEST, Delivered.STALE), id="newest-between"
    ),
]


@dataclass(frozen=True, slots=True)
class Settled:
    first: ObjectVersion
    rewrite: ObjectVersion
    version: ObjectVersion
    newest_moment: datetime

    def notification_of(self, delivered: Delivered) -> ObjectVersion:
        if delivered is Delivered.NEWEST:
            return notified(self.rewrite)

        return replace(notified(self.first), sequencer=STALE_SEQUENCER)

    def receipt_of_the_rewrite(
        self, scene: Rewriting, write_ordinal: int, *, sequenced: bool
    ) -> Receipt:
        receipt = replace(
            scene.committed_receipt(self.rewrite, write_ordinal=write_ordinal),
            last_modified=self.newest_moment,
        )

        return receipt if sequenced else replace(receipt, sequencer=None)


def moment_after(written: ObjectVersion) -> datetime:
    assert written.last_modified is not None, f"{written.key} has no last_modified"

    return written.last_modified + REWRITE_GAP


def settled(scene: Rewriting, *, by_reconcile: bool) -> Settled:
    first = scene.write(sequencer=MARK_SEQUENCER)
    assert scene.deliver(first) is IngestOutcome.REGISTERED
    rewrite = scene.write(sequencer=NEWEST_SEQUENCER)
    if by_reconcile:
        scene.settle_by_reconcile(first, rewrite)

    return Settled(first, rewrite, scene.identified(first), moment_after(rewrite))


def third_write_lands_after(scene: Rewriting, identifications: int) -> None:
    if scene.is_sha256:
        scene.overwrite_after_checksum_heads(identifications)
    else:
        scene.overwrite_with(DATA)


def object_calls(delta: Calls) -> tuple[int, int, int]:
    return (delta.heads, delta.checksum_heads, delta.reads)


def expected_outcomes(order: tuple[Delivered, ...]) -> list[IngestOutcome]:
    return [
        (
            IngestOutcome.REGISTERED
            if delivered is Delivered.NEWEST
            else IngestOutcome.DUPLICATE
        )
        for delivered in order
    ]


class TestABatchWhoseDroppedNotificationsSawANewerWriteOfAMomentOnlyMark:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("order", ORDERS)
    def test_the_newest_moment_any_of_them_saw_rewrites_the_generation(
        self, mode: IntegrityMode, order: tuple[Delivered, ...]
    ) -> None:
        scene = Rewriting(mode)
        mark = settled(scene, by_reconcile=True)
        third_write_lands_after(scene, len(order) - 1)
        before = scene.calls()

        outcomes = scene.deliver_batch(
            *[mark.notification_of(delivered) for delivered in order],
            correlation_id=REDELIVERY,
        )

        final = scene.stored_receipt(mark.version)
        assert outcomes == expected_outcomes(order)
        assert scene.receipts.reopenings == [
            Reopening(
                mark.version,
                WriteEvidence(Sequencer(NEWEST_SEQUENCER), mark.newest_moment),
                reopened=True,
            )
        ]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, mark.version),
            announcement_of(scene.contract, mark.version, write_ordinal=2),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 2]
        assert final == mark.receipt_of_the_rewrite(scene, 2, sequenced=False)
        assert object_calls(scene.calls() - before) == (
            0 if scene.is_sha256 else 1,
            len(order) + 1 if scene.is_sha256 else 0,
            1,
        )

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("order", ORDERS)
    def test_redeliveries_that_all_saw_the_marked_moment_are_duplicates(
        self, mode: IntegrityMode, order: tuple[Delivered, ...]
    ) -> None:
        scene = Rewriting(mode)
        mark = settled(scene, by_reconcile=True)
        before = scene.calls()

        outcomes = scene.deliver_batch(
            *[mark.notification_of(delivered) for delivered in order],
            correlation_id=REDELIVERY,
        )

        assert outcomes == [IngestOutcome.DUPLICATE] * len(order)
        assert scene.receipts.reopenings == []
        assert scene.calls() - before == (
            Calls(checksum_heads=len(order)) if scene.is_sha256 else Calls(heads=1)
        )
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, mark.version)
        ]

    @pytest.mark.parametrize("mode", MODES)
    def test_notifications_without_sequencers_keep_the_first_and_its_newest_moment(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        mark = settled(scene, by_reconcile=True)
        third_write_lands_after(scene, 1)
        unsequenced = replace(notified(mark.rewrite), sequencer=None)

        outcomes = scene.deliver_batch(
            unsequenced, unsequenced, correlation_id=REDELIVERY
        )

        final = scene.stored_receipt(mark.version)
        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert scene.receipts.reopenings == [
            Reopening(
                mark.version, WriteEvidence(None, mark.newest_moment), reopened=True
            )
        ]
        assert final == mark.receipt_of_the_rewrite(scene, 2, sequenced=False)
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, mark.version),
            announcement_of(scene.contract, mark.version, write_ordinal=2),
        ]


class TestABatchAgainstAMarkThatHasASequencer:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_kept_notification_rewrites_with_the_newest_moment_the_batch_saw(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        mark = settled(scene, by_reconcile=False)
        third_write_lands_after(scene, 1)
        before = scene.calls()

        outcomes = scene.deliver_batch(
            mark.notification_of(Delivered.NEWEST),
            mark.notification_of(Delivered.STALE),
            correlation_id=REDELIVERY,
        )

        final = scene.stored_receipt(mark.version)
        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert scene.receipts.reopenings == [
            Reopening(
                mark.version,
                WriteEvidence(
                    Sequencer(NEWEST_SEQUENCER),
                    mark.newest_moment if scene.is_sha256 else None,
                ),
                reopened=True,
            )
        ]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, mark.version),
            announcement_of(scene.contract, mark.version, write_ordinal=1),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1]
        assert final == mark.receipt_of_the_rewrite(scene, 1, sequenced=True)
        assert object_calls(scene.calls() - before) == (
            0,
            3 if scene.is_sha256 else 0,
            1,
        )


class TestARewriteSeenThroughItsMomentOnly:
    @pytest.mark.parametrize("mode", MODES)
    def test_the_receipt_of_a_moment_only_mark_never_gains_a_sequencer(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        mark = settled(scene, by_reconcile=True)
        third = scene.overwrite_with(DATA)

        outcome = scene.deliver(mark.rewrite, REDELIVERY)

        assert outcome is IngestOutcome.REGISTERED
        assert scene.stored_receipt(mark.version) == scene.committed_receipt(
            third, write_ordinal=2
        )
