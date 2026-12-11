from dataclasses import replace

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ReceiptStatus

from .history_fixtures import (
    DELETED,
    HEADS_OF_A_FRESH_OBJECT,
    REDELIVERY,
    STORAGES,
    STORED_SEQUENCER,
    UNCHANGED,
    VERSIONED_UNCHANGED,
    Aftermath,
    Storage,
    committed,
    each_aftermath,
    each_storage,
    held_by_another_worker,
    redelivered_with,
)
from .integrity_fixtures import (
    CHECKSUM,
    DATA,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    announced_keys,
    notified,
)

OTHER_SEQUENCER = "00000000000000AA"
HELD = next(storage for storage in STORAGES if storage.label == "held")
INVALID_SEQUENCERS = ["not-hex", "0x00AB", "1" + "0" * 32]
SPELLINGS_OF_THE_STORED_SEQUENCER = [
    "ab",
    "AB",
    "0AB",
    "00000000000000ab",
    "0" * 30 + "aB",
]


def announced_with(version: ObjectVersion, sequencer: str | None) -> ObjectVersion:
    return replace(notified(version), sequencer=sequencer)


class TestNotificationWithoutASequencer:
    @each_storage()
    def test_identifies_the_object_instead_of_trusting_the_stored_generation(
        self, storage: Storage, aftermath: Aftermath
    ) -> None:
        scene = storage.build(aftermath, STORED_SEQUENCER)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, None)

        assert outcomes == [storage.outcome_after(aftermath)]
        assert scene.heads() > heads_before

    @each_storage()
    def test_registers_the_batch_mate(
        self, storage: Storage, aftermath: Aftermath
    ) -> None:
        scene = storage.build(aftermath, STORED_SEQUENCER)

        outcomes = scene.notify_verbatim(
            announced_with(scene.target, None),
            scene.announced(scene.mate),
            correlation_id=REDELIVERY,
        )

        assert outcomes == [storage.outcome_after(aftermath), IngestOutcome.REGISTERED]
        assert scene.mate.key.key in announced_keys(scene.lake)


class TestStoredGenerationWithoutASequencer:
    @each_storage()
    def test_identifies_the_object_instead_of_trusting_the_stored_generation(
        self, storage: Storage, aftermath: Aftermath
    ) -> None:
        scene = storage.build(aftermath, None)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, STORED_SEQUENCER)

        assert outcomes == [storage.outcome_after(aftermath)]
        assert scene.heads() > heads_before

    @each_storage()
    def test_registers_the_batch_mate(
        self, storage: Storage, aftermath: Aftermath
    ) -> None:
        scene = storage.build(aftermath, None)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [storage.outcome_after(aftermath), IngestOutcome.REGISTERED]
        assert scene.mate.key.key in announced_keys(scene.lake)


class TestUnequalSequencers:
    @each_aftermath(among=(UNCHANGED, DELETED))
    def test_identifies_the_object_instead_of_trusting_a_generation_held_by_another_worker(
        self, aftermath: Aftermath
    ) -> None:
        scene = held_by_another_worker(aftermath, STORED_SEQUENCER)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, OTHER_SEQUENCER)

        assert outcomes == [HELD.outcome_after(aftermath)]
        assert scene.heads() > heads_before

    @each_aftermath(among=(UNCHANGED, DELETED))
    def test_a_lower_one_is_a_duplicate_of_a_committed_generation_without_identifying(
        self, aftermath: Aftermath
    ) -> None:
        scene = committed(aftermath, STORED_SEQUENCER)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, OTHER_SEQUENCER)

        assert outcomes == [IngestOutcome.DUPLICATE]
        assert scene.heads() == heads_before


class TestInvalidSequencers:
    @pytest.mark.parametrize("sequencer", INVALID_SEQUENCERS)
    @each_storage()
    def test_on_the_notification_never_match_the_stored_generation(
        self, storage: Storage, aftermath: Aftermath, sequencer: str
    ) -> None:
        scene = storage.build(aftermath, STORED_SEQUENCER)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, sequencer)

        assert outcomes == [storage.outcome_after(aftermath)]
        assert scene.heads() > heads_before

    @pytest.mark.parametrize("sequencer", INVALID_SEQUENCERS)
    @each_storage()
    def test_on_both_sides_never_match_each_other(
        self, storage: Storage, aftermath: Aftermath, sequencer: str
    ) -> None:
        scene = storage.build(aftermath, sequencer)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, sequencer)

        assert outcomes == [storage.outcome_after(aftermath)]
        assert scene.heads() > heads_before


class TestSequencersThatDifferOnlyInSpelling:
    @pytest.mark.parametrize("spelling", SPELLINGS_OF_THE_STORED_SEQUENCER)
    @each_storage()
    def test_match_the_stored_generation_without_a_head_request(
        self, storage: Storage, aftermath: Aftermath, spelling: str
    ) -> None:
        scene = storage.build(aftermath, STORED_SEQUENCER)
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, spelling)

        assert outcomes == [storage.outcome_when_readable]
        assert scene.heads() == heads_before

    @pytest.mark.parametrize("spelling", SPELLINGS_OF_THE_STORED_SEQUENCER)
    def test_match_a_stored_sequencer_that_was_written_without_padding(
        self, spelling: str
    ) -> None:
        scene = committed(DELETED, "ab")
        heads_before = scene.heads()

        outcomes = redelivered_with(scene, spelling)

        assert outcomes == [IngestOutcome.DUPLICATE]
        assert scene.heads() == heads_before


class TestSameSequencerOnAnotherVersionId:
    def test_registers_the_rewrite_beside_a_final_receipt(self) -> None:
        scene = committed(VERSIONED_UNCHANGED)
        rewritten = scene.objects.put(scene.target.key, DATA, CHECKSUM)
        heads_before = scene.heads()

        outcomes = scene.notify_verbatim(
            announced_with(rewritten, STORED_SEQUENCER), correlation_id=REDELIVERY
        )

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT
        assert [receipt.status for receipt in scene.final_receipts(rewritten)] == [
            ReceiptStatus.COMMITTED
        ]

    def test_registers_the_rewrite_beside_a_live_claim(self) -> None:
        scene = held_by_another_worker(VERSIONED_UNCHANGED)
        rewritten = scene.objects.put(scene.target.key, DATA, CHECKSUM)

        outcomes = scene.notify_verbatim(announced_with(rewritten, STORED_SEQUENCER))

        assert outcomes == [IngestOutcome.REGISTERED]


class TestSameSequencerOnAnotherEtag:
    def test_registers_the_rewrite_beside_a_final_receipt(self) -> None:
        scene = committed(UNCHANGED)
        rewritten = scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)
        heads_before = scene.heads()

        outcomes = scene.notify_verbatim(
            announced_with(rewritten, STORED_SEQUENCER), correlation_id=REDELIVERY
        )

        assert outcomes == [IngestOutcome.REGISTERED]
        assert scene.heads() - heads_before == HEADS_OF_A_FRESH_OBJECT
        assert [receipt.status for receipt in scene.final_receipts(rewritten)] == [
            ReceiptStatus.COMMITTED
        ]

    def test_registers_the_rewrite_beside_a_live_claim(self) -> None:
        scene = held_by_another_worker(UNCHANGED)
        rewritten = scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)

        outcomes = scene.notify_verbatim(announced_with(rewritten, STORED_SEQUENCER))

        assert outcomes == [IngestOutcome.REGISTERED]
