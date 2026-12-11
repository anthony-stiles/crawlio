import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress

import pytest
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.identity import TableRef
from crawlio.handlers.bounded_error import (
    CUT_MARKER,
    MAXIMUM_MESSAGE_LENGTH,
    BoundedMessageError,
)
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION
from crawlio.handlers.reconcile import (
    ReconcileHandlers,
    ReconcileInputError,
    summarize_run,
)
from crawlio.handlers.run_summary import MapRunResults, MapRunTally, RunSummaryError
from crawlio.ports.archive import ArchiveUnavailable
from crawlio.ports.errors import OperatorActionRequired, TransientError
from hypothesis import given, settings
from hypothesis import strategies as st

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import inventory_config, new_memory_ports
from .test_run_summary import (
    ARCHIVE_LOCATION,
    BUCKET,
    FAILED,
    MANIFEST_NAME,
    MAP_RUN_ARN,
    MISSING_KEY,
    OUTCOME_NAMES,
    PENDING,
    RESULT_BUCKET,
    RUN_PREFIX,
    STATUSES,
    SUCCEEDED,
    UNREADABLE,
    ResultLake,
    TwoBucketArchive,
    apply_response,
    entry_with_output,
    failed_entry,
    file_listing,
    json_bytes,
    key_of,
    manifest_document,
    new_lake,
    pending_entry,
    succeeded_entry,
)
from .test_summarize_run import (
    MAP_FAILURE,
    MAP_FAILURE_CAUSE,
    SUMMARIZED_MESSAGE,
    ReconcileLog,
    RecordingArchive,
    SummaryHarness,
    expected_summary,
    extra_of,
    map_failure_result,
    new_harness,
    result_of,
    summary_event,
)

ARCHIVE_FAILURES = [
    pytest.param(
        ArchiveUnavailable(f"s3://{BUCKET}/{MANIFEST_NAME}"), id="archive-unavailable"
    ),
    pytest.param(TransientError("get_object", "SlowDown"), id="transient-error"),
    pytest.param(
        OperatorActionRequired("get_object", "AccessDenied"),
        id="operator-action-required",
    ),
    pytest.param(ConnectionError("connection reset"), id="connection-error"),
]

HEALTHY_READS_BEFORE_THE_FAILURE = [
    pytest.param(0, id="the-manifest"),
    pytest.param(1, id="the-succeeded-file"),
    pytest.param(2, id="the-failed-file"),
    pytest.param(3, id="the-pending-file"),
]

UNRECOGNIZED_OUTCOMES = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("\t\n", id="whitespace-only"),
    pytest.param("Registered", id="capitalized"),
    pytest.param("REGISTERED", id="upper-case"),
    pytest.param("MARKED_EMPTY", id="upper-case-with-underscore"),
    pytest.param("marked-empty", id="hyphenated"),
    pytest.param(" registered", id="leading-space"),
    pytest.param("registered ", id="trailing-space"),
    pytest.param("registered\n", id="trailing-newline"),
    pytest.param("registered\u200b", id="trailing-zero-width-space"),
    pytest.param("r\u00e9gistered", id="accented"),
    pytest.param("exploded", id="never-defined"),
    pytest.param("x" * 100_000, id="very-long"),
]

OUTPUT_SHAPES: list[Callable[[str], dict[str, object]]] = [
    succeeded_entry,
    lambda outcome: entry_with_output(apply_response(outcome)),
]

HOSTILE_OUTPUT_TEXTS = [
    pytest.param("9" * 5_000, id="number-beyond-the-digit-limit"),
    pytest.param("[" * 100_000, id="unclosed-deep-array"),
    pytest.param("[" * 100_000 + "]" * 100_000, id="deep-array"),
    pytest.param('{"outcome":' * 100_000, id="unclosed-deep-object"),
]

HOSTILE_DOCUMENT_PAYLOADS = [
    pytest.param(b"9" * 5_000, id="number-beyond-the-digit-limit"),
    pytest.param(b'{"Size": ' + b"9" * 5_000 + b"}", id="huge-number-in-an-object"),
    pytest.param(b"[" * 100_000, id="unclosed-deep-array"),
    pytest.param(b"[" * 100_000 + b"]" * 100_000, id="deep-array"),
]

