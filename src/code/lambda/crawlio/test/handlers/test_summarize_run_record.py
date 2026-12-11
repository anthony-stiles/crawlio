from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    FailurePoint,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.domain.identity import TableRef
from crawlio.domain.state import RunKind, RunRecord, RunSummary
from crawlio.handlers.bounded_error import MAXIMUM_MESSAGE_LENGTH
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.reconcile import (
    ReconcileHandlers,
    ReconcileInputError,
    RunSummaryResponse,
    ScopeName,
    summarize_run,
)
from crawlio.handlers.run_summary import (
    MapRunResults,
    ResultFileTooLarge,
    RunSummaryError,
)
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.archive import ArchiveUnavailable
from crawlio.ports.errors import OperatorActionRequired, TransientError
from hypothesis import given, settings
from hypothesis import strategies as st

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BUCKET,
    CRAWLIO_VERSION,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    inventory_config,
    new_memory_ports,
)
from .test_run_summary_edges import FailingArchive
from .test_summarize_run import (
    EXECUTION_ARN,
    MAP_FAILURE,
    MAP_FAILURE_CAUSE,
    MISSING_KEY,
    STARTED_AT,
    SUMMARIZED_MESSAGE,
    ReconcileLog,
    RecordingArchive,
    SummaryHarness,
    expected_summary,
    map_failure_result,
    result_of,
    summary_event,
    without,
)

STARTED_MOMENT = datetime(2026, 10, 28, 15, 21, 7, 250_000, tzinfo=UTC)
LATER_STARTED_AT = "2026-10-28T15:25:00.000Z"
LATER_STARTED_MOMENT = datetime(2026, 10, 28, 15, 25, tzinfo=UTC)
OTHER_EXECUTION_ARN = (
    "arn:aws:states:us-east-1:123456789012:execution:reconcile-table:run-2"
)
MIXED_CASE_EXECUTION_ARN = (
    "arn:aws:states:us-east-1:123456789012:execution:Reconcile-Table:Run-1"
)
MANIFEST_URI = f"s3://{BUCKET}/crawlio-archive/reconcile/results/run-1/manifest.json"
OVERFLOWING_STARTS = [
    pytest.param("0001-01-01T00:00:00.000+02:00", id="before-the-first-utc-instant"),
    pytest.param("9999-12-31T23:59:59.999-02:00", id="after-the-last-utc-instant"),
]


def client_error(operation: str, code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "synthetic failure"}}, operation
    )


