from dataclasses import replace

import pytest
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode

from .integrity_fixtures import ETAG, SHA256, notified
from .rewrite_fixtures import (
    NO_CALLS,
    REDELIVERY,
    Rewriting,
    announcement_ids,
    announcement_of,
)

MODES = [pytest.param(ETAG, id="etag"), pytest.param(SHA256, id="sha256")]
STORED_SEQUENCER = "0000000000000009"
OLDER_SEQUENCER = "0000000000000003"
NEWEST_SEQUENCER = "000000000000000F"
STALE_FIRST = [IngestOutcome.DUPLICATE, IngestOutcome.REGISTERED]
NEWEST_FIRST = [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
STALE_NOTIFICATIONS = [
    pytest.param(ETAG, STORED_SEQUENCER, True, id="etag-equal"),
    pytest.param(ETAG, OLDER_SEQUENCER, True, id="etag-older"),
    pytest.param(SHA256, STORED_SEQUENCER, True, id="sha256-equal"),
    pytest.param(SHA256, OLDER_SEQUENCER, True, id="sha256-older"),
    pytest.param(ETAG, STORED_SEQUENCER, False, id="etag-equal-newest-first"),
    pytest.param(ETAG, OLDER_SEQUENCER, False, id="etag-older-newest-first"),
    pytest.param(SHA256, STORED_SEQUENCER, False, id="sha256-equal-newest-first"),
    pytest.param(SHA256, OLDER_SEQUENCER, False, id="sha256-older-newest-first"),
]


class TestABatchHoldingAStaleAndANewNotificationOfAFinalGeneration:
    @pytest.mark.parametrize(
        ("mode", "stale_sequencer", "stale_first"), STALE_NOTIFICATIONS
    )
    def test_the_rewrite_is_registered_whatever_the_order_in_the_batch(
        self, mode: IntegrityMode, stale_sequencer: str, stale_first: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=STORED_SEQUENCER)
        assert scene.deliver(first) is IngestOutcome.REGISTERED
        rewrite = scene.write(sequencer=NEWEST_SEQUENCER)
        stale = replace(notified(first), sequencer=stale_sequencer)
        newest = notified(rewrite)
        batch = [stale, newest] if stale_first else [newest, stale]

        outcomes = scene.deliver_batch(*batch, correlation_id=REDELIVERY)

        version = scene.identified(first)
        assert outcomes == (STALE_FIRST if stale_first else NEWEST_FIRST)
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version),
            announcement_of(scene.contract, version, write_ordinal=1),
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(
            rewrite, write_ordinal=1
        )


class TestABatchHoldingTwoWritesOfAGenerationNobodyRegisteredYet:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "older_first",
        [
            pytest.param(True, id="older-first"),
            pytest.param(False, id="newer-first"),
        ],
    )
    def test_the_receipt_carries_the_newest_write_and_its_redelivery_is_a_duplicate(
        self, mode: IntegrityMode, older_first: bool
    ) -> None:
        scene = Rewriting(mode)
        first = scene.write(sequencer=STORED_SEQUENCER)
        rewrite = scene.write(sequencer=NEWEST_SEQUENCER)
        batch = [notified(first), notified(rewrite)]
        if not older_first:
            batch.reverse()
        scene.deliver_batch(*batch)
        before = scene.calls()

        outcome = scene.deliver(rewrite, REDELIVERY)

        version = scene.identified(first)
        assert outcome is IngestOutcome.DUPLICATE
        assert scene.calls() - before == NO_CALLS
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, version)
        ]
        assert scene.stored_receipt(version) == scene.committed_receipt(rewrite)