OVERSIZED_MANIFESTS = [
    pytest.param(
        {"DestinationBucket": ["x" * 5_000], "ResultFiles": {}},
        id="huge-destination-bucket",
    ),
    pytest.param(manifest_document(["x" * 5_000]), id="huge-result-files"),
    pytest.param(manifest_document({SUCCEEDED: "x" * 5_000}), id="huge-status-list"),
    pytest.param(
        manifest_document({SUCCEEDED: [{"Key": ["x" * 5_000]}]}), id="huge-listing"
    ),
]

JSON_SCALARS = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**63), max_value=2**63)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12)
)
JSON_VALUES: st.SearchStrategy[object] = st.recursive(
    JSON_SCALARS,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.text(max_size=8), children, max_size=3)
    ),
    max_leaves=8,
)
RUN_STATUSES = {"succeeded", "itemsFailed", "mapFailed"}
NEAR_THE_MAXIMUM_TEXT = st.builds(
    lambda head, length: head + "x" * length,
    st.text(max_size=10),
    st.integers(MAXIMUM_MESSAGE_LENGTH - 12, MAXIMUM_MESSAGE_LENGTH + 12),
)


def numbered_text(length: int) -> str:
    return "".join(chr(ord("a") + position % 26) for position in range(length))


def cut(text: str) -> str:
    return text[: MAXIMUM_MESSAGE_LENGTH - len(CUT_MARKER)] + CUT_MARKER


def listed_uri(lake: ResultLake, listing: Mapping[str, object]) -> str:
    return lake.uri_of(str(listing["Key"]))


class FailingArchive(RecordingArchive):
    def __init__(self, failure: Exception, healthy_reads: int = 0) -> None:
        super().__init__(DEFAULT_ARCHIVE_LOCATION)
        self._failure = failure
        self._healthy_reads = healthy_reads

    def get(self, uri: str) -> bytes:
        if len(self.reads) >= self._healthy_reads:
            raise self._failure

        return super().get(uri)


def new_harness_over(archive: RecordingArchive) -> SummaryHarness:
    memory = new_memory_ports()
    memory.archive = archive
    runtime = memory.runtime(inventory_config(), False)

    return SummaryHarness(archive, runtime, ReconcileHandlers(runtime))


@pytest.fixture
def lake() -> ResultLake:
    return new_lake()


@pytest.fixture
def harness() -> SummaryHarness:
    return new_harness()


@pytest.fixture
def reconcile_log(caplog: pytest.LogCaptureFixture) -> ReconcileLog:
    return ReconcileLog(caplog)


@pytest.fixture
def installed(harness: SummaryHarness) -> Iterator[SummaryHarness]:
    LAMBDA_RUNTIME.use(harness.runtime)

    yield harness

    LAMBDA_RUNTIME.reset()


@pytest.fixture
def reset_lambda_runtime() -> Iterator[None]:
    yield

    LAMBDA_RUNTIME.reset()


class TestTallyOfOutcomesItDoesNotKnow:
    @pytest.mark.parametrize("outcome", UNRECOGNIZED_OUTCOMES)
    def test_counts_an_outcome_that_is_not_a_repair_outcome_as_unreadable(
        self, lake: ResultLake, outcome: str
    ) -> None:
        tally = lake.tally_run(succeeded=[succeeded_entry(outcome)])

        assert tally.succeeded == 1
        assert tally.failed == 0
        assert tally.outcomes == {UNREADABLE: 1}

    @pytest.mark.parametrize("entry_of", OUTPUT_SHAPES)
    def test_counts_an_unknown_outcome_whatever_the_shape_of_the_output(
        self, lake: ResultLake, entry_of: Callable[[str], dict[str, object]]
    ) -> None:
        tally = lake.tally_run(succeeded=[entry_of("exploded")])

        assert tally.outcomes == {UNREADABLE: 1}

    def test_counts_unknown_outcomes_next_to_the_known_ones(
        self, lake: ResultLake
    ) -> None:
        outcomes = ["registered", "exploded", "skipped", "REGISTERED", ""]

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        assert tally.succeeded == 5
        assert list(tally.outcomes.items()) == [
            ("registered", 1),
            ("skipped", 1),
            (UNREADABLE, 3),
        ]

    def test_counts_every_distinct_unknown_outcome_under_one_key(
        self, lake: ResultLake
    ) -> None:
        outcomes = [f"outcome-{number}" for number in range(200)]

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        assert tally == MapRunTally(succeeded=200, failed=0, outcomes={UNREADABLE: 200})

    @settings(max_examples=40, deadline=None)
    @given(
        outcomes=st.lists(
            st.sampled_from(OUTCOME_NAMES) | st.text(max_size=30), max_size=12
        )
    )
    def test_counts_exactly_the_repair_outcomes_by_name_and_the_rest_as_unreadable(
        self, outcomes: list[str]
    ) -> None:
        lake = new_lake()

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        expected = Counter(
            name if name in OUTCOME_NAMES else UNREADABLE for name in outcomes
        )
        assert dict(tally.outcomes) == dict(expected)
        assert list(tally.outcomes) == sorted(tally.outcomes)

    def test_accepts_every_repair_outcome_by_its_exact_value(
        self, lake: ResultLake
    ) -> None:
        entries = [succeeded_entry(outcome.value) for outcome in RepairOutcome]

        tally = lake.tally_run(succeeded=entries)

        assert dict(tally.outcomes) == {outcome.value: 1 for outcome in RepairOutcome}


