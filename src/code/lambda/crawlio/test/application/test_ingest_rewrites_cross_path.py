from dataclasses import replace

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.events import EventOrigin

from .integrity_fixtures import ETAG, SHA256
from .rewrite_fixtures import (
    AWAITING_RECONCILE_APPLY,
    REDELIVERY,
    THIRD_DELIVERY,
    Calls,
    Rewriting,
    announcement_ids,
    announcement_of,
    announcement_origins,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
HEADS_THAT_FIND_NO_REWRITE = {ETAG: Calls(heads=1), SHA256: Calls(checksum_heads=1)}


class TestANotificationAndAReconcileForOneRewriteShareOneId:
    @AWAITING_RECONCILE_APPLY
    @pytest.mark.parametrize("mode", MODES)
    def test_the_notification_first_leaves_the_reconcile_nothing_to_announce(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()
        assert scene.deliver(rewrite, REDELIVERY) is IngestOutcome.REGISTERED

        scene.reconcile()

        version = scene.identified(first)
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert announcement_origins(scene.lake) == [
            EventOrigin.NOTIFICATION,
            EventOrigin.NOTIFICATION,
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1]

    @AWAITING_RECONCILE_APPLY
    @pytest.mark.parametrize("mode", MODES)
    def test_the_reconcile_first_leaves_the_notification_a_duplicate(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()
        scene.reconcile()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        version = scene.identified(first)
        assert outcome is IngestOutcome.DUPLICATE
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert announcement_origins(scene.lake) == [
            EventOrigin.NOTIFICATION,
            EventOrigin.RECONCILE,
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1]


class TestTheNotificationOfAnAlreadyReconciledWrite:
    @pytest.mark.parametrize("mode", MODES)
    def test_it_is_a_duplicate_under_the_reconciled_evidence(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write()
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write()
        reconciled = scene.settle_by_reconcile(first, rewrite)
        version = scene.identified(first)
        published = len(scene.lake.sink.published)
        before = scene.calls()

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == HEADS_THAT_FIND_NO_REWRITE[mode]
        assert scene.receipts.reopenings == []
        assert len(scene.lake.sink.published) == published
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version)
        ]
        assert scene.stored_receipt(version) == replace(reconciled, completed_at=None)
