from collections.abc import Callable

import pytest
from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ClaimStatus, ReceiptStatus
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved
from crawlio.ports.errors import TransientError

from .fate_fixtures import (
    MATE_TABLE,
    REMOVED_FATE,
    SUPERSEDED_FATE,
    TARGET_TABLE,
    Fate,
    Scene,
    by_id,
    failing,
    failing_at_each,
    uninterrupted_receipts,
)
from .ingest_fixtures import TABLE_REF, partition_available
from .integrity_fixtures import (
    CHECKSUM,
    ETAG,
    OTHER_CHECKSUM,
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    REGION_VALUES,
    ROWS,
    SHA256,
    announced_keys,
    receipt_count,
)

FIRST_HEAD = 1
MATE_ROWS = ROWS + 2
SECOND_HEAD_OF_TARGET = 3
FIRST_HEAD_OF_REDELIVERY = 4
REDELIVERY = "message-2"


def generation_changed(target: ObjectVersion) -> Exception:
    return ObjectGenerationChanged(target.key.key, target.generation)


def removed(target: ObjectVersion) -> Exception:
    return ObjectRemoved(target.key.key, target.generation)


def overwritten_in_the_store() -> Scene:
    scene = Scene.create(ETAG)
    scene.objects.put(scene.target.key, OTHER_DATA)

    return scene


def generation_changed_on_open() -> Scene:
    return Scene.create(ETAG, failing(PortCall.OBJECTS_OPEN, generation_changed))


def checksum_changed_between_heads() -> Scene:
    scene = Scene.create(SHA256)
    scene.objects.report_checksums(CHECKSUM, OTHER_DATA_CHECKSUM, OTHER_CHECKSUM)

    return scene


def removed_on_open() -> Scene:
    return Scene.create(ETAG, failing(PortCall.OBJECTS_OPEN, removed))


def removed_at_the_second_head() -> Scene:
    return Scene.create(
        SHA256,
        failing(PortCall.OBJECTS_HEAD, removed, occurrence=SECOND_HEAD_OF_TARGET),
    )


def deleted_from_the_store() -> Scene:
    scene = Scene.create(ETAG)
    scene.objects.delete(scene.target.key)

    return scene


def overwritten_before_the_claim() -> Scene:
    scene = Scene.create(SHA256)
    scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)

    return scene


def removed_at_the_first_head() -> Scene:
    return Scene.create(
        SHA256,
        failing_at_each(
            PortCall.OBJECTS_HEAD, removed, FIRST_HEAD, FIRST_HEAD_OF_REDELIVERY
        ),
    )


def deleted_before_the_claim() -> Scene:
    scene = Scene.create(SHA256)
    scene.objects.delete(scene.target.key)

    return scene


FATES = pytest.mark.parametrize(
    ("build", "fate"),
    [
        pytest.param(overwritten_in_the_store, SUPERSEDED_FATE, id="overwritten"),
        pytest.param(
            generation_changed_on_open, SUPERSEDED_FATE, id="generation-changed"
        ),
        pytest.param(
            checksum_changed_between_heads, SUPERSEDED_FATE, id="checksum-changed"
        ),
        pytest.param(removed_on_open, REMOVED_FATE, id="removed-on-open"),
        pytest.param(
            removed_at_the_second_head, REMOVED_FATE, id="removed-at-second-head"
        ),
        pytest.param(deleted_from_the_store, REMOVED_FATE, id="deleted-from-store"),
    ],
)
REMOVALS = pytest.mark.parametrize(
    "build",
    [
        pytest.param(removed_at_the_first_head, id="removed-at-first-head"),
        pytest.param(deleted_before_the_claim, id="deleted-from-store"),
    ],
)