class TestTallyOfHostileOutputs:
    @pytest.mark.parametrize("text", HOSTILE_OUTPUT_TEXTS)
    def test_counts_an_output_that_cannot_be_parsed_as_unreadable(
        self, lake: ResultLake, text: str
    ) -> None:
        tally = lake.tally_run(succeeded=[entry_with_output(text)])

        assert tally == MapRunTally(succeeded=1, failed=0, outcomes={UNREADABLE: 1})

    def test_counts_an_entry_without_any_field(self, lake: ResultLake) -> None:
        tally = lake.tally_run(succeeded=[{}], failed=[{}], pending=[{}])

        assert tally == MapRunTally(succeeded=1, failed=2, outcomes={UNREADABLE: 1})

    @settings(max_examples=60, deadline=None)
    @given(output=JSON_VALUES, as_text=st.booleans())
    def test_counts_one_outcome_for_every_succeeded_entry_whatever_its_output(
        self, output: object, as_text: bool
    ) -> None:
        lake = new_lake()
        entry = entry_with_output(json.dumps(output) if as_text else output)

        tally = lake.tally_run(succeeded=[entry])

        assert tally.succeeded == 1
        assert tally.failed == 0
        assert sum(tally.outcomes.values()) == 1
        assert set(tally.outcomes) <= {*OUTCOME_NAMES, UNREADABLE}


class TestTallyOfManifestShapes:
    def test_names_a_manifest_without_result_files(self, lake: ResultLake) -> None:
        key = lake.put_manifest({"DestinationBucket": BUCKET, "MapRunArn": MAP_RUN_ARN})

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(key)

        assert lake.uri_of(key) in str(raised.value)
        assert "ResultFiles" in str(raised.value)

    @pytest.mark.parametrize("status", STATUSES)
    def test_names_a_manifest_whose_status_list_is_null(
        self, lake: ResultLake, status: str
    ) -> None:
        key = lake.put_manifest(manifest_document({status: None}))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize(
        "extra_status", ["ABORTED", "TIMED_OUT", "RUNNING", "succeeded"]
    )
    def test_ignores_the_files_listed_under_other_statuses(
        self, extra_status: str
    ) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        counted = lake.put_entries(SUCCEEDED, [succeeded_entry()] * 2)
        ignored = lake.put_entries(extra_status, [succeeded_entry()] * 5)
        listings = {SUCCEEDED: [counted], extra_status: [ignored]}
        manifest_key = lake.put_manifest(manifest_document(listings))

        tally = lake.tally(manifest_key)

        assert tally == MapRunTally(succeeded=2, failed=0, outcomes={"registered": 2})
        assert recording.reads == [lake.uri_of(manifest_key), listed_uri(lake, counted)]

    @pytest.mark.parametrize(
        "status_list",
        [
            pytest.param("not a list", id="string"),
            pytest.param(None, id="null"),
            pytest.param(42, id="number"),
            pytest.param({"Key": "result.json"}, id="object"),
            pytest.param([{"Size": 1}], id="listing-without-a-key"),
            pytest.param([None], id="null-listing"),
            pytest.param([{"Key": MISSING_KEY}], id="file-that-is-not-archived"),
        ],
    )
    def test_ignores_an_unreadable_listing_under_another_status(
        self, status_list: object
    ) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        counted = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        listings = {SUCCEEDED: [counted], "ABORTED": status_list}
        manifest_key = lake.put_manifest(manifest_document(listings))

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 1
        assert recording.reads == [lake.uri_of(manifest_key), listed_uri(lake, counted)]

    @pytest.mark.parametrize("size", [None, "large", -1, 1.5, [], {}, True])
    def test_rejects_a_listing_with_an_invalid_size(
        self, lake: ResultLake, size: object
    ) -> None:
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        manifest = manifest_document({SUCCEEDED: [{**listing, "Size": size}]})
        manifest_key = lake.put_manifest(manifest)

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(manifest_key)

        assert lake.uri_of(manifest_key) in str(raised.value)
        assert "Size" in str(raised.value)

    def test_reads_a_listing_without_a_size(self, lake: ResultLake) -> None:
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        manifest = manifest_document({SUCCEEDED: [{"Key": listing["Key"]}]})
        manifest_key = lake.put_manifest(manifest)

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 1

    def test_reads_a_result_file_with_a_unicode_key(self, lake: ResultLake) -> None:
        key = lake.put(
            f"{RUN_PREFIX}r\u00e9sultats/\u7d50\u679c_0.json",
            json_bytes([succeeded_entry()]),
        )
        manifest_key = lake.put_manifest(
            manifest_document({SUCCEEDED: [file_listing(key)]})
        )

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 1

    def test_names_a_missing_result_file_with_a_unicode_key(
        self, lake: ResultLake
    ) -> None:
        missing = f"{MISSING_KEY}/r\u00e9sultats/\u7d50\u679c.json"
        manifest_key = lake.put_manifest(
            manifest_document({FAILED: [file_listing(missing)]})
        )

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(missing))):
            lake.tally(manifest_key)

    def test_names_the_manifest_when_it_lists_itself_as_a_result_file(
        self, lake: ResultLake
    ) -> None:
        manifest_key = lake.put(MANIFEST_NAME, b"")
        listing = file_listing(manifest_key)
        lake.put(MANIFEST_NAME, json_bytes(manifest_document({SUCCEEDED: [listing]})))

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(manifest_key)

        assert lake.uri_of(manifest_key) in str(raised.value)
        assert "array" in str(raised.value)


