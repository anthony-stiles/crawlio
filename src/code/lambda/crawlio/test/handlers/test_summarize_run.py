import json
import logging
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.domain.layout import S3_SCHEME, S3Location
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION
from crawlio.handlers.reconcile import (
    ReconcileHandlers,
    ReconcileInputError,
    RunSummaryResponse,
    ScopeName,
    summarize_run,
)
from crawlio.handlers.run_summary import RunSummaryError
from crawlio.handlers.runtime import CrawlioRuntime
from hypothesis import given, settings
from hypothesis import strategies as st

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BUCKET,
    DATABASE,
    INVENTORY,
    inventory_config,
    new_memory_ports,
)

RECONCILE_LOGGER = "crawlio.handlers.reconcile"
SUMMARIZED_MESSAGE = "reconcile run summarized"
EXECUTION_ARN = "arn:aws:states:us-east-1:123456789012:execution:reconcile-table:run-1"
MAP_RUN_ARN = "arn:aws:states:us-east-1:123456789012:mapRun:reconcile-table/run-1:map-1"
MAP_FAILURE = "States.ExceedToleratedFailureThreshold"
MAP_FAILURE_CAUSE = "Failed items exceeded the tolerated threshold"
RUN_PREFIX = "reconcile/results/run-1/"
MISSING_KEY = f"{DEFAULT_ARCHIVE_LOCATION.prefix}{RUN_PREFIX}missing.json"
OTHER_BUCKET = "example-elsewhere"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
PENDING = "PENDING"
OUTCOME_NAMES = ["registered", "dry_run", "skipped", "quarantined", "rejected"]
NOT_MAPPING_EVENTS = ["[]", "null", '"inventory"', "42"]
STARTED_AT = "2026-10-28T15:21:07.250Z"
REQUIRED_FIELDS = [
    "database",
    "table",
    "apply",
    "scope",
    "executionArn",
    "startedAt",
    "result",
]
TEXT_FIELDS = ["database", "table", "executionArn", "startedAt"]
FIRST_INVOCATION_MILLISECONDS = 90_000
SECOND_INVOCATION_MILLISECONDS = 45_000


def json_bytes(document: object) -> bytes:
    return json.dumps(document).encode()


def key_of(uri: str) -> str:
    return uri.removeprefix(S3_SCHEME).partition("/")[2]


def apply_response(outcome: str) -> dict[str, object]:
    return {"action": "register", "outcome": outcome, "dryRun": False}


def succeeded_entry(outcome: str) -> dict[str, object]:
    output = {
        "ExecutedVersion": "$LATEST",
        "Payload": apply_response(outcome),
        "StatusCode": 200,
    }

    return {
        "ExecutionArn": EXECUTION_ARN,
        "Name": "item-1",
        "Status": SUCCEEDED,
        "Output": json.dumps(output),
    }


def failed_entry() -> dict[str, object]:
    return {
        "ExecutionArn": EXECUTION_ARN,
        "Name": "item-2",
        "Status": FAILED,
        "Error": "Lambda.Unknown",
        "Cause": "the item could not be applied",
    }


def pending_entry() -> dict[str, object]:
    return {"Name": "item-3", "Status": PENDING, "Input": "{}"}


def result_of(manifest_key: str, bucket: str = BUCKET) -> dict[str, object]:
    return {
        "MapRunArn": MAP_RUN_ARN,
        "ResultWriterDetails": {"Bucket": bucket, "Key": manifest_key},
    }


def map_failure_result(**overrides: object) -> dict[str, object]:
    return {"Error": MAP_FAILURE, "Cause": MAP_FAILURE_CAUSE, **overrides}


def summary_event(result: object, **overrides: object) -> dict[str, object]:
    return {
        "database": DATABASE,
        "table": INVENTORY,
        "apply": True,
        "scope": ScopeName.ALL.value,
        "executionArn": EXECUTION_ARN,
        "startedAt": STARTED_AT,
        "result": result,
        **overrides,
    }


def without(event: Mapping[str, object], field: str) -> dict[str, object]:
    return {name: value for name, value in event.items() if name != field}


def details_of(result: Mapping[str, object]) -> dict[str, object]:
    details = result["ResultWriterDetails"]
    assert isinstance(details, dict)

    return details