class TestObjectFateAfterTheClaim:
    @FATES
    def test_gives_the_object_the_outcome_of_its_fate(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        outcomes = scene.notify(*scene.batch)

        assert outcomes[0] is fate.outcome
        assert fate.outcome.disposition is Disposition.TERMINAL

    @FATES
    def test_finalizes_the_claim_with_a_receipt_of_the_fate(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        scene.notify(*scene.batch)

        receipts = scene.final_receipts(scene.target)
        assert [(receipt.status, receipt.table) for receipt in receipts] == [
            (fate.status, TABLE_REF)
        ]
        assert scene.claim_status(scene.target) is ClaimStatus.FINALIZED

    @FATES
    def test_writes_and_publishes_nothing_for_the_object(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        scene.notify(*scene.batch)

        assert scene.target_creations() == []
        assert list(scene.lake.state.changes(TABLE_REF)) == []
        assert scene.staged_for_target() == []
        assert scene.published_for_target() == []

    @FATES
    def test_treats_a_redelivery_as_a_duplicate_without_touching_anything(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()
        scene.notify(*scene.batch)
        before = scene.footprint()

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE]
        assert scene.footprint() == before

    @FATES
    def test_registers_the_batch_mate(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        outcomes = scene.notify(*scene.batch)

        assert outcomes[1] is IngestOutcome.REGISTERED
        assert announced_keys(scene.lake) == {scene.mate.key.key}
        assert scene.catalog.created_values() == [(MATE_TABLE, {REGION_VALUES})]
        assert scene.claim_status(scene.mate) is ClaimStatus.FINALIZED


class TestOverwriteBeforeTheClaim:
    def test_supersedes_the_stale_notification_and_registers_the_batch_mate(
        self,
    ) -> None:
        scene = overwritten_before_the_claim()

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [IngestOutcome.SUPERSEDED, IngestOutcome.REGISTERED]
        assert outcomes[0].disposition is Disposition.TERMINAL
        assert announced_keys(scene.lake) == {scene.mate.key.key}

    def test_writes_no_receipt_and_never_claims_the_stale_generation(self) -> None:
        scene = overwritten_before_the_claim()

        scene.notify(*scene.batch)

        assert scene.receipts.claimed == [scene.mate]
        assert scene.final_receipts(scene.target) == []
        assert receipt_count(scene.lake, TABLE_REF) == 0

    def test_supersedes_a_redelivery_again_because_no_receipt_exists(self) -> None:
        scene = overwritten_before_the_claim()
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.SUPERSEDED, IngestOutcome.DUPLICATE]
        assert receipt_count(scene.lake, TABLE_REF) == 0


def overwrite_in_the_store(scene: Scene, mode: IntegrityMode) -> None:
    checksum = OTHER_DATA_CHECKSUM if mode is SHA256 else None
    scene.objects.put(scene.target.key, OTHER_DATA, checksum)


def delete_from_the_store(scene: Scene, _mode: IntegrityMode) -> None:
    scene.objects.delete(scene.target.key)


def changed_after_a_failed_publish(
    mode: IntegrityMode, change: Callable[[Scene, IntegrityMode], None]
) -> Scene:
    scene = Scene.create(
        mode,
        failing(
            PortCall.SINK_PUBLISH,
            lambda _target: TransientError("sink.publish", "SlowDown"),
        ),
    )
    scene.notify(scene.target)
    change(scene, mode)

    return scene


def staged_generation_changed(*marks: pytest.MarkDecorator) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        ("mode", "change"),
        [
            pytest.param(
                ETAG,
                overwrite_in_the_store,
                id="etag-overwritten",
                marks=marks,
            ),
            pytest.param(
                ETAG,
                delete_from_the_store,
                id="etag-deleted",
                marks=marks,
            ),
            pytest.param(
                SHA256,
                overwrite_in_the_store,
                id="sha256-overwritten",
                marks=marks,
            ),
            pytest.param(
                SHA256,
                delete_from_the_store,
                id="sha256-deleted",
                marks=marks,
            ),
        ],
    )


class TestObjectChangedWhileItsAnnouncementIsStaged:
    @staged_generation_changed()
    def test_replays_the_staged_envelopes_unchanged(
        self, mode: IntegrityMode, change: Callable[[Scene, IntegrityMode], None]
    ) -> None:
        scene = changed_after_a_failed_publish(mode, change)
        (staged,) = scene.staged_for_target()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert sorted(scene.published_for_target(), key=by_id) == sorted(
            staged, key=by_id
        )

    @staged_generation_changed()
    def test_finalizes_the_receipt_as_committed_once_the_sinks_accept_them(
        self, mode: IntegrityMode, change: Callable[[Scene, IntegrityMode], None]
    ) -> None:
        scene = changed_after_a_failed_publish(mode, change)

        outcomes = scene.notify(scene.target, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED]
        assert [r.status for r in scene.final_receipts(scene.target)] == [
            ReceiptStatus.COMMITTED
        ]
        assert scene.claim_status(scene.target) is ClaimStatus.FINALIZED

    @staged_generation_changed()
    def test_neither_reads_nor_registers_anything_again(
        self, mode: IntegrityMode, change: Callable[[Scene, IntegrityMode], None]
    ) -> None:
        scene = changed_after_a_failed_publish(mode, change)
        before = scene.footprint()

        scene.notify(scene.target, correlation_id=REDELIVERY)

        after = scene.footprint()
        assert (after.reads, after.creations) == (before.reads, before.creations)

    @staged_generation_changed()
    def test_completes_with_the_receipt_an_uninterrupted_delivery_writes(
        self, mode: IntegrityMode, change: Callable[[Scene, IntegrityMode], None]
    ) -> None:
        scene = changed_after_a_failed_publish(mode, change)

        scene.notify(scene.target, correlation_id=REDELIVERY)

        assert scene.timeless_receipts(scene.target) == uninterrupted_receipts(mode)


class TestRemovalBeforeTheClaim:
    @REMOVALS
    def test_reports_the_object_as_removed_and_registers_the_batch_mate(
        self, build: Callable[[], Scene]
    ) -> None:
        scene = build()

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [IngestOutcome.OBJECT_REMOVED, IngestOutcome.REGISTERED]
        assert IngestOutcome.OBJECT_REMOVED.disposition is Disposition.TERMINAL

    @REMOVALS
    def test_writes_no_receipt_because_the_generation_is_unknowable(
        self, build: Callable[[], Scene]
    ) -> None:
        scene = build()

        scene.notify(*scene.batch)

        assert scene.final_receipts(scene.target) == []
        assert receipt_count(scene.lake, TABLE_REF) == 0
        assert announced_keys(scene.lake) == {scene.mate.key.key}

    @REMOVALS
    def test_reports_a_redelivery_as_removed_again(
        self, build: Callable[[], Scene]
    ) -> None:
        scene = build()
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.OBJECT_REMOVED, IngestOutcome.DUPLICATE]


def overwritten_beside_a_mate_of_the_partition() -> Scene:
    scene = Scene.create(ETAG, shared_partition=True)
    scene.objects.put(scene.target.key, OTHER_DATA)

    return scene


def removed_on_open_beside_a_mate_of_the_partition() -> Scene:
    return Scene.create(
        ETAG, failing(PortCall.OBJECTS_OPEN, removed), shared_partition=True
    )


SHARED_PARTITION_FATES = pytest.mark.parametrize(
    ("build", "fate"),
    [
        pytest.param(
            overwritten_beside_a_mate_of_the_partition,
            SUPERSEDED_FATE,
            id="overwritten",
        ),
        pytest.param(
            removed_on_open_beside_a_mate_of_the_partition,
            REMOVED_FATE,
            id="removed-on-open",
        ),
    ],
)


class TestObjectFateBesideAMateOfTheSamePartition:
    @SHARED_PARTITION_FATES
    def test_announces_the_partition_with_the_mate_alone(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        outcomes = scene.notify(*scene.batch)

        announcement = partition_available(
            scene.mate_contract, REGION_VALUES, (scene.mate, MATE_ROWS)
        )
        assert outcomes[1] is IngestOutcome.REGISTERED
        assert announced_keys(scene.lake) == {scene.mate.key.key}
        assert [envelope.id for envelope in scene.lake.sink.published] == [
            announcement.event_id
        ]

    @SHARED_PARTITION_FATES
    def test_registers_the_partition_once_for_the_mate(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()

        scene.notify(*scene.batch)

        assert scene.catalog.created_values() == [(TARGET_TABLE, {REGION_VALUES})]
        assert scene.receipts.statuses == {
            scene.mate: ReceiptStatus.COMMITTED,
            scene.target: fate.status,
        }

    @SHARED_PARTITION_FATES
    def test_keeps_the_fated_object_out_of_the_partition_on_redelivery(
        self, build: Callable[[], Scene], fate: Fate
    ) -> None:
        scene = build()
        scene.notify(*scene.batch)
        before = scene.footprint()

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE]
        assert scene.footprint() == before