class TestTallyOfHostileDocuments:
    @pytest.mark.parametrize("payload", HOSTILE_DOCUMENT_PAYLOADS)
    def test_names_a_manifest_that_cannot_be_parsed(
        self, lake: ResultLake, payload: bytes
    ) -> None:
        key = lake.put(MANIFEST_NAME, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize("payload", HOSTILE_DOCUMENT_PAYLOADS)
    def test_names_a_result_file_that_cannot_be_parsed(
        self, lake: ResultLake, status: str, payload: bytes
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(status, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    @pytest.mark.parametrize("document", OVERSIZED_MANIFESTS)
    def test_bounds_the_message_for_a_malformed_manifest_with_huge_values(
        self, lake: ResultLake, document: object
    ) -> None:
        key = lake.put_manifest(document)

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(key)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH


class TestTallyReadEconomy:
    def test_reads_a_file_once_for_each_status_that_lists_it(self) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry("skipped")] * 2)
        listings = {SUCCEEDED: [listing], FAILED: [listing], PENDING: [listing]}
        manifest_key = lake.put_manifest(manifest_document(listings))

        tally = lake.tally(manifest_key)

        file_uri = listed_uri(lake, listing)
        assert tally == MapRunTally(succeeded=2, failed=4, outcomes={"skipped": 2})
        assert recording.reads == [lake.uri_of(manifest_key)] + [file_uri] * 3

    def test_reads_a_file_once_for_each_time_the_manifest_lists_it(self) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry()] * 3)
        manifest_key = lake.put_manifest(
            manifest_document({SUCCEEDED: [listing, listing]})
        )

        tally = lake.tally(manifest_key)

        file_uri = listed_uri(lake, listing)
        assert tally.succeeded == 6
        assert recording.reads == [lake.uri_of(manifest_key), file_uri, file_uri]

    @pytest.mark.parametrize("status", [SUCCEEDED, FAILED, PENDING])
    def test_reads_the_files_of_a_status_in_the_order_the_manifest_lists_them(
        self, status: str
    ) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        first, second, third = (lake.put_entries(status, []) for _ in range(3))
        listed = [third, first, second]
        manifest_key = lake.put_manifest(manifest_document({status: listed}))

        lake.tally(manifest_key)

        assert recording.reads[1:] == [listed_uri(lake, entry) for entry in listed]

    def test_stops_reading_at_the_first_unreadable_file(self) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        before = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        after = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        failed = lake.put_entries(FAILED, [failed_entry()])
        listings = {
            SUCCEEDED: [before, file_listing(MISSING_KEY), after],
            FAILED: [failed],
        }
        manifest_key = lake.put_manifest(manifest_document(listings))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(MISSING_KEY))):
            lake.tally(manifest_key)

        assert listed_uri(lake, before) in recording.reads
        assert listed_uri(lake, after) not in recording.reads
        assert listed_uri(lake, failed) not in recording.reads

    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_no_result_file_when_the_manifest_lists_an_unusable_file(
        self, status: str
    ) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)
        good = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        listings = {SUCCEEDED: [good], status: [{"Size": 1}]}
        manifest_key = lake.put_manifest(manifest_document(listings))

        with pytest.raises(RunSummaryError):
            lake.tally(manifest_key)

        assert recording.reads == [lake.uri_of(manifest_key)]

    def test_reads_nothing_when_the_manifest_is_not_archived(self) -> None:
        recording = RecordingArchive(ARCHIVE_LOCATION)
        lake = ResultLake(recording)

        with pytest.raises(RunSummaryError):
            lake.tally(MISSING_KEY)

        assert recording.reads == [lake.uri_of(MISSING_KEY)]


