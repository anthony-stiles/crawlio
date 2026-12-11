from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.handlers.bounded_error import CUT_MARKER, MAXIMUM_MESSAGE_LENGTH
from crawlio.handlers.reconcile import ReconcileHandlers, ReconcileInputError
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.state_store import StateStore
from hypothesis import example, given
from hypothesis import strategies as st
from moto import mock_aws
from mypy_boto3_dynamodb.service_resource import Table

from ..adapters.aws.conftest import REGION
from ..adapters.aws.test_dynamo_state_store import create_state_table, raw_item
from .runtime_fixtures import CRAWLIO_VERSION, NOW, inventory_config, new_memory_ports
from .test_summarize_run import (
    EXECUTION_ARN,
    STARTED_AT,
    expected_summary,
    json_bytes,
    map_failure_result,
    summary_event,
)
from .test_summarize_run_record import (
    map_failed_summary,
    new_lake,
    record_of,
    summary_of,
)

INVALID_STARTS = [
    pytest.param(f" {STARTED_AT}", id="leading-space"),
    pytest.param(f"{STARTED_AT}\n", id="trailing-newline"),
    pytest.param("2026-02-29T15:21:07.250Z", id="non-leap-year"),
    pytest.param("2028-04-31T15:21:07.250Z", id="day-overflow"),
    pytest.param("2026-10-28T15:21:60.250Z", id="second-overflow"),
    pytest.param("2026-10-28T15:21:07.250+01:60", id="offset-minute-overflow"),
    pytest.param("2026-10-28X15:21:07.250Z", id="non-iso-separator"),
    pytest.param("2026-10-28T15:21:07.\u0662\u0665\u0660Z", id="non-ascii-fraction"),
    pytest.param(f"{STARTED_AT}{' ' * 16_384}", id="long-trailing-whitespace"),
]
FRACTION_DIGITS = st.text(alphabet="0123456789", min_size=1, max_size=6)
ARN_PREFIX = EXECUTION_ARN.rsplit(":", 2)[0]
LONG_EXECUTION_ARN = f"{ARN_PREFIX}:{'S' * 80}:{'r' * 80}"
UNICODE_EXECUTION_ARN = f"{ARN_PREFIX}:Example_State:Run-\u00e9_1"
LARGE_COUNT = (1 << 53) + 1
DRY_RUN_CASES = [
    pytest.param(True, False, False, id="apply"),
    pytest.param(False, False, True, id="request-dry-run"),
    pytest.param(True, True, True, id="forced-dry-run"),
    pytest.param(False, True, True, id="both-dry-run"),
]


@pytest.fixture
def dynamo_table() -> Iterator[Table]:
    with mock_aws():
        yield create_state_table(boto3.resource("dynamodb", region_name=REGION))


@pytest.fixture(params=["memory", "dynamo"])
def state_store(request: pytest.FixtureRequest) -> Iterator[StateStore]:
    if request.param == "memory":
        yield InMemoryStateStore()
    else:
        with mock_aws():
            table = create_state_table(boto3.resource("dynamodb", region_name=REGION))
            yield DynamoStateStore(table)


def handlers_with(state: StateStore) -> ReconcileHandlers:
    ports = replace(new_memory_ports().ports(), state=state)
    runtime = CrawlioRuntime(inventory_config(), ports, False, CRAWLIO_VERSION)

    return ReconcileHandlers(runtime)


