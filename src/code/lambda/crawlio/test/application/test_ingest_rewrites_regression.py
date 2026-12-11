from dataclasses import replace

import pytest
from crawlio.adapters.faults.crash_plan import CrashTiming, FailurePoint, PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import Receipt
from crawlio.ports.errors import TransientError

from .integrity_fixtures import ETAG, SHA256, notified
from .rewrite_fixtures import (
    NO_CALLS,
    REDELIVERY,
    THIRD_DELIVERY,
    Rewriting,
    announcement_ids,
    announcement_of,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]


def newest_mark_receipt(scene: Rewriting, rewrite: ObjectVersion) -> Receipt:
    receipt = scene.committed_receipt(rewrite, write_ordinal=1)

    return receipt if scene.is_sha256 else replace(receipt, last_modified=None)


def open_fails_second_time() -> FailurePoint:
    return FailurePoint(
        PortCall.OBJECTS_OPEN,
        CrashTiming.BEFORE,
        TransientError("open", "SlowDown"),
        occurrence=2,
    )


class TestTheStoredEvidenceNeverRegresses:
    @pytest.mark.parametrize("mode", MODES)
    def test_a_stale_holder_completing_a_reopened_generation_keeps_the_newer_evidence(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[open_fails_second_time()])
        first = scene.write()
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write()
        assert scene.deliver(rewrite, REDELIVERY) is IngestOutcome.RETRY
        assert [item.reopened for item in scene.receipts.reopenings] == [True]

        stale = scene.deliver(first, THIRD_DELIVERY)

        version = scene.identified(first)
        assert stale is IngestOutcome.REGISTERED
        assert scene.stored_receipt(version) == newest_mark_receipt(scene, rewrite)

    @pytest.mark.parametrize("mode", MODES)
    def test_the_newest_notification_is_then_a_duplicate_without_s3_or_glue_calls(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[open_fails_second_time()])
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()
        scene.deliver(rewrite, REDELIVERY)
        scene.deliver(first, THIRD_DELIVERY)
        before = scene.calls()

        outcome = scene.deliver(rewrite, "message-4")

        version = scene.identified(first)
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert [item.reopened for item in scene.receipts.reopenings] == [True]
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1, 1]
        assert scene.stored_receipt(version) == newest_mark_receipt(scene, rewrite)

    @pytest.mark.parametrize("mode", MODES)
    def test_a_holder_that_released_before_completing_leaves_the_reopened_write_claimable(
        self, mode: IntegrityMode
    ) -> None:
        scene = Rewriting(mode, failures=[open_fails_second_time()])
        first = scene.write()
        scene.deliver(first)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        version = scene.identified(first)
        assert outcome is IngestOutcome.RETRY
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version)
        ]
        retry = scene.deliver_verbatim(notified(rewrite), THIRD_DELIVERY)
        assert retry is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.receipts.acquired_ordinals() == [0, 1, 1]