class TestTallyArchiveFailures:
    @pytest.mark.parametrize("failure", ARCHIVE_FAILURES)
    @pytest.mark.parametrize("healthy_reads", HEALTHY_READS_BEFORE_THE_FAILURE)
    def test_passes_on_a_failure_of_the_archive_unchanged(
        self, failure: Exception, healthy_reads: int
    ) -> None:
        lake = ResultLake(FailingArchive(failure, healthy_reads))
        manifest_key = lake.put_run(
            succeeded=[succeeded_entry()],
            failed=[failed_entry()],
            pending=[pending_entry()],
        )

        with pytest.raises(type(failure)) as raised:
            lake.tally(manifest_key)

        assert raised.value is failure


class TestTallyOfLargeRuns:
    def test_counts_ten_thousand_entries_in_one_file(self, lake: ResultLake) -> None:
        entries = [succeeded_entry()] * 10_000

        tally = lake.tally_run(succeeded=entries, failed=[failed_entry()] * 10_000)

        assert tally == MapRunTally(
            succeeded=10_000, failed=10_000, outcomes={"registered": 10_000}
        )

    @settings(max_examples=15, deadline=None)
    @given(
        succeeded_files=st.lists(st.integers(0, 400), max_size=5),
        failed_files=st.lists(st.integers(0, 400), max_size=4),
        pending_files=st.lists(st.integers(0, 400), max_size=4),
    )
    def test_adds_up_the_entries_of_every_file(
        self,
        succeeded_files: list[int],
        failed_files: list[int],
        pending_files: list[int],
    ) -> None:
        lake = new_lake()
        listings = {
            SUCCEEDED: [
                lake.put_entries(SUCCEEDED, [succeeded_entry()] * count)
                for count in succeeded_files
            ],
            FAILED: [
                lake.put_entries(FAILED, [failed_entry()] * count)
                for count in failed_files
            ],
            PENDING: [
                lake.put_entries(PENDING, [pending_entry()] * count)
                for count in pending_files
            ],
        }
        manifest_key = lake.put_manifest(manifest_document(listings))

        tally = lake.tally(manifest_key)

        succeeded = sum(succeeded_files)
        assert tally.succeeded == succeeded
        assert tally.failed == sum(failed_files) + sum(pending_files)
        assert dict(tally.outcomes) == ({"registered": succeeded} if succeeded else {})


class TestTallyOfArbitraryDocuments:
    @settings(max_examples=60, deadline=None)
    @given(entries=st.lists(JSON_VALUES, max_size=5))
    def test_counts_a_result_file_of_objects_and_names_any_other(
        self, entries: list[object]
    ) -> None:
        lake = new_lake()
        manifest_key, result_key = lake.put_run_with_result_file(
            SUCCEEDED, json_bytes(entries)
        )

        if all(isinstance(entry, dict) for entry in entries):
            assert lake.tally(manifest_key).succeeded == len(entries)
            return
        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    @settings(max_examples=60, deadline=None)
    @given(data=st.data())
    def test_answers_or_names_a_manifest_whatever_it_holds(
        self, data: st.DataObject
    ) -> None:
        lake = new_lake()
        keys = [
            lake.put(f"{RUN_PREFIX}array.json", json_bytes([succeeded_entry()])),
            lake.put(f"{RUN_PREFIX}object.json", json_bytes({})),
            MISSING_KEY,
        ]
        listings = st.sampled_from(keys).map(file_listing) | JSON_VALUES
        status_lists = st.lists(listings, max_size=3) | JSON_VALUES
        result_files = (
            st.fixed_dictionaries({}, optional=dict.fromkeys(STATUSES, status_lists))
            | JSON_VALUES
        )
        manifest = data.draw(
            st.fixed_dictionaries(
                {
                    "DestinationBucket": st.just(BUCKET) | JSON_VALUES,
                    "ResultFiles": result_files,
                }
            )
            | JSON_VALUES
        )
        manifest_key = lake.put_manifest(manifest)

        with suppress(RunSummaryError):
            tally = lake.tally(manifest_key)

            assert sum(tally.outcomes.values()) == tally.succeeded


