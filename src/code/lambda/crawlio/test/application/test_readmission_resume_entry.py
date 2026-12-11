from collections.abc import Mapping

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.readmission import Readmission
from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ReceiptStatus

from .application_fixtures import DATABASE
from .ingest_fixtures import QUANTITY_FILE, ScriptedSink
from .readmission_fixtures import (
    ProcessDied,
    ReadmissionScene,
    SinkThatDiesOnce,
    attempted_ids_of,
    published_of,
)
from .refresh_fixtures import READMIT_CORRELATION_ID

OTHER_TABLE = TableRef(DATABASE, "rates")
RESUME_CORRELATION_ID = "resume-1"
SECOND_RESUME_CORRELATION_ID = "resume-2"


def resumed(
    scene: ReadmissionScene,
    correlation_id: str = RESUME_CORRELATION_ID,
    readmission: Readmission | None = None,
) -> Mapping[ObjectVersion, IngestOutcome]:
    chosen = scene.readmission if readmission is None else readmission

    return chosen.resume(scene.ref, correlation_id)


class TestResumeWithNothingReopened:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()

    def test_returns_nothing_for_a_table_without_receipts(self) -> None:
        assert resumed(self.scene) == {}
        assert self.scene.sink.attempts == []

    def test_returns_nothing_and_leaves_quarantined_files_untouched(self) -> None:
        first = self.scene.quarantined("first.parquet")
        second = self.scene.quarantined("second.parquet")

        outcomes = resumed(self.scene)

        assert outcomes == {}
        assert set(self.scene.still_quarantined()) == {first, second}

    def test_neither_reopens_nor_claims_nor_publishes_anything(self) -> None:
        self.scene.quarantined("quarantined.parquet")
        claimed_before = list(self.scene.receipts.claimed)

        resumed(self.scene)

        assert self.scene.receipts.reopened == []
        assert self.scene.receipts.claimed == claimed_before
        assert self.scene.sink.attempts == []

    def test_returns_nothing_once_a_completed_readmission_left_no_reopened_file(
        self,
    ) -> None:
        self.scene.quarantined("quarantined.parquet")
        self.scene.readmission.readmit(self.scene.ref, READMIT_CORRELATION_ID)
        attempts_before = len(self.scene.sink.attempts)

        outcomes = resumed(self.scene)

        assert outcomes == {}
        assert len(self.scene.sink.attempts) == attempts_before


class TestResumeAfterACrashBetweenReopenAndIngest:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()
        [self.stranded] = self.scene.stranded_by_a_crash_after_reopen(
            "stranded.parquet"
        )
        self.reopened_by_the_crashed_run = list(self.scene.receipts.reopened)

    def test_ingests_the_stranded_file(self) -> None:
        outcomes = resumed(self.scene)

        assert outcomes == {self.stranded: IngestOutcome.REGISTERED}
        assert self.scene.versions_with(ReceiptStatus.COMMITTED) == [self.stranded]

    def test_does_not_reopen_anything_again(self) -> None:
        resumed(self.scene)

        assert self.scene.receipts.reopened == self.reopened_by_the_crashed_run

    def test_publishes_one_partition_as_an_operator_event_under_the_given_correlation(
        self,
    ) -> None:
        resumed(self.scene, SECOND_RESUME_CORRELATION_ID)

        envelopes = published_of(self.scene.sink, EventType.PARTITION_AVAILABLE)
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.OPERATOR]
        assert [envelope.correlation_id for envelope in envelopes] == [
            SECOND_RESUME_CORRELATION_ID
        ]

    def test_returns_nothing_on_a_second_resume(self) -> None:
        resumed(self.scene)
        attempts_before = len(self.scene.sink.attempts)

        again = resumed(self.scene, SECOND_RESUME_CORRELATION_ID)

        assert again == {}
        assert len(self.scene.sink.attempts) == attempts_before

    def test_leaves_a_newly_quarantined_file_quarantined_and_unreopened(self) -> None:
        quarantined = self.scene.quarantined("quarantined.parquet")

        outcomes = resumed(self.scene)

        assert outcomes == {self.stranded: IngestOutcome.REGISTERED}
        assert self.scene.still_quarantined() == [quarantined]
        assert self.scene.receipts.reopened == self.reopened_by_the_crashed_run

    def test_lets_a_later_readmission_pick_up_the_file_left_quarantined(self) -> None:
        quarantined = self.scene.quarantined("quarantined.parquet")
        resumed(self.scene)

        later = self.scene.readmission.readmit(
            self.scene.ref, SECOND_RESUME_CORRELATION_ID
        )

        assert later == {quarantined: IngestOutcome.REGISTERED}

    def test_ingests_every_stranded_file_in_batches_of_the_configured_size(
        self,
    ) -> None:
        extra = self.scene.quarantined("extra-stranded.parquet")
        assert self.scene.receipts.reopen(extra) is True
        readmission = self.scene.readmission_to(self.scene.sink, batch_size=1)

        outcomes = resumed(self.scene, readmission=readmission)

        assert outcomes == {
            self.stranded: IngestOutcome.REGISTERED,
            extra: IngestOutcome.REGISTERED,
        }
        assert [len(attempt) for attempt in self.scene.sink.attempts] == [1, 1]