READ_FAILURES = [
    pytest.param(ArchiveUnavailable(MANIFEST_URI), id="archive-unavailable"),
    pytest.param(TransientError("get_object", "SlowDown"), id="transient-error"),
    pytest.param(
        OperatorActionRequired("get_object", "AccessDenied"),
        id="operator-action-required",
    ),
    pytest.param(client_error("GetObject", "InternalError"), id="client-error"),
]
WRITE_FAILURES = [
    pytest.param(
        TransientError("put_item", "ProvisionedThroughputExceededException"),
        id="transient-error",
    ),
    pytest.param(
        OperatorActionRequired("put_item", "AccessDeniedException"),
        id="operator-action-required",
    ),
    pytest.param(client_error("PutItem", "InternalServerError"), id="client-error"),
]
OFFSET_STARTS = [
    pytest.param("2026-10-28T15:21:07.250Z", STARTED_MOMENT, id="zulu"),
    pytest.param("2026-10-28T15:21:07.250+00:00", STARTED_MOMENT, id="zero-offset"),
    pytest.param("2026-10-28T17:21:07.250+02:00", STARTED_MOMENT, id="east-offset"),
    pytest.param("2026-10-28T10:51:07.250-04:30", STARTED_MOMENT, id="west-offset"),
    pytest.param(
        "2026-10-28T15:21:07Z",
        datetime(2026, 10, 28, 15, 21, 7, tzinfo=UTC),
        id="without-a-fraction",
    ),
    pytest.param(
        "2026-10-28T15:21:07.250123Z",
        datetime(2026, 10, 28, 15, 21, 7, 250_123, tzinfo=UTC),
        id="microseconds",
    ),
    pytest.param(
        "2026-10-29T00:30:00.000+09:00",
        datetime(2026, 10, 28, 15, 30, tzinfo=UTC),
        id="offset-across-midnight",
    ),
]
STARTS_AT_OR_AFTER_THE_CLOCK = [
    pytest.param(
        "2026-10-28T15:45:00.000Z",
        datetime(2026, 10, 28, 15, 45, tzinfo=UTC),
        id="minutes-ahead",
    ),
    pytest.param(
        "2026-10-28T15:30:00.001Z",
        datetime(2026, 10, 28, 15, 30, 0, 1_000, tzinfo=UTC),
        id="one-millisecond-ahead",
    ),
    pytest.param("2026-10-28T15:30:00.000Z", NOW, id="exactly-at-the-clock"),
    pytest.param(
        "2026-10-28T17:45:00.000+02:00",
        datetime(2026, 10, 28, 15, 45, tzinfo=UTC),
        id="ahead-with-an-offset",
    ),
]
INVALID_STARTS = [
    pytest.param(None, id="null"),
    pytest.param(1761664867, id="epoch-number"),
    pytest.param(1761664867.25, id="epoch-fraction"),
    pytest.param(True, id="boolean"),
    pytest.param(["2026-10-28T15:21:07.250Z"], id="list"),
    pytest.param({"startedAt": STARTED_AT}, id="object"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("yesterday", id="words"),
    pytest.param("28/10/2026 15:21", id="not-iso-8601"),
    pytest.param("2026-13-45T25:61:61.000Z", id="fields-out-of-range"),
    pytest.param("2026-10-28T15:21:07.250", id="without-a-timezone"),
    pytest.param("2026-10-28T15:21:07", id="without-a-timezone-or-fraction"),
    pytest.param("2026-10-28", id="date-only"),
    pytest.param("2026-10-28T15:21:07.250+25:00", id="offset-out-of-range"),
    pytest.param("2026-10-28T15:21:07.250Z trailing", id="trailing-text"),
]


def with_offset(moment: datetime, offset_minutes: int) -> datetime:
    return moment.replace(tzinfo=timezone(timedelta(minutes=offset_minutes)))


AWARE_MOMENTS = st.builds(
    with_offset,
    st.datetimes(min_value=datetime(2001, 1, 1), max_value=datetime(2099, 12, 31)),
    st.integers(min_value=-14 * 60, max_value=14 * 60),
)


def summary_of(
    status: str, succeeded: int, failed: int, outcomes: Mapping[str, int]
) -> RunSummary:
    return RunSummary(
        scope=ScopeName.ALL.value,
        applied=True,
        status=status,
        succeeded=succeeded,
        failed=failed,
        outcomes=outcomes,
    )


def map_failed_summary() -> RunSummary:
    return replace(
        summary_of("mapFailed", 0, 0, {}), error=MAP_FAILURE, cause=MAP_FAILURE_CAUSE
    )


def record_of(
    summary: RunSummary,
    run_id: str = EXECUTION_ARN,
    table: TableRef = INVENTORY_REF,
    started_at: datetime = STARTED_MOMENT,
    finished_at: datetime = NOW,
) -> RunRecord:
    return RunRecord(run_id, RunKind.RECONCILE, table, started_at, finished_at, summary)


@dataclass(frozen=True, slots=True)
class RunLake:
    memory: InMemoryPorts
    plan: CrashPlan
    harness: SummaryHarness

    def summarize(self, event: Mapping[str, object]) -> RunSummaryResponse:
        return self.harness.summarize(event)

    def recorded(self, execution_arn: str = EXECUTION_ARN) -> RunRecord | None:
        return self.memory.state.find_run(execution_arn)

    def record_attempts(self) -> int:
        return self.plan.calls_to(PortCall.STATE_RECORD_RUN)

    def limited_to(self, maximum_file_bytes: int) -> RunLake:
        results = MapRunResults(self.harness.archive, maximum_file_bytes)
        handlers = ReconcileHandlers(self.harness.runtime, results=results)

        return replace(self, harness=replace(self.harness, handlers=handlers))


def new_lake(
    dry_run: bool = False,
    archive: RecordingArchive | None = None,
    plan: CrashPlan | None = None,
) -> RunLake:
    memory = new_memory_ports()
    recording = archive or RecordingArchive(DEFAULT_ARCHIVE_LOCATION)
    memory.archive = recording
    crash_plan = plan if plan is not None else CrashPlan()
    state = FaultInjectingStateStore(memory.state, crash_plan)
    ports = replace(memory.ports(), state=state)
    runtime = CrawlioRuntime(inventory_config(), ports, dry_run, CRAWLIO_VERSION)
    harness = SummaryHarness(recording, runtime, ReconcileHandlers(runtime))

    return RunLake(memory, crash_plan, harness)


def failing_state(failure: Exception) -> CrashPlan:
    point = FailurePoint(PortCall.STATE_RECORD_RUN, CrashTiming.BEFORE, failure)

    return CrashPlan(point)


@pytest.fixture
def lake() -> RunLake:
    return new_lake()


@pytest.fixture
def reconcile_log(caplog: pytest.LogCaptureFixture) -> ReconcileLog:
    return ReconcileLog(caplog)


@pytest.fixture
def installed_lake() -> Iterator[RunLake]:
    installed = new_lake()
    LAMBDA_RUNTIME.use(installed.harness.runtime)

    yield installed

    LAMBDA_RUNTIME.reset()


class TestRecordTheSummaryOfARun:
    def test_records_a_run_whose_items_all_succeeded(self, lake: RunLake) -> None:
        result = lake.harness.archive_run(
            succeeded=["registered", "registered", "dry_run"]
        )

        lake.summarize(summary_event(result))

        assert lake.recorded() == record_of(
            summary_of("succeeded", 3, 0, {"dry_run": 1, "registered": 2})
        )

    def test_records_a_run_where_items_failed_or_were_not_applied(
        self, lake: RunLake
    ) -> None:
        result = lake.harness.archive_run(["registered"], failed=1, pending=1)

        lake.summarize(summary_event(result))

        assert lake.recorded() == record_of(
            summary_of("itemsFailed", 1, 2, {"registered": 1})
        )

    def test_records_a_run_whose_map_failed_with_its_error_and_cause(
        self, lake: RunLake
    ) -> None:
        lake.summarize(summary_event(map_failure_result()))

        assert lake.recorded() == record_of(map_failed_summary())

    @pytest.mark.parametrize(
        "result",
        [
            pytest.param({"Error": MAP_FAILURE}, id="absent"),
            pytest.param(map_failure_result(Cause=""), id="empty"),
            pytest.param(map_failure_result(Cause="   "), id="blank"),
            pytest.param(map_failure_result(Cause=42), id="not-text"),
        ],
    )
    def test_records_no_cause_for_a_map_failure_without_one(
        self, lake: RunLake, result: dict[str, object]
    ) -> None:
        lake.summarize(summary_event(result))

        assert lake.recorded() == record_of(replace(map_failed_summary(), cause=None))

    @pytest.mark.parametrize("error", ["", "   "])
    def test_records_no_error_for_a_map_failure_with_a_blank_one(
        self, lake: RunLake, error: str
    ) -> None:
        lake.summarize(summary_event(map_failure_result(Error=error)))

        assert lake.recorded() == record_of(replace(map_failed_summary(), error=None))

    def test_records_the_error_and_cause_cut_like_the_response(
        self, lake: RunLake
    ) -> None:
        text = "x" * (MAXIMUM_MESSAGE_LENGTH * 3)

        response = lake.summarize(
            summary_event(map_failure_result(Error=text, Cause=text))
        )

        record = lake.recorded()
        assert record is not None
        assert record.summary.error == response["error"]
        assert record.summary.cause == response["cause"]
        assert len(str(record.summary.error)) == MAXIMUM_MESSAGE_LENGTH

    def test_copies_the_outcomes_of_the_items(self, lake: RunLake) -> None:
        result = lake.harness.archive_run(
            succeeded=["registered", "skipped", "skipped", "quarantined", "rejected"]
        )

        response = lake.summarize(summary_event(result))

        record = lake.recorded()
        assert record is not None
        assert dict(record.summary.outcomes) == response["outcomes"]
        assert dict(record.summary.outcomes) == {
            "quarantined": 1,
            "registered": 1,
            "rejected": 1,
            "skipped": 2,
        }

    @pytest.mark.parametrize("scope", list(ScopeName))
    def test_records_the_scope_of_the_request(
        self, lake: RunLake, scope: ScopeName
    ) -> None:
        event = summary_event(lake.harness.archive_run(), scope=scope.value)

        lake.summarize(event)

        assert lake.recorded() == record_of(
            replace(summary_of("succeeded", 0, 0, {}), scope=scope.value)
        )

    def test_records_the_table_under_its_lowercased_names(self, lake: RunLake) -> None:
        event = summary_event(
            lake.harness.archive_run(), database="Example_DB", table="Inventory"
        )

        lake.summarize(event)

        assert lake.recorded() == record_of(
            summary_of("succeeded", 0, 0, {}), table=TableRef(DATABASE, INVENTORY)
        )

    def test_records_a_table_that_is_not_configured(self, lake: RunLake) -> None:
        event = summary_event(lake.harness.archive_run(), table="orders")

        lake.summarize(event)

        assert lake.recorded() == record_of(
            summary_of("succeeded", 0, 0, {}), table=TableRef(DATABASE, "orders")
        )

    def test_records_the_run_under_the_execution_arn_as_received(
        self, lake: RunLake
    ) -> None:
        event = summary_event(
            lake.harness.archive_run(), executionArn=MIXED_CASE_EXECUTION_ARN
        )

        lake.summarize(event)

        assert lake.recorded(MIXED_CASE_EXECUTION_ARN) == record_of(
            summary_of("succeeded", 0, 0, {}), run_id=MIXED_CASE_EXECUTION_ARN
        )
        assert lake.recorded() is None

    def test_writes_one_record_per_summary(self, lake: RunLake) -> None:
        lake.summarize(summary_event(lake.harness.archive_run(["registered"])))

        assert lake.record_attempts() == 1

    def test_answers_the_same_response_without_echoing_the_start(
        self, lake: RunLake
    ) -> None:
        result = lake.harness.archive_run(["registered"])

        response = lake.summarize(summary_event(result))

        assert response == expected_summary("succeeded", 1, 0, {"registered": 1})
        assert "startedAt" not in response


class TestRecordADryRun:
    @pytest.mark.parametrize(
        ("apply", "runtime_dry_run", "applied"),
        [
            pytest.param(True, False, True, id="applied"),
            pytest.param(False, False, False, id="request-is-a-dry-run"),
            pytest.param(True, True, False, id="runtime-forces-a-dry-run"),
            pytest.param(False, True, False, id="both-dry-run"),
        ],
    )
    def test_records_a_run_as_applied_when_the_request_applies_and_the_runtime_allows_it(
        self, apply: bool, runtime_dry_run: bool, applied: bool
    ) -> None:
        dry_running = new_lake(dry_run=runtime_dry_run)
        result = dry_running.harness.archive_run(["dry_run"])

        dry_running.summarize(summary_event(result, apply=apply))

        assert dry_running.recorded() == record_of(
            replace(summary_of("succeeded", 1, 0, {"dry_run": 1}), applied=applied)
        )

    @pytest.mark.parametrize(
        ("apply", "runtime_dry_run", "applied"),
        [
            pytest.param(True, False, True, id="applied"),
            pytest.param(False, False, False, id="request-is-a-dry-run"),
            pytest.param(True, True, False, id="runtime-forces-a-dry-run"),
        ],
    )
    def test_records_a_failed_map_as_applied_the_same_way(
        self, apply: bool, runtime_dry_run: bool, applied: bool
    ) -> None:
        dry_running = new_lake(dry_run=runtime_dry_run)

        dry_running.summarize(summary_event(map_failure_result(), apply=apply))

        assert dry_running.recorded() == record_of(
            replace(map_failed_summary(), applied=applied)
        )


class TestRecordTheTimesOfARun:
    def test_finishes_the_run_at_the_time_of_the_clock(self, lake: RunLake) -> None:
        lake.summarize(summary_event(lake.harness.archive_run()))

        record = lake.recorded()
        assert record is not None
        assert record.finished_at == NOW

    def test_finishes_the_run_when_the_clock_moved_on(self, lake: RunLake) -> None:
        lake.memory.clock.advance(timedelta(minutes=7))

        lake.summarize(summary_event(lake.harness.archive_run()))

        record = lake.recorded()
        assert record is not None
        assert record.finished_at == NOW + timedelta(minutes=7)

    @pytest.mark.parametrize(("started_at", "moment"), STARTS_AT_OR_AFTER_THE_CLOCK)
    def test_finishes_a_run_at_its_start_when_the_clock_is_not_ahead_of_it(
        self, lake: RunLake, started_at: str, moment: datetime
    ) -> None:
        event = summary_event(lake.harness.archive_run(), startedAt=started_at)

        lake.summarize(event)

        record = lake.recorded()
        assert record is not None
        assert record.started_at == moment
        assert record.finished_at == moment

    @pytest.mark.parametrize(("started_at", "moment"), OFFSET_STARTS)
    def test_records_the_start_in_utc(
        self, lake: RunLake, started_at: str, moment: datetime
    ) -> None:
        event = summary_event(lake.harness.archive_run(), startedAt=started_at)

        lake.summarize(event)

        record = lake.recorded()
        assert record is not None
        assert record.started_at == moment
        assert record.started_at.utcoffset() == timedelta(0)

    @settings(max_examples=60, deadline=None)
    @given(moment=AWARE_MOMENTS)
    def test_records_any_start_as_the_same_instant_and_never_finishes_before_it(
        self, moment: datetime
    ) -> None:
        fresh = new_lake()
        started_at = moment.isoformat(timespec="microseconds")

        fresh.summarize(
            summary_event(fresh.harness.archive_run(), startedAt=started_at)
        )

        record = fresh.recorded()
        assert record is not None
        assert record.started_at == moment
        assert record.started_at.utcoffset() == timedelta(0)
        assert record.finished_at == max(NOW, moment)


class TestRecordARedrivenExecution:
    def test_overwrites_the_record_of_an_execution_it_summarizes_again(
        self, lake: RunLake
    ) -> None:
        lake.summarize(summary_event(map_failure_result()))
        result = lake.harness.archive_run(["registered"])

        lake.summarize(summary_event(result, startedAt=LATER_STARTED_AT))

        assert lake.recorded() == record_of(
            summary_of("succeeded", 1, 0, {"registered": 1}),
            started_at=LATER_STARTED_MOMENT,
        )
        assert lake.record_attempts() == 2

    def test_keeps_the_records_of_different_executions_apart(
        self, lake: RunLake
    ) -> None:
        result = lake.harness.archive_run(["registered"])

        lake.summarize(summary_event(map_failure_result()))
        lake.summarize(summary_event(result, executionArn=OTHER_EXECUTION_ARN))

        assert lake.recorded() == record_of(map_failed_summary())
        assert lake.recorded(OTHER_EXECUTION_ARN) == record_of(
            summary_of("succeeded", 1, 0, {"registered": 1}),
            run_id=OTHER_EXECUTION_ARN,
        )


class TestRecordNothingForARunThatCannotBeTallied:
    @pytest.mark.parametrize("failure", READ_FAILURES)
    @pytest.mark.parametrize("healthy_reads", [0, 1, 2])
    def test_passes_on_a_failure_of_the_archive_unchanged_and_records_nothing(
        self, failure: Exception, healthy_reads: int
    ) -> None:
        failing = new_lake(archive=FailingArchive(failure, healthy_reads))
        result = failing.harness.archive_run(["registered"], failed=1)

        with pytest.raises(type(failure)) as raised:
            failing.summarize(summary_event(result))

        assert raised.value is failure
        assert failing.recorded() is None
        assert failing.record_attempts() == 0

    def test_records_nothing_for_a_manifest_that_is_not_json(
        self, lake: RunLake
    ) -> None:
        result = lake.harness.archive_payload(b"not json")

        with pytest.raises(RunSummaryError):
            lake.summarize(summary_event(result))

        assert lake.recorded() is None
        assert lake.record_attempts() == 0

    def test_records_nothing_for_a_manifest_that_is_not_archived(
        self, lake: RunLake
    ) -> None:
        with pytest.raises(RunSummaryError, match="is not archived"):
            lake.summarize(summary_event(result_of(MISSING_KEY)))

        assert lake.recorded() is None
        assert lake.record_attempts() == 0

    def test_records_nothing_for_a_result_file_that_is_too_large(
        self, lake: RunLake
    ) -> None:
        result = lake.harness.archive_run(["registered"])

        with pytest.raises(ResultFileTooLarge):
            lake.limited_to(1).summarize(summary_event(result))

        assert lake.recorded() is None
        assert lake.record_attempts() == 0


class TestFailToRecordARun:
    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_passes_on_a_crash_of_the_state_store(self, timing: CrashTiming) -> None:
        crashing = new_lake(
            plan=CrashPlan(CrashPoint(PortCall.STATE_RECORD_RUN, timing))
        )
        result = crashing.harness.archive_run(["registered"])

        with pytest.raises(SimulatedCrash):
            crashing.summarize(summary_event(result))

    @pytest.mark.parametrize("failure", WRITE_FAILURES)
    def test_passes_on_a_failure_of_the_state_store_unchanged(
        self, failure: Exception
    ) -> None:
        failing = new_lake(plan=failing_state(failure))
        result = failing.harness.archive_run(["registered"])

        with pytest.raises(type(failure)) as raised:
            failing.summarize(summary_event(result))

        assert raised.value is failure
        assert failing.recorded() is None

    @pytest.mark.parametrize("failure", WRITE_FAILURES)
    def test_logs_nothing_for_a_run_it_could_not_record(
        self, reconcile_log: ReconcileLog, failure: Exception
    ) -> None:
        failing = new_lake(plan=failing_state(failure))
        result = failing.harness.archive_run(["registered"])

        with pytest.raises(type(failure)):
            failing.summarize(summary_event(result))

        assert reconcile_log.records(SUMMARIZED_MESSAGE) == []

    def test_records_the_run_when_the_summary_is_retried(self) -> None:
        failure = TransientError("put_item", "ProvisionedThroughputExceededException")
        retrying = new_lake(plan=failing_state(failure))
        result = retrying.harness.archive_run(["registered"])
        event = summary_event(result)

        with pytest.raises(TransientError):
            retrying.summarize(event)

        response = retrying.summarize(event)

        assert response == expected_summary("succeeded", 1, 0, {"registered": 1})
        assert retrying.recorded() == record_of(
            summary_of("succeeded", 1, 0, {"registered": 1})
        )
        assert retrying.record_attempts() == 2


class TestRejectAnInvalidStart:
    def test_rejects_an_event_without_a_start(self, lake: RunLake) -> None:
        event = without(summary_event(lake.harness.archive_run()), "startedAt")

        with pytest.raises(ReconcileInputError, match="startedAt"):
            lake.summarize(event)

        assert lake.recorded() is None
        assert lake.record_attempts() == 0

    @pytest.mark.parametrize("value", INVALID_STARTS)
    def test_rejects_a_start_that_is_not_an_iso_8601_time_with_a_timezone(
        self, lake: RunLake, value: object
    ) -> None:
        event = summary_event(lake.harness.archive_run(), startedAt=value)

        with pytest.raises(ReconcileInputError, match="startedAt"):
            lake.summarize(event)

        assert lake.recorded() is None
        assert lake.record_attempts() == 0

    @pytest.mark.parametrize("value", OVERFLOWING_STARTS)
    def test_rejects_a_start_that_cannot_be_expressed_in_utc(
        self, lake: RunLake, value: str
    ) -> None:
        event = summary_event(lake.harness.archive_run(), startedAt=value)

        with pytest.raises(ReconcileInputError, match="startedAt"):
            lake.summarize(event)

        assert lake.recorded() is None

    def test_bounds_the_message_for_a_start_with_a_huge_value(
        self, lake: RunLake
    ) -> None:
        event = summary_event(lake.harness.archive_run(), startedAt="x" * 5_000)

        with pytest.raises(ReconcileInputError) as raised:
            lake.summarize(event)

        assert "startedAt" in str(raised.value)
        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @pytest.mark.parametrize("value", [None, "yesterday", "2026-10-28T15:21:07.250"])
    def test_reads_nothing_from_the_archive_for_an_invalid_start(
        self, lake: RunLake, value: object
    ) -> None:
        event = summary_event(lake.harness.archive_run(["registered"]), startedAt=value)

        with pytest.raises(ReconcileInputError):
            lake.summarize(event)

        assert lake.harness.reads_nothing()


class TestRecordARunThroughTheLambdaFunction:
    def test_records_the_run_with_the_installed_runtime(
        self, installed_lake: RunLake
    ) -> None:
        result = installed_lake.harness.archive_run(["registered"])

        summarize_run(summary_event(result), FakeLambdaContext())

        assert installed_lake.recorded() == record_of(
            summary_of("succeeded", 1, 0, {"registered": 1})
        )

    def test_rejects_an_event_without_a_start_and_records_nothing(
        self, installed_lake: RunLake
    ) -> None:
        event = without(
            summary_event(installed_lake.harness.archive_run()), "startedAt"
        )

        with pytest.raises(ReconcileInputError, match="startedAt"):
            summarize_run(event, FakeLambdaContext())

        assert installed_lake.recorded() is None