class TestRunIdentity:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            pytest.param("database", "example.db", id="database"),
            pytest.param("table", "inventory.rates", id="table"),
        ],
    )
    def test_rejects_an_invalid_table_reference_before_reading_or_recording(
        self, field: str, value: str
    ) -> None:
        lake = new_lake()
        event = summary_event(
            lake.harness.archive_run(["registered"]), **{field: value}
        )

        with pytest.raises(ReconcileInputError, match=field):
            lake.summarize(event)

        assert lake.harness.reads_nothing()
        assert lake.record_attempts() == 0
        assert lake.recorded() is None

    @pytest.mark.parametrize(
        "execution_arn",
        [
            pytest.param(LONG_EXECUTION_ARN, id="long-components"),
            pytest.param(UNICODE_EXECUTION_ARN, id="unicode-and-punctuation"),
        ],
    )
    def test_preserves_the_execution_arn_as_a_dynamo_run_id(
        self, dynamo_table: Table, execution_arn: str
    ) -> None:
        state = DynamoStateStore(dynamo_table)
        event = summary_event(map_failure_result(), executionArn=execution_arn)

        response = handlers_with(state).summarize_run(event)

        assert response["executionArn"] == execution_arn
        assert state.find_run(execution_arn) == record_of(
            map_failed_summary(), run_id=execution_arn
        )


class TestStartedAt:
    @pytest.mark.parametrize("value", INVALID_STARTS)
    def test_rejects_malformed_timestamps_without_reading_or_recording(
        self, value: str
    ) -> None:
        lake = new_lake()
        event = summary_event(lake.harness.archive_run(["registered"]), startedAt=value)

        with pytest.raises(ReconcileInputError, match="startedAt") as rejected:
            lake.summarize(event)

        assert len(str(rejected.value)) <= MAXIMUM_MESSAGE_LENGTH
        assert lake.harness.reads_nothing()
        assert lake.record_attempts() == 0

    @given(digits=FRACTION_DIGITS)
    @example(digits="1")
    @example(digits="01")
    @example(digits="001")
    @example(digits="0001")
    @example(digits="00001")
    @example(digits="000001")
    def test_preserves_fractions_representable_in_microseconds(
        self, digits: str
    ) -> None:
        lake = new_lake()
        text = f"2028-02-29T15:21:07.{digits}+00:00"
        started = datetime(
            2028, 2, 29, 15, 21, 7, int(digits.ljust(6, "0")), tzinfo=UTC
        )

        lake.summarize(summary_event(map_failure_result(), startedAt=text))

        assert lake.recorded() == record_of(
            map_failed_summary(), started_at=started, finished_at=started
        )

    @pytest.mark.parametrize("clock_delta", [-1, 0, 1])
    def test_clamps_the_finish_at_the_microsecond_boundary(
        self, clock_delta: int
    ) -> None:
        lake = new_lake()
        starting = NOW.replace(microsecond=123_456)
        clock_time = starting + timedelta(microseconds=clock_delta)
        lake.memory.clock.set(clock_time)

        lake.summarize(
            summary_event(map_failure_result(), startedAt=starting.isoformat())
        )

        assert lake.recorded() == record_of(
            map_failed_summary(),
            started_at=starting,
            finished_at=max(starting, clock_time),
        )