class TestSummarizeOutcomeBound:
    def test_counts_an_unknown_outcome_as_unreadable_and_does_not_fail_the_run(
        self, harness: SummaryHarness
    ) -> None:
        result = harness.archive_run(["registered", "exploded", "Skipped"])

        response = harness.summarize(summary_event(result))

        assert response == expected_summary(
            "succeeded", 3, 0, {"registered": 1, UNREADABLE: 2}
        )

    def test_answers_an_outcomes_map_no_larger_than_the_repair_outcomes(
        self, harness: SummaryHarness
    ) -> None:
        outcomes = [f"outcome-{number}" for number in range(300)]
        outcomes += [outcome.value for outcome in RepairOutcome]

        response = harness.summarize(summary_event(harness.archive_run(outcomes)))

        assert len(response["outcomes"]) == len(RepairOutcome) + 1
        assert response["outcomes"][UNREADABLE] == 300
        assert response["succeeded"] == len(outcomes)

    def test_logs_the_bounded_outcomes(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog
    ) -> None:
        result = harness.archive_run(["x" * 5_000, "registered"])

        harness.summarize(summary_event(result))

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert extra_of(record, "outcomes") == {"registered": 1, UNREADABLE: 1}


class TestSummarizeFailedMapMessageBounds:
    @pytest.mark.parametrize(
        ("field", "key", "other_key", "other_text"),
        [
            pytest.param("Error", "error", "cause", MAP_FAILURE_CAUSE, id="error"),
            pytest.param("Cause", "cause", "error", MAP_FAILURE, id="cause"),
        ],
    )
    @pytest.mark.parametrize(
        "length",
        [MAXIMUM_MESSAGE_LENGTH + 1, MAXIMUM_MESSAGE_LENGTH * 3, 100_000],
    )
    def test_cuts_a_text_that_is_too_long_like_a_bounded_message(
        self,
        harness: SummaryHarness,
        field: str,
        key: str,
        other_key: str,
        other_text: str,
        length: int,
    ) -> None:
        text = numbered_text(length)

        response = harness.summarize(summary_event(map_failure_result(**{field: text})))

        answered = dict(response)
        assert answered[key] == cut(text)
        assert len(str(answered[key])) == MAXIMUM_MESSAGE_LENGTH
        assert answered[other_key] == other_text

    @pytest.mark.parametrize("field", ["Error", "Cause"])
    @pytest.mark.parametrize(
        "length", [0, 1, MAXIMUM_MESSAGE_LENGTH - 1, MAXIMUM_MESSAGE_LENGTH]
    )
    def test_keeps_a_text_that_fits_the_maximum_unchanged(
        self, harness: SummaryHarness, field: str, length: int
    ) -> None:
        text = numbered_text(length)

        response = harness.summarize(summary_event(map_failure_result(**{field: text})))

        assert dict(response)[field.lower()] == text

    @pytest.mark.parametrize("character", ["\u00e9", "\u7d50", "\U0001f600"])
    def test_cuts_by_characters_rather_than_bytes(
        self, harness: SummaryHarness, character: str
    ) -> None:
        text = character * (MAXIMUM_MESSAGE_LENGTH * 2)
        result = map_failure_result(Error=text, Cause=text)

        response = harness.summarize(summary_event(result))

        assert response["error"] == cut(text)
        assert response["cause"] == cut(text)

    def test_cuts_the_error_and_the_cause_independently(
        self, harness: SummaryHarness
    ) -> None:
        error = numbered_text(MAXIMUM_MESSAGE_LENGTH + 50)
        cause = numbered_text(MAXIMUM_MESSAGE_LENGTH)
        result = map_failure_result(Error=error, Cause=cause)

        response = harness.summarize(summary_event(result))

        assert response["error"] == cut(error)
        assert response["cause"] == cause

    def test_logs_the_cut_error_and_cause(
        self, harness: SummaryHarness, reconcile_log: ReconcileLog
    ) -> None:
        error = numbered_text(MAXIMUM_MESSAGE_LENGTH * 2)
        cause = numbered_text(MAXIMUM_MESSAGE_LENGTH * 4)

        harness.summarize(summary_event(map_failure_result(Error=error, Cause=cause)))

        record = reconcile_log.single(SUMMARIZED_MESSAGE)
        assert extra_of(record, "error") == cut(error)
        assert extra_of(record, "cause") == cut(cause)

    def test_answers_a_failed_map_whose_error_is_blank(
        self, harness: SummaryHarness
    ) -> None:
        response = harness.summarize(summary_event({"Error": ""}))

        assert response == expected_summary("mapFailed", 0, 0, {}, error="", cause="")

    @settings(max_examples=40, deadline=None)
    @given(
        error=NEAR_THE_MAXIMUM_TEXT,
        cause=NEAR_THE_MAXIMUM_TEXT,
    )
    def test_answers_the_error_and_cause_as_a_bounded_message_would_show_them(
        self, error: str, cause: str
    ) -> None:
        harness = new_harness()

        response = harness.summarize(
            summary_event(map_failure_result(Error=error, Cause=cause))
        )

        assert response["error"] == str(BoundedMessageError(error))
        assert response["cause"] == str(BoundedMessageError(cause))
        assert len(response["error"]) <= MAXIMUM_MESSAGE_LENGTH
        assert len(response["cause"]) <= MAXIMUM_MESSAGE_LENGTH