def result_key(result: Mapping[str, object]) -> str:
    key = details_of(result)["Key"]
    assert isinstance(key, str)

    return key


def uri_pattern(key: str, bucket: str = BUCKET) -> str:
    return re.escape(f"{S3_SCHEME}{bucket}/{key}")


def expected_summary(
    status: str,
    succeeded: int,
    failed: int,
    outcomes: Mapping[str, int],
    **overrides: object,
) -> dict[str, object]:
    return {
        "database": DATABASE,
        "table": INVENTORY,
        "apply": True,
        "scope": ScopeName.ALL.value,
        "executionArn": EXECUTION_ARN,
        "dryRun": False,
        "status": status,
        "succeeded": succeeded,
        "failed": failed,
        "outcomes": dict(outcomes),
        **overrides,
    }


def extra_of(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


class RecordingArchive(InMemoryArchive):
    def __init__(self, location: S3Location) -> None:
        super().__init__(location)
        self.reads: list[str] = []

    def get(self, uri: str) -> bytes:
        self.reads.append(uri)

        return super().get(uri)


@dataclass(frozen=True, slots=True)
class SummaryHarness:
    archive: RecordingArchive
    runtime: CrawlioRuntime
    handlers: ReconcileHandlers

    def summarize(self, event: Mapping[str, object]) -> RunSummaryResponse:
        return self.handlers.summarize_run(event)

    def put(self, name: str, payload: bytes) -> str:
        return key_of(self.archive.put(name, payload))

    def put_result_file(
        self, status: str, entries: Sequence[object]
    ) -> dict[str, object]:
        payload = json_bytes(list(entries))
        key = self.put(f"{RUN_PREFIX}{status}_0.json", payload)

        return {"Key": key, "Size": len(payload)}

    def archive_manifest(self, document: object) -> dict[str, object]:
        return result_of(self.put(f"{RUN_PREFIX}manifest.json", json_bytes(document)))

    def archive_run(
        self, succeeded: Sequence[str] = (), failed: int = 0, pending: int = 0
    ) -> dict[str, object]:
        entries_by_status = {
            SUCCEEDED: [succeeded_entry(outcome) for outcome in succeeded],
            FAILED: [failed_entry()] * failed,
            PENDING: [pending_entry()] * pending,
        }
        listings = {
            status: [self.put_result_file(status, entries)]
            for status, entries in entries_by_status.items()
            if entries
        }

        return self.archive_manifest(
            {
                "DestinationBucket": BUCKET,
                "MapRunArn": MAP_RUN_ARN,
                "ResultFiles": listings,
            }
        )

    def archive_payload(self, payload: bytes) -> dict[str, object]:
        return result_of(self.put(f"{RUN_PREFIX}manifest.json", payload))

    def reads_nothing(self) -> bool:
        return self.archive.reads == []


class ReconcileLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
        self._caplog = caplog

    def records(self, message: str) -> list[logging.LogRecord]:
        return [
            record
            for record in self._caplog.records
            if record.name == RECONCILE_LOGGER and record.getMessage() == message
        ]

    def single(self, message: str) -> logging.LogRecord:
        [record] = self.records(message)

        return record


class InvocationSpy:
    def __init__(self, runtime: CrawlioRuntime) -> None:
        self._delegate = runtime.start_invocation
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1
        self._delegate()


def new_harness(dry_run: bool = False) -> SummaryHarness:
    memory = new_memory_ports()
    archive = RecordingArchive(DEFAULT_ARCHIVE_LOCATION)
    memory.archive = archive
    runtime = memory.runtime(inventory_config(), dry_run)

    return SummaryHarness(archive, runtime, ReconcileHandlers(runtime))


@pytest.fixture
def harness() -> SummaryHarness:
    return new_harness()


@pytest.fixture
def reconcile_log(caplog: pytest.LogCaptureFixture) -> ReconcileLog:
    return ReconcileLog(caplog)


@pytest.fixture
def invocation_spy(
    harness: SummaryHarness, monkeypatch: pytest.MonkeyPatch
) -> InvocationSpy:
    spy = InvocationSpy(harness.runtime)
    monkeypatch.setattr(harness.runtime, "start_invocation", spy)

    return spy


@pytest.fixture
def installed(harness: SummaryHarness) -> Iterator[SummaryHarness]:
    LAMBDA_RUNTIME.use(harness.runtime)

    yield harness

    LAMBDA_RUNTIME.reset()


class TestSummarizeCompletedRun:
    def test_summarizes_a_run_whose_items_all_succeeded(
        self, harness: SummaryHarness
    ) -> None:
        result = harness.archive_run(succeeded=["registered", "registered", "dry_run"])

        response = harness.summarize(summary_event(result))

        assert response == expected_summary(
            "succeeded", 3, 0, {"dry_run": 1, "registered": 2}
        )

    def test_summarizes_a_run_without_items_as_succeeded(
        self, harness: SummaryHarness
    ) -> None:
        response = harness.summarize(summary_event(harness.archive_run()))

        assert response == expected_summary("succeeded", 0, 0, {})

    def test_sorts_the_outcomes_by_name(self, harness: SummaryHarness) -> None:
        result = harness.archive_run(succeeded=["skipped", "registered", "dry_run"])

        response = harness.summarize(summary_event(result))

        assert list(response["outcomes"]) == ["dry_run", "registered", "skipped"]

    def test_does_not_fail_a_run_for_quarantined_rejected_or_conflicted_items(
        self, harness: SummaryHarness
    ) -> None:
        result = harness.archive_run(
            succeeded=["quarantined", "rejected", "conflicted"]
        )

        response = harness.summarize(summary_event(result))

        assert response == expected_summary(
            "succeeded", 3, 0, {"conflicted": 1, "quarantined": 1, "rejected": 1}
        )

    @pytest.mark.parametrize(
        ("failed", "pending"), [(1, 0), (0, 1), (2, 0), (0, 3), (2, 3)]
    )
    def test_answers_items_failed_when_an_item_failed_or_was_not_applied(
        self, harness: SummaryHarness, failed: int, pending: int
    ) -> None:
        result = harness.archive_run(["registered"], failed=failed, pending=pending)

        response = harness.summarize(summary_event(result))

        assert response == expected_summary(
            "itemsFailed", 1, failed + pending, {"registered": 1}
        )

    def test_answers_items_failed_for_a_run_where_nothing_succeeded(
        self, harness: SummaryHarness
    ) -> None:
        result = harness.archive_run(failed=1, pending=1)

        response = harness.summarize(summary_event(result))

        assert response == expected_summary("itemsFailed", 0, 2, {})

    def test_answers_with_a_document_that_survives_a_json_round_trip(
        self, harness: SummaryHarness
    ) -> None:
        response = harness.summarize(
            summary_event(harness.archive_run(["registered"], failed=1))
        )

        assert json.loads(json.dumps(response)) == response

    @pytest.mark.parametrize("apply", [True, False])
    @pytest.mark.parametrize("scope", [ScopeName.RECENT.value, ScopeName.ALL.value])
    def test_echoes_the_apply_flag_the_scope_and_the_execution(
        self, harness: SummaryHarness, apply: bool, scope: str
    ) -> None:
        event = summary_event(harness.archive_run(), apply=apply, scope=scope)

        response = harness.summarize(event)

        assert response["apply"] is apply
        assert response["scope"] == scope
        assert response["executionArn"] == EXECUTION_ARN

    def test_reads_the_manifest_named_by_the_result_writer_details(
        self, harness: SummaryHarness
    ) -> None:
        result = harness.archive_run(["registered"])
        manifest_key = result_key(result)

        harness.summarize(summary_event(result))

        assert harness.archive.reads[0] == f"{S3_SCHEME}{BUCKET}/{manifest_key}"

    def test_ignores_the_keys_it_does_not_read(self, harness: SummaryHarness) -> None:
        result = harness.archive_run(["registered"])
        details = {**details_of(result), "Etag": "etag-1"}
        event = summary_event(
            {**result, "ResultWriterDetails": details, "Extra": 1}, unrelated=[1]
        )

        response = harness.summarize(event)

        assert response == expected_summary("succeeded", 1, 0, {"registered": 1})

    def test_summarizes_a_table_that_is_not_configured(
        self, harness: SummaryHarness
    ) -> None:
        event = summary_event(harness.archive_run(), table="orders")

        response = harness.summarize(event)

        assert response == expected_summary("succeeded", 0, 0, {}, table="orders")

    def test_lowercases_the_database_and_table_names(
        self, harness: SummaryHarness
    ) -> None:
        event = summary_event(
            harness.archive_run(), database="Example_DB", table="Rates"
        )

        response = harness.summarize(event)

        assert response["database"] == "example_db"
        assert response["table"] == "rates"

    @settings(max_examples=25, deadline=None)
    @given(
        outcomes=st.lists(st.sampled_from(OUTCOME_NAMES), max_size=8),
        failed=st.integers(min_value=0, max_value=3),
        pending=st.integers(min_value=0, max_value=3),
    )
    def test_fails_a_run_exactly_when_an_item_failed_or_was_not_applied(
        self, outcomes: list[str], failed: int, pending: int
    ) -> None:
        harness = new_harness()
        result = harness.archive_run(outcomes, failed=failed, pending=pending)

        response = harness.summarize(summary_event(result))

        assert response["succeeded"] == len(outcomes)
        assert response["failed"] == failed + pending
        assert response["outcomes"] == dict(Counter(outcomes))
        assert (response["status"] == "itemsFailed") is (failed + pending > 0)


class TestSummarizeDryRun:
    @pytest.mark.parametrize(
        ("runtime_is_dry_running", "apply", "is_dry_run"),
        [
            (False, True, False),
            (False, False, True),
            (True, True, True),
            (True, False, True),
        ],
    )
    def test_reports_a_dry_run_unless_the_request_applies_and_the_runtime_allows_it(
        self, runtime_is_dry_running: bool, apply: bool, is_dry_run: bool
    ) -> None:
        harness = new_harness(dry_run=runtime_is_dry_running)
        event = summary_event(harness.archive_run(["dry_run"]), apply=apply)

        response = harness.summarize(event)

        assert response["dryRun"] is is_dry_run
        assert response["apply"] is apply

    @pytest.mark.parametrize(
        ("runtime_is_dry_running", "apply", "is_dry_run"),
        [(False, True, False), (False, False, True), (True, True, True)],
    )
    def test_reports_the_dry_run_of_a_failed_map_the_same_way(
        self, runtime_is_dry_running: bool, apply: bool, is_dry_run: bool
    ) -> None:
        harness = new_harness(dry_run=runtime_is_dry_running)

        response = harness.summarize(summary_event(map_failure_result(), apply=apply))

        assert response["dryRun"] is is_dry_run


class TestSummarizeFailedMap:
    def test_answers_map_failed_with_the_error_and_the_cause(
        self, harness: SummaryHarness
    ) -> None:
        response = harness.summarize(summary_event(map_failure_result()))

        assert response == expected_summary(
            "mapFailed",
            0,
            0,
            {},
            error=MAP_FAILURE,
            cause=MAP_FAILURE_CAUSE,
        )

    def test_answers_an_empty_cause_when_the_error_has_none(
        self, harness: SummaryHarness
    ) -> None:
        response = harness.summarize(summary_event({"Error": MAP_FAILURE}))

        assert response["cause"] == ""
        assert response["error"] == MAP_FAILURE

    @pytest.mark.parametrize("cause", [None, 42, {"detail": "text"}, ["text"], True])
    def test_answers_an_empty_cause_when_the_cause_is_not_text(
        self, harness: SummaryHarness, cause: object
    ) -> None:
        response = harness.summarize(summary_event(map_failure_result(Cause=cause)))

        assert response["cause"] == ""

    def test_reads_nothing_from_the_archive(self, harness: SummaryHarness) -> None:
        harness.summarize(summary_event(map_failure_result()))

        assert harness.reads_nothing()

    def test_prefers_the_result_writer_details_over_an_error(
        self, harness: SummaryHarness
    ) -> None:
        result = {**harness.archive_run(["registered"]), "Error": MAP_FAILURE}

        response = harness.summarize(summary_event(result))

        assert response == expected_summary("succeeded", 1, 0, {"registered": 1})


class TestSummarizeValidation:
    @pytest.mark.parametrize("field", REQUIRED_FIELDS)
    def test_rejects_an_event_missing_a_field(
        self, harness: SummaryHarness, field: str
    ) -> None:
        event = without(summary_event(harness.archive_run()), field)

        with pytest.raises(ReconcileInputError, match=field):
            harness.summarize(event)

    @pytest.mark.parametrize("field", TEXT_FIELDS)
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(None, id="null"),
            pytest.param(42, id="number"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="blank"),
            pytest.param(["inventory"], id="list"),
        ],
    )
    def test_rejects_a_text_field_that_is_not_a_non_blank_string(
        self, harness: SummaryHarness, field: str, value: object
    ) -> None:
        event = summary_event(harness.archive_run(), **{field: value})

        with pytest.raises(ReconcileInputError, match=field):
            harness.summarize(event)

    @pytest.mark.parametrize("value", ["true", "false", 1, 0, None, ""])
    def test_rejects_an_apply_flag_that_is_not_a_boolean(
        self, harness: SummaryHarness, value: object
    ) -> None:
        event = summary_event(harness.archive_run(), apply=value)

        with pytest.raises(ReconcileInputError, match="apply"):
            harness.summarize(event)

    @pytest.mark.parametrize("value", ["everything", "", "recently", None, 1, True])
    def test_rejects_a_scope_that_is_not_a_known_scope(
        self, harness: SummaryHarness, value: object
    ) -> None:
        event = summary_event(harness.archive_run(), scope=value)

        with pytest.raises(ReconcileInputError, match="scope"):
            harness.summarize(event)

    @pytest.mark.parametrize(
        "result",
        [
            pytest.param(None, id="null"),
            pytest.param("manifest.json", id="string"),
            pytest.param(42, id="number"),
            pytest.param([], id="list"),
            pytest.param(True, id="boolean"),
        ],
    )
    def test_rejects_a_result_that_is_not_an_object(
        self, harness: SummaryHarness, result: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match="result"):
            harness.summarize(summary_event(result))

    @pytest.mark.parametrize(
        "result",
        [
            pytest.param({}, id="empty"),
            pytest.param({"MapRunArn": MAP_RUN_ARN}, id="only-the-map-run"),
            pytest.param({"Error": 42}, id="numeric-error"),
            pytest.param({"Error": None}, id="null-error"),
            pytest.param({"Error": ["text"]}, id="list-error"),
            pytest.param({"Cause": MAP_FAILURE_CAUSE}, id="only-a-cause"),
            pytest.param({"ResultWriterDetails": None}, id="null-details"),
        ],
    )
    def test_rejects_a_result_that_names_neither_details_nor_an_error(
        self, harness: SummaryHarness, result: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match=r"(?i)result"):
            harness.summarize(summary_event(result))

    @pytest.mark.parametrize("details", ["manifest.json", 42, [], ["Bucket", "Key"]])
    def test_rejects_result_writer_details_that_are_not_an_object(
        self, harness: SummaryHarness, details: object
    ) -> None:
        event = summary_event({"ResultWriterDetails": details})

        with pytest.raises(ReconcileInputError, match="ResultWriterDetails"):
            harness.summarize(event)

    @pytest.mark.parametrize("field", ["Bucket", "Key"])
    def test_rejects_result_writer_details_missing_a_field(
        self, harness: SummaryHarness, field: str
    ) -> None:
        details = without(details_of(result_of("manifest.json")), field)
        event = summary_event({"ResultWriterDetails": details})

        with pytest.raises(ReconcileInputError, match=field):
            harness.summarize(event)

    @pytest.mark.parametrize("field", ["Bucket", "Key"])
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(None, id="null"),
            pytest.param(42, id="number"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="blank"),
            pytest.param(["manifest.json"], id="list"),
        ],
    )
    def test_rejects_result_writer_details_with_a_field_that_is_not_a_non_blank_string(
        self, harness: SummaryHarness, field: str, value: object
    ) -> None:
        details = {**details_of(result_of("manifest.json")), field: value}
        event = summary_event({"ResultWriterDetails": details})

        with pytest.raises(ReconcileInputError, match=field):
            harness.summarize(event)

    @pytest.mark.parametrize("text", NOT_MAPPING_EVENTS)
    def test_rejects_an_event_that_is_not_a_mapping(
        self, harness: SummaryHarness, text: str
    ) -> None:
        event = json.loads(text)

        with pytest.raises(ReconcileInputError):
            harness.handlers.summarize_run(event)

    @pytest.mark.parametrize(
        "overrides",
        [{"apply": "yes"}, {"scope": "everything"}, {"database": ""}, {"table": None}],
    )
    def test_reads_nothing_from_the_archive_for_an_invalid_event(
        self, harness: SummaryHarness, overrides: dict[str, object]
    ) -> None:
        event = summary_event(harness.archive_run(["registered"]), **overrides)

        with pytest.raises(ReconcileInputError):
            harness.summarize(event)

        assert harness.reads_nothing()


