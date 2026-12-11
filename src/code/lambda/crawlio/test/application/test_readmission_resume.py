from collections.abc import Mapping

import pytest
from crawlio.application.ingest import IngestOutcome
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
RERUN_CORRELATION_ID = "readmit-2"
THIRD_CORRELATION_ID = "readmit-3"


def by_uri_then_generation(version: ObjectVersion) -> tuple[str, str]:
    return (version.key.uri, version.generation)


class TestPlanIncludesFilesReopenedButNotCompleted:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()

    def test_lists_a_file_reopened_by_a_run_that_crashed_before_ingesting_it(
        self,
    ) -> None:
        [stranded] = self.scene.stranded_by_a_crash_after_reopen("stranded.parquet")

        plan = self.scene.readmission.plan(self.scene.ref)

        assert self.scene.still_quarantined() == []
        assert plan == (stranded,)

    def test_lists_stranded_files_beside_quarantined_ones_each_group_in_its_order(
        self,
    ) -> None:
        stranded = self.scene.stranded_by_a_crash_after_reopen(
            "stranded-b.parquet", "stranded-c.parquet", "stranded-a.parquet"
        )
        oldest = self.scene.quarantined("oldest.parquet")
        newest = self.scene.quarantined("newest.parquet")

        plan = self.scene.readmission.plan(self.scene.ref)

        assert len(plan) == 5
        assert [version for version in plan if version in (oldest, newest)] == [
            newest,
            oldest,
        ]
        assert [version for version in plan if version in stranded] == sorted(
            stranded, key=by_uri_then_generation
        )

    def test_leaves_out_a_file_reopened_for_another_table(self) -> None:
        elsewhere = self.scene.quarantined("rates.parquet", table=OTHER_TABLE)
        assert self.scene.receipts.reopen(elsewhere) is True

        assert self.scene.readmission.plan(self.scene.ref) == ()

    def test_leaves_out_a_file_once_its_readmission_completed(self) -> None:
        self.scene.stranded_by_a_crash_after_reopen("stranded.parquet")
        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert self.scene.readmission.plan(self.scene.ref) == ()

    def test_reopens_and_claims_nothing_while_planning(self) -> None:
        self.scene.stranded_by_a_crash_after_reopen("stranded.parquet")
        self.scene.quarantined("quarantined.parquet")
        reopened_before = list(self.scene.receipts.reopened)
        claimed_before = list(self.scene.receipts.claimed)

        self.scene.readmission.plan(self.scene.ref)

        assert self.scene.receipts.reopened == reopened_before
        assert self.scene.receipts.claimed == claimed_before


class TestRerunAfterACrashBetweenReopenAndIngest:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()
        [self.stranded] = self.scene.stranded_by_a_crash_after_reopen(
            "stranded.parquet"
        )
        self.reopened_by_the_crashed_run = list(self.scene.receipts.reopened)

    def test_readmits_the_stranded_file(self) -> None:
        outcomes = self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert outcomes == {self.stranded: IngestOutcome.REGISTERED}
        assert self.scene.versions_with(ReceiptStatus.COMMITTED) == [self.stranded]

    def test_does_not_reopen_the_stranded_file_again(self) -> None:
        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert self.scene.receipts.reopened == self.reopened_by_the_crashed_run

    def test_publishes_the_partition_once_as_an_operator_event_under_the_rerun(
        self,
    ) -> None:
        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        envelopes = published_of(self.scene.sink, EventType.PARTITION_AVAILABLE)
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.OPERATOR]
        assert [envelope.correlation_id for envelope in envelopes] == [
            RERUN_CORRELATION_ID
        ]

    def test_readmits_nothing_on_a_further_rerun(self) -> None:
        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        again = self.scene.readmission.readmit(self.scene.ref, THIRD_CORRELATION_ID)

        assert again == {}
        assert len(self.scene.sink.attempts) == 1

    def test_readmits_a_stranded_file_beside_a_newly_quarantined_one(self) -> None:
        quarantined = self.scene.quarantined("quarantined.parquet")

        outcomes = self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert outcomes == {
            self.stranded: IngestOutcome.REGISTERED,
            quarantined: IngestOutcome.REGISTERED,
        }
        assert self.scene.receipts.reopened == [
            *self.reopened_by_the_crashed_run,
            quarantined,
        ]

    def test_hands_every_file_to_ingest_in_batches_of_the_configured_size(
        self,
    ) -> None:
        extra_stranded = self.scene.quarantined("extra-stranded.parquet")
        assert self.scene.receipts.reopen(extra_stranded) is True
        quarantined = self.scene.quarantined("quarantined.parquet")
        readmission = self.scene.readmission_to(self.scene.sink, batch_size=1)

        outcomes = readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert set(outcomes) == {self.stranded, extra_stranded, quarantined}
        assert set(outcomes.values()) == {IngestOutcome.REGISTERED}
        assert [len(attempt) for attempt in self.scene.sink.attempts] == [1, 1, 1]