class TestSummarizeArchiveFailures:
    @pytest.mark.parametrize("failure", ARCHIVE_FAILURES)
    @pytest.mark.parametrize("healthy_reads", HEALTHY_READS_BEFORE_THE_FAILURE)
    def test_passes_on_a_failure_of_the_archive_unchanged(
        self, failure: Exception, healthy_reads: int
    ) -> None:
        harness = new_harness_over(FailingArchive(failure, healthy_reads))
        result = harness.archive_run(["registered"], failed=1, pending=1)

        with pytest.raises(type(failure)) as raised:
            harness.summarize(summary_event(result))

        assert raised.value is failure

    @pytest.mark.parametrize("failure", ARCHIVE_FAILURES)
    def test_logs_nothing_for_a_run_whose_archive_failed(
        self, failure: Exception, reconcile_log: ReconcileLog
    ) -> None:
        harness = new_harness_over(FailingArchive(failure))
        event = summary_event(harness.archive_run(["registered"]))

        with pytest.raises(type(failure)):
            harness.summarize(event)

        assert reconcile_log.records(SUMMARIZED_MESSAGE) == []

    @pytest.mark.usefixtures("reset_lambda_runtime")
    @pytest.mark.parametrize("failure", ARCHIVE_FAILURES)
    def test_passes_on_the_failure_through_the_lambda_function_unchanged(
        self, failure: Exception
    ) -> None:
        harness = new_harness_over(FailingArchive(failure, healthy_reads=1))
        LAMBDA_RUNTIME.use(harness.runtime)
        event = summary_event(harness.archive_run(["registered"], failed=1))

        with pytest.raises(type(failure)) as raised:
            summarize_run(event, FakeLambdaContext())

        assert raised.value is failure

    def test_does_not_read_the_archive_for_a_failed_map(self) -> None:
        archive = FailingArchive(TransientError("get_object", "SlowDown"))
        harness = new_harness_over(archive)

        response = harness.summarize(summary_event(map_failure_result()))

        assert response["status"] == "mapFailed"
        assert harness.reads_nothing()


class TestSummarizeAcrossBuckets:
    def test_reads_the_files_from_the_destination_bucket_of_the_manifest(
        self, harness: SummaryHarness
    ) -> None:
        archive = TwoBucketArchive()
        files = archive.result_side.put(
            f"{RUN_PREFIX}SUCCEEDED_0.json", json_bytes([succeeded_entry()] * 2)
        )
        manifest = manifest_document(
            {SUCCEEDED: [file_listing(key_of(files))]}, RESULT_BUCKET
        )
        manifest_uri = archive.lake_side.put(MANIFEST_NAME, json_bytes(manifest))
        handlers = ReconcileHandlers(harness.runtime, results=MapRunResults(archive))

        response = handlers.summarize_run(
            summary_event(result_of(key_of(manifest_uri), BUCKET))
        )

        assert response == expected_summary("succeeded", 2, 0, {"registered": 2})

    def test_reads_the_manifest_from_a_details_bucket_that_is_not_the_destination(
        self, harness: SummaryHarness
    ) -> None:
        archive = TwoBucketArchive()
        files = archive.lake_side.put(
            f"{RUN_PREFIX}FAILED_0.json", json_bytes([failed_entry()] * 3)
        )
        manifest = manifest_document({FAILED: [file_listing(key_of(files))]}, BUCKET)
        manifest_uri = archive.result_side.put(MANIFEST_NAME, json_bytes(manifest))
        handlers = ReconcileHandlers(harness.runtime, results=MapRunResults(archive))

        response = handlers.summarize_run(
            summary_event(result_of(key_of(manifest_uri), RESULT_BUCKET))
        )

        assert response == expected_summary("itemsFailed", 0, 3, {})