class TestSummarizeUnreadableResults:
    def test_names_a_manifest_that_is_not_archived(
        self, harness: SummaryHarness
    ) -> None:
        event = summary_event(result_of(MISSING_KEY))

        with pytest.raises(RunSummaryError, match=uri_pattern(MISSING_KEY)):
            harness.summarize(event)

    def test_names_the_bucket_the_manifest_was_looked_for_in(
        self, harness: SummaryHarness
    ) -> None:
        manifest_key = result_key(harness.archive_run(["registered"]))
        event = summary_event(result_of(manifest_key, OTHER_BUCKET))

        with pytest.raises(
            RunSummaryError, match=uri_pattern(manifest_key, OTHER_BUCKET)
        ):
            harness.summarize(event)

    def test_names_a_manifest_that_is_not_json(self, harness: SummaryHarness) -> None:
        result = harness.archive_payload(b"not json")

        with pytest.raises(RunSummaryError, match=uri_pattern(result_key(result))):
            harness.summarize(summary_event(result))

    def test_names_a_result_file_that_is_not_archived(
        self, harness: SummaryHarness
    ) -> None:
        listing = {"Key": MISSING_KEY, "Size": 10}
        result = harness.archive_manifest(
            {"DestinationBucket": BUCKET, "ResultFiles": {SUCCEEDED: [listing]}}
        )

        with pytest.raises(RunSummaryError, match=uri_pattern(MISSING_KEY)):
            harness.summarize(summary_event(result))

    def test_logs_nothing_for_a_run_it_could_not_summarize(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog
    ) -> None:
        event = summary_event(result_of(MISSING_KEY))

        with pytest.raises(RunSummaryError):
            harness.summarize(event)

        assert reconcile_log.records(SUMMARIZED_MESSAGE) == []