class TestResumeLeavesOtherTablesAlone:
    def test_ignores_a_file_reopened_for_another_table(self) -> None:
        scene = ReadmissionScene()
        elsewhere = scene.quarantined("rates.parquet", table=OTHER_TABLE)
        assert scene.receipts.reopen(elsewhere) is True

        outcomes = resumed(scene)

        assert outcomes == {}
        assert scene.sink.attempts == []
        assert scene.receipts.reopened_for_table(OTHER_TABLE) == (elsewhere,)


class TestResumeAfterIngestAskedForARetry:
    def setup_method(self) -> None:
        self.sink = ScriptedSink()
        self.scene = ReadmissionScene(self.sink)
        self.quarantined = self.scene.quarantined("quarantined.parquet")
        self.sink.rejected_types.add(EventType.PARTITION_AVAILABLE)
        self.first = self.scene.readmission.readmit(
            self.scene.ref, READMIT_CORRELATION_ID
        )
        self.failed_ids = attempted_ids_of(self.sink, EventType.PARTITION_AVAILABLE)

    def test_keeps_asking_for_a_retry_while_the_sink_is_down(self) -> None:
        second = resumed(self.scene)
        third = resumed(self.scene, SECOND_RESUME_CORRELATION_ID)

        assert self.first == {self.quarantined: IngestOutcome.RETRY}
        assert second == {self.quarantined: IngestOutcome.RETRY}
        assert third == {self.quarantined: IngestOutcome.RETRY}

    def test_publishes_the_same_event_once_the_sink_recovers(self) -> None:
        self.sink.recover()

        outcomes = resumed(self.scene)

        assert outcomes == {self.quarantined: IngestOutcome.REGISTERED}
        assert [
            envelope.id
            for envelope in published_of(self.sink, EventType.PARTITION_AVAILABLE)
        ] == self.failed_ids

    def test_never_reopens_the_file_again(self) -> None:
        resumed(self.scene)
        self.sink.recover()
        resumed(self.scene, SECOND_RESUME_CORRELATION_ID)

        assert self.scene.receipts.reopened == [self.quarantined]

    def test_returns_nothing_after_the_resumed_file_completed(self) -> None:
        self.sink.recover()
        resumed(self.scene)
        attempts_before = len(self.sink.attempts)

        again = resumed(self.scene, SECOND_RESUME_CORRELATION_ID)

        assert again == {}
        assert len(self.sink.attempts) == attempts_before

    def test_keeps_the_original_operator_origin_on_the_resumed_event(self) -> None:
        self.sink.recover()

        resumed(self.scene)

        envelopes = published_of(self.sink, EventType.PARTITION_AVAILABLE)
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.OPERATOR]


class TestResumeUnderLeases:
    def test_reports_busy_while_the_crashed_run_still_holds_the_lease(self) -> None:
        sink = SinkThatDiesOnce()
        scene = ReadmissionScene()
        crashing = scene.readmission_to(sink)
        stranded = scene.quarantined("stranded.parquet")
        with pytest.raises(ProcessDied):
            crashing.readmit(scene.ref, READMIT_CORRELATION_ID)
        seen_before = list(sink.seen)

        outcomes = resumed(scene, readmission=crashing)

        assert outcomes == {stranded: IngestOutcome.BUSY}
        assert sink.seen == seen_before
        assert sink.accepted == []

    def test_resumes_the_staged_event_once_the_lease_has_expired(self) -> None:
        sink = SinkThatDiesOnce()
        scene = ReadmissionScene()
        crashing = scene.readmission_to(sink)
        stranded = scene.quarantined("stranded.parquet")
        with pytest.raises(ProcessDied):
            crashing.readmit(scene.ref, READMIT_CORRELATION_ID)
        staged_ids = [envelope.id for envelope in sink.seen]
        scene.expire_leases()

        outcomes = resumed(scene, readmission=crashing)

        assert outcomes == {stranded: IngestOutcome.REGISTERED}
        assert [envelope.id for envelope in sink.accepted] == staged_ids
        assert scene.receipts.reopened == [stranded]


class TestResumeNeverReopensARequarantinedFile:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()
        self.version = self.scene.quarantined("quantity.parquet", QUANTITY_FILE)
        self.first = self.scene.readmission.readmit(
            self.scene.ref, READMIT_CORRELATION_ID
        )

    def test_starts_with_the_file_quarantined_again_by_the_strict_policy(self) -> None:
        assert self.first == {self.version: IngestOutcome.QUARANTINED}
        assert self.scene.still_quarantined() == [self.version]

    def test_resumes_nothing_and_leaves_the_file_quarantined(self) -> None:
        outcomes = resumed(self.scene)

        assert outcomes == {}
        assert self.scene.still_quarantined() == [self.version]
        assert self.scene.receipts.reopened == [self.version]