class TestRerunAfterIngestAskedForARetry:
    def setup_method(self) -> None:
        self.sink = ScriptedSink()
        self.scene = ReadmissionScene(self.sink)
        self.quarantined = self.scene.quarantined("quarantined.parquet")
        self.sink.rejected_types.add(EventType.PARTITION_AVAILABLE)
        self.first = self.scene.readmission.readmit(
            self.scene.ref, READMIT_CORRELATION_ID
        )
        self.failed_ids = attempted_ids_of(self.sink, EventType.PARTITION_AVAILABLE)

    def test_starts_with_the_file_reopened_and_waiting_for_a_retry(self) -> None:
        assert self.first == {self.quarantined: IngestOutcome.RETRY}
        assert self.scene.still_quarantined() == []
        assert len(self.failed_ids) == 1

    def test_resumes_the_file_and_publishes_the_same_event(self) -> None:
        self.sink.recover()

        outcomes = self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert outcomes == {self.quarantined: IngestOutcome.REGISTERED}
        assert [
            envelope.id
            for envelope in published_of(self.sink, EventType.PARTITION_AVAILABLE)
        ] == self.failed_ids

    def test_does_not_reopen_the_file_again(self) -> None:
        self.sink.recover()

        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert self.scene.receipts.reopened == [self.quarantined]

    def test_keeps_the_file_waiting_while_the_sink_is_still_down(self) -> None:
        second = self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)
        self.sink.recover()

        third = self.scene.readmission.readmit(self.scene.ref, THIRD_CORRELATION_ID)

        assert second == {self.quarantined: IngestOutcome.RETRY}
        assert third == {self.quarantined: IngestOutcome.REGISTERED}
        assert self.scene.receipts.reopened == [self.quarantined]

    def test_keeps_the_original_operator_origin_on_the_resumed_event(self) -> None:
        self.sink.recover()

        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        envelopes = published_of(self.sink, EventType.PARTITION_AVAILABLE)
        assert [envelope.origin for envelope in envelopes] == [EventOrigin.OPERATOR]

    def test_readmits_nothing_once_the_resumed_file_completed(self) -> None:
        self.sink.recover()
        self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)
        attempts_before = len(self.sink.attempts)

        again = self.scene.readmission.readmit(self.scene.ref, THIRD_CORRELATION_ID)

        assert again == {}
        assert len(self.sink.attempts) == attempts_before


class TestRerunWhileAnotherInvocationHoldsTheLease:
    def test_reports_busy_without_publishing_while_the_first_run_is_still_publishing(
        self,
    ) -> None:
        reruns: list[Mapping[ObjectVersion, IngestOutcome]] = []

        def rerun_while_publishing() -> None:
            reruns.append(scene.readmission.readmit(scene.ref, RERUN_CORRELATION_ID))

        sink = ScriptedSink(on_publish=rerun_while_publishing)
        scene = ReadmissionScene(sink)
        quarantined = scene.quarantined("quarantined.parquet")

        scene.readmission.readmit(scene.ref, READMIT_CORRELATION_ID)

        assert reruns == [{quarantined: IngestOutcome.BUSY}]
        assert len(sink.attempts) == 1
        assert scene.receipts.reopened == [quarantined]

    def test_reports_busy_for_a_file_whose_crashed_run_still_holds_the_lease(
        self,
    ) -> None:
        sink = SinkThatDiesOnce()
        scene = ReadmissionScene()
        crashing = scene.readmission_to(sink)
        stranded = scene.quarantined("stranded.parquet")
        with pytest.raises(ProcessDied):
            crashing.readmit(scene.ref, READMIT_CORRELATION_ID)
        published_before = list(sink.seen)

        outcomes = crashing.readmit(scene.ref, RERUN_CORRELATION_ID)

        assert outcomes == {stranded: IngestOutcome.BUSY}
        assert sink.seen == published_before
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

        outcomes = crashing.readmit(scene.ref, RERUN_CORRELATION_ID)

        assert outcomes == {stranded: IngestOutcome.REGISTERED}
        assert [envelope.id for envelope in sink.accepted] == staged_ids
        assert scene.receipts.reopened == [stranded]


class TestRequarantinedFileIsPlannedOnce:
    def setup_method(self) -> None:
        self.scene = ReadmissionScene()
        self.version = self.scene.quarantined("quantity.parquet", QUANTITY_FILE)
        self.first = self.scene.readmission.readmit(
            self.scene.ref, READMIT_CORRELATION_ID
        )

    def test_starts_with_the_file_quarantined_again_by_the_strict_policy(self) -> None:
        assert self.first == {self.version: IngestOutcome.QUARANTINED}
        assert self.scene.still_quarantined() == [self.version]

    def test_plans_the_requarantined_file_exactly_once(self) -> None:
        assert self.scene.readmission.plan(self.scene.ref) == (self.version,)

    def test_readmits_the_requarantined_file_once_per_run(self) -> None:
        second = self.scene.readmission.readmit(self.scene.ref, RERUN_CORRELATION_ID)

        assert second == {self.version: IngestOutcome.QUARANTINED}
        assert self.scene.receipts.reopened == [self.version, self.version]