class TestSummarizeNames:
    @pytest.mark.parametrize(
        ("database", "table"),
        [
            pytest.param("\u00c9COLE", "\u00c9L\u00c8VES", id="accented-latin"),
            pytest.param(
                "\u03a3\u03a4\u039f",
                "\u0394\u0395\u0394\u039f\u039c\u0395\u039d\u0391",
                id="greek",
            ),
            pytest.param("\u30c7\u30fc\u30bf", "\u8868", id="without-case"),
            pytest.param("\u0130stanbul", "STRA\u00dfE", id="special-lowercasing"),
        ],
    )
    def test_lowercases_unicode_names_like_a_table_reference(
        self, harness: SummaryHarness, database: str, table: str
    ) -> None:
        event = summary_event(harness.archive_run(), database=database, table=table)

        response = harness.summarize(event)

        reference = TableRef(database, table)
        assert response["database"] == reference.database
        assert response["table"] == reference.name

    @pytest.mark.parametrize("ensure_ascii", [True, False])
    def test_answers_a_document_that_survives_a_json_round_trip_with_unicode_text(
        self, harness: SummaryHarness, ensure_ascii: bool
    ) -> None:
        event = summary_event(
            harness.archive_run(["registered"]),
            database="\u00c9COLE",
            table="\u8868",
            executionArn="arn:\u7d50\u679c",
        )

        response = harness.summarize(event)

        text = json.dumps(response, ensure_ascii=ensure_ascii)
        assert json.loads(text) == response
        assert response["executionArn"] == "arn:\u7d50\u679c"

    def test_answers_a_failed_map_with_unicode_text_unchanged(
        self, harness: SummaryHarness
    ) -> None:
        result = map_failure_result(Error="\u7d50\u679c", Cause="\u00e9\U0001f600")

        response = harness.summarize(summary_event(result))

        assert response["error"] == "\u7d50\u679c"
        assert response["cause"] == "\u00e9\U0001f600"


class TestSummarizeInput:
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
    def test_rejects_a_result_that_is_not_an_object_through_the_lambda_function(
        self, installed: SummaryHarness, result: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match="result"):
            summarize_run(summary_event(result), FakeLambdaContext())

        assert installed.reads_nothing()

    def test_bounds_the_message_for_a_result_with_a_huge_number_of_keys(
        self, harness: SummaryHarness
    ) -> None:
        result = {f"key-{number}": number for number in range(5_000)}

        with pytest.raises(ReconcileInputError) as raised:
            harness.summarize(summary_event(result))

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @pytest.mark.parametrize("field", ["Bucket", "Key"])
    def test_bounds_the_message_for_result_writer_details_with_a_huge_value(
        self, harness: SummaryHarness, field: str
    ) -> None:
        details = {"Bucket": BUCKET, "Key": "manifest.json", field: ["x" * 5_000]}

        with pytest.raises(ReconcileInputError) as raised:
            harness.summarize(summary_event({"ResultWriterDetails": details}))

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @settings(max_examples=60, deadline=None)
    @given(
        result=st.dictionaries(
            st.sampled_from(
                ["ResultWriterDetails", "Error", "Cause", "Bucket", "Key", "MapRunArn"]
            ),
            JSON_VALUES
            | st.fixed_dictionaries(
                {
                    "Bucket": st.just(BUCKET) | JSON_VALUES,
                    "Key": st.just(MISSING_KEY) | JSON_VALUES,
                }
            ),
            max_size=4,
        )
    )
    def test_answers_or_rejects_any_result_without_another_failure(
        self, result: dict[str, object]
    ) -> None:
        harness = new_harness()

        with suppress(ReconcileInputError, RunSummaryError):
            response = harness.summarize(summary_event(result))

            assert response["status"] in RUN_STATUSES
            assert json.loads(json.dumps(response)) == response