class TestSummarizeInvocation:
    @pytest.mark.parametrize("failed_map", [False, True])
    def test_starts_a_new_invocation_once_per_call(
        self, harness: SummaryHarness, invocation_spy: InvocationSpy, failed_map: bool
    ) -> None:
        result = map_failure_result() if failed_map else harness.archive_run()

        harness.summarize(summary_event(result))

        assert invocation_spy.calls == 1

    def test_starts_the_invocation_before_it_reads_the_event(
        self, harness: SummaryHarness, invocation_spy: InvocationSpy
    ) -> None:
        with pytest.raises(ReconcileInputError):
            harness.summarize({})

        assert invocation_spy.calls == 1


class TestSummarizeLogging:
    @pytest.mark.parametrize("apply", [True, False])
    def test_logs_the_summarized_run(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog, apply: bool
    ) -> None:
        result = harness.archive_run(["registered", "skipped", "skipped"], failed=2)

        harness.summarize(summary_event(result, apply=apply, scope="recent"))

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert record.levelno == logging.INFO
        assert extra_of(record, "database") == DATABASE
        assert extra_of(record, "table") == INVENTORY
        assert extra_of(record, "apply") is apply
        assert extra_of(record, "scope") == "recent"
        assert extra_of(record, "execution_arn") == EXECUTION_ARN
        assert extra_of(record, "dry_run") is (not apply)
        assert extra_of(record, "status") == "itemsFailed"
        assert extra_of(record, "succeeded") == 3
        assert extra_of(record, "failed") == 2
        assert extra_of(record, "outcomes") == {"registered": 1, "skipped": 2}

    def test_logs_a_succeeded_run_with_the_lowercased_names(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog
    ) -> None:
        event = summary_event(
            harness.archive_run(), database="Example_DB", table="Rates"
        )

        harness.summarize(event)

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert extra_of(record, "database") == "example_db"
        assert extra_of(record, "table") == "rates"
        assert extra_of(record, "status") == "succeeded"
        assert extra_of(record, "outcomes") == {}

    def test_logs_the_dry_run_forced_by_the_runtime(
        self, reconcile_log: ReconcileLog
    ) -> None:
        harness = new_harness(dry_run=True)

        harness.summarize(summary_event(harness.archive_run(), apply=True))

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert extra_of(record, "apply") is True
        assert extra_of(record, "dry_run") is True

    def test_logs_a_failed_map_with_its_error_and_cause(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog
    ) -> None:
        harness.summarize(summary_event(map_failure_result()))

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert record.levelno == logging.INFO
        assert extra_of(record, "status") == "mapFailed"
        assert extra_of(record, "succeeded") == 0
        assert extra_of(record, "failed") == 0
        assert extra_of(record, "outcomes") == {}
        assert extra_of(record, "error") == MAP_FAILURE
        assert extra_of(record, "cause") == MAP_FAILURE_CAUSE