class TestStoredSummary:
    @pytest.mark.parametrize("record_field", ["error", "cause"])
    def test_records_no_text_for_whitespace_only_even_if_s1_truncates_it(
        self, record_field: str
    ) -> None:
        lake = new_lake()
        blank = "\u2003" * (MAXIMUM_MESSAGE_LENGTH + 1)
        result = map_failure_result(**{record_field.capitalize(): blank})
        summary = map_failed_summary()
        expected = (
            replace(summary, error=None)
            if record_field == "error"
            else replace(summary, cause=None)
        )

        response = lake.summarize(summary_event(result))

        shortened = blank[: MAXIMUM_MESSAGE_LENGTH - len(CUT_MARKER)] + CUT_MARKER
        assert response.get(record_field) == shortened
        assert lake.recorded() == record_of(expected)

    def test_round_trips_unusual_outcome_names_and_exact_large_integers(
        self, state_store: StateStore
    ) -> None:
        outcomes = {"size": 1, "0": 2, ":a.b#c": LARGE_COUNT, "\u03bb": 4}
        record = record_of(summary_of("itemsFailed", LARGE_COUNT + 7, 1, outcomes))

        state_store.record_run(record)
        found = state_store.find_run(record.run_id)

        assert found == record
        assert found is not None
        summary = found.summary
        assert all(
            type(count) is int
            for count in (summary.succeeded, summary.failed, *summary.outcomes.values())
        )

    def test_dynamo_stores_no_nulls_and_an_empty_outcomes_map_for_a_failed_map(
        self, dynamo_table: Table
    ) -> None:
        state = DynamoStateStore(dynamo_table)
        event = summary_event({"Error": ""})

        handlers_with(state).summarize_run(event)
        item = raw_item(dynamo_table, f"RUN#{EXECUTION_ARN}", "SUMMARY")

        assert item["summary"] == {
            "scope": "all",
            "applied": True,
            "status": "mapFailed",
            "succeeded": 0,
            "failed": 0,
            "outcomes": {},
        }
        assert state.find_run(EXECUTION_ARN) == record_of(
            summary_of("mapFailed", 0, 0, {})
        )

    def test_round_trips_the_first_year_without_losing_iso_padding(
        self, dynamo_table: Table
    ) -> None:
        state = DynamoStateStore(dynamo_table)
        started_text = "0001-01-02T03:04:05.123456Z"
        started = datetime(1, 1, 2, 3, 4, 5, 123_456, tzinfo=UTC)

        handlers_with(state).summarize_run(
            summary_event(map_failure_result(), startedAt=started_text)
        )

        item = raw_item(dynamo_table, f"RUN#{EXECUTION_ARN}", "SUMMARY")
        assert item["startedAt"] == started_text
        assert state.find_run(EXECUTION_ARN) == record_of(
            map_failed_summary(), started_at=started
        )


class TestRunRetry:
    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_retry_replaces_any_first_attempt_with_a_fresh_tally(
        self, timing: CrashTiming
    ) -> None:
        plan = CrashPlan(CrashPoint(PortCall.STATE_RECORD_RUN, timing))
        lake = new_lake(plan=plan)
        event = summary_event(lake.harness.archive_run(["registered"]))

        with pytest.raises(SimulatedCrash):
            lake.summarize(event)

        first_record = record_of(summary_of("succeeded", 1, 0, {"registered": 1}))
        assert lake.recorded() == (
            first_record if timing is CrashTiming.AFTER else None
        )
        updated_result = lake.harness.archive_run(["skipped", "skipped"], failed=1)
        assert event["result"] == updated_result
        lake.memory.clock.advance(timedelta(seconds=1))

        response = lake.summarize(event)

        outcomes = {"skipped": 2}
        assert response == expected_summary("itemsFailed", 2, 1, outcomes)
        assert lake.recorded() == record_of(
            summary_of("itemsFailed", 2, 1, outcomes),
            finished_at=lake.memory.clock.now(),
        )
        assert lake.record_attempts() == 2


class TestS1ResponseBytes:
    @pytest.mark.parametrize(("apply", "forced", "dry_run"), DRY_RUN_CASES)
    def test_serializes_a_tally_exactly_as_s1(
        self, apply: bool, forced: bool, dry_run: bool
    ) -> None:
        lake = new_lake(dry_run=forced)
        result = lake.harness.archive_run(["odd.name:#\u03bb", "registered"], failed=1)
        expected = expected_summary(
            "itemsFailed",
            2,
            1,
            {"registered": 1, "unreadable": 1},
            apply=apply,
            dryRun=dry_run,
        )

        response = lake.summarize(summary_event(result, apply=apply))

        assert json_bytes(response) == json_bytes(expected)
        record = lake.recorded()
        assert record is not None
        assert record.summary.applied is (not dry_run)
        assert record.summary.outcomes == {"registered": 1, "unreadable": 1}

    def test_serializes_a_failed_map_with_no_cause_exactly_as_s1(self) -> None:
        lake = new_lake()
        expected = expected_summary(
            "mapFailed", 0, 0, {}, error="States.Timeout", cause=""
        )

        response = lake.summarize(summary_event({"Error": "States.Timeout"}))

        assert json_bytes(response) == json_bytes(expected)