class TestSummarizeRunLambdaFunction:
    def test_summarizes_a_run_with_the_installed_runtime(
        self, installed: SummaryHarness
    ) -> None:
        result = installed.archive_run(["registered", "skipped"], failed=1)

        response = summarize_run(summary_event(result), FakeLambdaContext())

        assert response == expected_summary(
            "itemsFailed", 2, 1, {"registered": 1, "skipped": 1}
        )

    def test_summarizes_a_failed_map_with_the_installed_runtime(
        self, installed: SummaryHarness
    ) -> None:
        response = summarize_run(
            summary_event(map_failure_result()), FakeLambdaContext()
        )

        assert response == expected_summary(
            "mapFailed", 0, 0, {}, error=MAP_FAILURE, cause=MAP_FAILURE_CAUSE
        )

    @pytest.mark.usefixtures("installed")
    def test_forces_a_dry_run_when_the_installed_runtime_is_dry_running(self) -> None:
        dry_running = new_harness(dry_run=True)
        LAMBDA_RUNTIME.use(dry_running.runtime)

        response = summarize_run(
            summary_event(dry_running.archive_run(), apply=True), FakeLambdaContext()
        )

        assert response["dryRun"] is True

    def test_reads_the_archive_of_the_runtime_installed_at_call_time(
        self, installed: SummaryHarness
    ) -> None:
        event = summary_event(installed.archive_run(["registered"]))
        first = summarize_run(event, FakeLambdaContext())
        LAMBDA_RUNTIME.use(new_harness().runtime)

        with pytest.raises(RunSummaryError):
            summarize_run(event, FakeLambdaContext())

        assert first == expected_summary("succeeded", 1, 0, {"registered": 1})

    def test_rejects_an_event_that_is_not_a_mapping(
        self, installed: SummaryHarness
    ) -> None:
        event = json.loads("[]")

        with pytest.raises(ReconcileInputError):
            summarize_run(event, FakeLambdaContext())

    def test_begins_the_invocation_deadline_from_the_context(
        self, installed: SummaryHarness
    ) -> None:
        event = summary_event(installed.archive_run(["registered"]))

        summarize_run(
            event,
            FakeLambdaContext(remaining_milliseconds=FIRST_INVOCATION_MILLISECONDS),
        )

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=FIRST_INVOCATION_MILLISECONDS
        )

    def test_follows_the_context_of_the_latest_invocation(
        self, installed: SummaryHarness
    ) -> None:
        event = summary_event(installed.archive_run(["registered"]))
        summarize_run(
            event,
            FakeLambdaContext(remaining_milliseconds=FIRST_INVOCATION_MILLISECONDS),
        )

        summarize_run(
            event,
            FakeLambdaContext(remaining_milliseconds=SECOND_INVOCATION_MILLISECONDS),
        )

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )

    def test_follows_the_context_of_the_invocation_after_one_that_rejected_its_event(
        self, installed: SummaryHarness
    ) -> None:
        event = summary_event(installed.archive_run(["registered"]))
        with pytest.raises(ReconcileInputError):
            summarize_run(
                json.loads("[]"),
                FakeLambdaContext(remaining_milliseconds=FIRST_INVOCATION_MILLISECONDS),
            )

        summarize_run(
            event,
            FakeLambdaContext(remaining_milliseconds=SECOND_INVOCATION_MILLISECONDS),
        )

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )
