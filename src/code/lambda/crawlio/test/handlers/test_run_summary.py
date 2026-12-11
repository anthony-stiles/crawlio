import json
import re
from collections import Counter
from collections.abc import Sequence

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.layout import S3_SCHEME, S3Location
from crawlio.handlers.bounded_error import MAXIMUM_MESSAGE_LENGTH
from crawlio.handlers.run_summary import (
    MapRunResults,
    MapRunTally,
    RunStatus,
    RunSummaryError,
)
from crawlio.ports.archive import Archive
from hypothesis import given, settings
from hypothesis import strategies as st

BUCKET = "example-lake"
RESULT_BUCKET = "example-results"
ARCHIVE_LOCATION = S3Location(BUCKET, "crawlio-archive/")
RESULT_LOCATION = S3Location(RESULT_BUCKET, "crawlio-archive/")
RUN_PREFIX = "reconcile/results/run-1/"
MANIFEST_NAME = f"{RUN_PREFIX}manifest.json"
MISSING_KEY = f"crawlio-archive/{RUN_PREFIX}missing.json"
MAP_RUN_ARN = "arn:aws:states:us-east-1:123456789012:mapRun:reconcile-example/run-1"
EXECUTION_ARN = "arn:aws:states:us-east-1:123456789012:execution:apply-example:item-1"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
PENDING = "PENDING"
STATUSES = (SUCCEEDED, FAILED, PENDING)
UNREADABLE = "unreadable"
OUTCOME_NAMES = [outcome.value for outcome in RepairOutcome]


def json_bytes(document: object) -> bytes:
    return json.dumps(document).encode()


def key_of(uri: str) -> str:
    return uri.removeprefix(S3_SCHEME).partition("/")[2]


def apply_response(outcome: object) -> dict[str, object]:
    return {"action": "register", "outcome": outcome, "dryRun": False}


def wrapped_output(response: object) -> dict[str, object]:
    return {"ExecutedVersion": "$LATEST", "Payload": response, "StatusCode": 200}


def entry_with_output(output: object) -> dict[str, object]:
    return {
        "ExecutionArn": EXECUTION_ARN,
        "Name": "item-1",
        "Status": SUCCEEDED,
        "Output": output,
        "StartDate": 1_793_200_000_000,
        "StopDate": 1_793_200_001_000,
    }


def entry_without_output() -> dict[str, object]:
    return {"ExecutionArn": EXECUTION_ARN, "Name": "item-1", "Status": SUCCEEDED}


def succeeded_entry(outcome: str = "registered") -> dict[str, object]:
    return entry_with_output(json.dumps(wrapped_output(apply_response(outcome))))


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


def file_listing(key: object, size: int = 1_024) -> dict[str, object]:
    return {"Key": key, "Size": size}


def manifest_document(
    result_files: object, destination_bucket: object = BUCKET
) -> dict[str, object]:
    return {
        "DestinationBucket": destination_bucket,
        "MapRunArn": MAP_RUN_ARN,
        "ResultFiles": result_files,
    }


class ResultLake:
    def __init__(self, archive: Archive) -> None:
        self.archive = archive
        self._written_files = 0

    def uri_of(self, key: str) -> str:
        return f"{S3_SCHEME}{BUCKET}/{key}"

    def put(self, name: str, payload: bytes) -> str:
        return key_of(self.archive.put(name, payload))

    def put_entries(self, status: str, entries: Sequence[object]) -> dict[str, object]:
        self._written_files += 1
        payload = json_bytes(list(entries))
        key = self.put(f"{RUN_PREFIX}{status}_{self._written_files}.json", payload)

        return file_listing(key, len(payload))

    def put_manifest(self, document: object) -> str:
        return self.put(MANIFEST_NAME, json_bytes(document))

    def put_run(
        self,
        succeeded: Sequence[object] = (),
        failed: Sequence[object] = (),
        pending: Sequence[object] = (),
    ) -> str:
        entries_by_status = {SUCCEEDED: succeeded, FAILED: failed, PENDING: pending}
        listings = {
            status: [self.put_entries(status, entries)]
            for status, entries in entries_by_status.items()
            if entries
        }

        return self.put_manifest(manifest_document(listings))

    def put_run_with_result_file(self, status: str, payload: bytes) -> tuple[str, str]:
        result_key = self.put(f"{RUN_PREFIX}{status}_0.json", payload)
        manifest_key = self.put_manifest(
            manifest_document({status: [file_listing(result_key)]})
        )

        return manifest_key, result_key

    def tally(self, manifest_key: str) -> MapRunTally:
        return MapRunResults(self.archive).tally(BUCKET, manifest_key)

    def tally_run(
        self,
        succeeded: Sequence[object] = (),
        failed: Sequence[object] = (),
        pending: Sequence[object] = (),
    ) -> MapRunTally:
        return self.tally(self.put_run(succeeded, failed, pending))


class RecordingArchive:
    def __init__(self, delegate: Archive) -> None:
        self._delegate = delegate
        self.reads: list[str] = []

    def put(self, name: str, payload: bytes) -> str:
        return self._delegate.put(name, payload)

    def get(self, uri: str) -> bytes:
        self.reads.append(uri)

        return self._delegate.get(uri)


class TwoBucketArchive:
    def __init__(self) -> None:
        self.lake_side = InMemoryArchive(ARCHIVE_LOCATION)
        self.result_side = InMemoryArchive(RESULT_LOCATION)

    def put(self, name: str, payload: bytes) -> str:
        return self.lake_side.put(name, payload)

    def get(self, uri: str) -> bytes:
        if uri.startswith(f"{S3_SCHEME}{RESULT_BUCKET}/"):
            return self.result_side.get(uri)

        return self.lake_side.get(uri)


def new_lake() -> ResultLake:
    return ResultLake(InMemoryArchive(ARCHIVE_LOCATION))


READABLE_OUTPUTS = [
    pytest.param(
        json.dumps(wrapped_output(apply_response("registered"))),
        id="payload-wrapped-text",
    ),
    pytest.param(
        wrapped_output(apply_response("registered")), id="payload-wrapped-object"
    ),
    pytest.param(json.dumps(apply_response("registered")), id="bare-text"),
    pytest.param(apply_response("registered"), id="bare-object"),
]

UNREADABLE_ENTRIES = [
    pytest.param(entry_without_output(), id="missing-output"),
    pytest.param(entry_with_output(None), id="null-output"),
    pytest.param(entry_with_output(""), id="empty-text"),
    pytest.param(entry_with_output("not json"), id="text-that-is-not-json"),
    pytest.param(entry_with_output('{"outcome": "registered"'), id="truncated-text"),
    pytest.param(entry_with_output('["registered"]'), id="text-of-a-list"),
    pytest.param(entry_with_output("42"), id="text-of-a-number"),
    pytest.param(entry_with_output('"registered"'), id="text-of-a-string"),
    pytest.param(entry_with_output("null"), id="text-of-null"),
    pytest.param(entry_with_output(["registered"]), id="parsed-list"),
    pytest.param(entry_with_output(7), id="parsed-number"),
    pytest.param(entry_with_output(True), id="parsed-boolean"),
    pytest.param(
        entry_with_output(json.dumps({"StatusCode": 200})), id="text-without-outcome"
    ),
    pytest.param(
        entry_with_output(wrapped_output({"action": "register"})),
        id="payload-without-outcome",
    ),
    pytest.param(
        entry_with_output(json.dumps(apply_response(42))), id="bare-numeric-outcome"
    ),
    pytest.param(
        entry_with_output(json.dumps(apply_response(None))), id="bare-null-outcome"
    ),
    pytest.param(
        entry_with_output(wrapped_output(apply_response(["registered"]))),
        id="payload-list-outcome",
    ),
]

NOT_JSON_PAYLOADS = [
    pytest.param(b"", id="empty"),
    pytest.param(b"not json", id="plain-text"),
    pytest.param(b'{"Key": ', id="truncated"),
    pytest.param(b"{'Key': 'value'}", id="single-quotes"),
]

NOT_UTF8_PAYLOADS = [
    pytest.param(b'{"Key": "\xff"}', id="invalid-byte-in-a-string"),
    pytest.param(b"\x80\x81\x82", id="only-invalid-bytes"),
    pytest.param(json.dumps([]).encode("utf-16"), id="utf-16-document"),
]

NOT_OBJECT_DOCUMENTS = [
    pytest.param([], id="list"),
    pytest.param("manifest", id="string"),
    pytest.param(42, id="number"),
    pytest.param(None, id="null"),
    pytest.param(True, id="boolean"),
]

NOT_AN_ARRAY_DOCUMENTS = [
    pytest.param({}, id="object"),
    pytest.param("entries", id="string"),
    pytest.param(42, id="number"),
    pytest.param(None, id="null"),
    pytest.param(True, id="boolean"),
]

NOT_BLANK_STRING_VALUES = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param(42, id="number"),
    pytest.param(None, id="null"),
    pytest.param(["example-lake"], id="list"),
]

ENTRY_LISTS_WITH_A_BAD_ENTRY = [
    pytest.param([1], id="number"),
    pytest.param(["entry"], id="string"),
    pytest.param([None], id="null"),
    pytest.param([[]], id="list"),
    pytest.param([succeeded_entry(), "entry"], id="after-a-good-entry"),
]


@pytest.fixture
def lake() -> ResultLake:
    return new_lake()


class TestTallyOfSucceededEntries:
    def test_counts_every_succeeded_entry(self, lake: ResultLake) -> None:
        entries = [succeeded_entry() for _ in range(3)]

        tally = lake.tally_run(succeeded=entries)

        assert tally.succeeded == 3
        assert tally.failed == 0

    def test_counts_the_outcome_of_every_succeeded_entry(
        self, lake: ResultLake
    ) -> None:
        outcomes = ["registered", "dry_run", "registered", "quarantined"]

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        assert tally.outcomes == {"dry_run": 1, "quarantined": 1, "registered": 2}

    def test_sorts_the_outcomes_by_name(self, lake: ResultLake) -> None:
        outcomes = ["skipped", "registered", "removed", "dry_run", "registered"]

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        assert list(tally.outcomes) == ["dry_run", "registered", "removed", "skipped"]

    def test_tallies_a_run_without_entries(self, lake: ResultLake) -> None:
        tally = lake.tally_run()

        assert tally == MapRunTally(succeeded=0, failed=0, outcomes={})

    def test_ignores_the_fields_of_an_entry_it_does_not_read(
        self, lake: ResultLake
    ) -> None:
        entry = {**succeeded_entry(), "Input": "{}", "RedriveCount": 2, "Extra": [1]}

        tally = lake.tally_run(succeeded=[entry])

        assert tally.outcomes == {"registered": 1}


class TestTallyOutcomeReading:
    @pytest.mark.parametrize("output", READABLE_OUTPUTS)
    def test_reads_the_outcome_whatever_the_shape_of_the_output(
        self, lake: ResultLake, output: object
    ) -> None:
        tally = lake.tally_run(succeeded=[entry_with_output(output)])

        assert tally.succeeded == 1
        assert tally.outcomes == {"registered": 1}

    @pytest.mark.parametrize("payload", [None, "registered", ["registered"], 7])
    def test_reads_the_output_itself_when_the_payload_is_not_an_object(
        self, lake: ResultLake, payload: object
    ) -> None:
        output = {"Payload": payload, "outcome": "registered"}

        tally = lake.tally_run(succeeded=[entry_with_output(output)])

        assert tally.outcomes == {"registered": 1}

    def test_prefers_the_payload_object_over_the_output_itself(
        self, lake: ResultLake
    ) -> None:
        output = {"Payload": apply_response("skipped"), "outcome": "registered"}

        tally = lake.tally_run(succeeded=[entry_with_output(output)])

        assert tally.outcomes == {"skipped": 1}

    def test_does_not_fall_back_to_the_output_when_the_payload_object_has_no_outcome(
        self, lake: ResultLake
    ) -> None:
        output = {"Payload": {"action": "register"}, "outcome": "registered"}

        tally = lake.tally_run(succeeded=[entry_with_output(output)])

        assert tally.outcomes == {UNREADABLE: 1}

    @pytest.mark.parametrize("entry", UNREADABLE_ENTRIES)
    def test_counts_an_output_it_cannot_read_as_unreadable(
        self, lake: ResultLake, entry: dict[str, object]
    ) -> None:
        tally = lake.tally_run(succeeded=[entry])

        assert tally.succeeded == 1
        assert tally.failed == 0
        assert tally.outcomes == {UNREADABLE: 1}

    def test_counts_unreadable_outputs_next_to_the_outcomes_it_can_read(
        self, lake: ResultLake
    ) -> None:
        entries = [
            succeeded_entry("skipped"),
            entry_without_output(),
            succeeded_entry("registered"),
            entry_with_output("not json"),
        ]

        tally = lake.tally_run(succeeded=entries)

        assert tally.succeeded == 4
        assert list(tally.outcomes.items()) == [
            ("registered", 1),
            ("skipped", 1),
            (UNREADABLE, 2),
        ]


class TestTallyFailures:
    def test_counts_a_failed_entry_as_failed(self, lake: ResultLake) -> None:
        tally = lake.tally_run(failed=[failed_entry()])

        assert tally.succeeded == 0
        assert tally.failed == 1

    def test_counts_a_pending_entry_as_failed(self, lake: ResultLake) -> None:
        tally = lake.tally_run(pending=[pending_entry()])

        assert tally.succeeded == 0
        assert tally.failed == 1

    def test_adds_failed_and_pending_entries_up_next_to_the_succeeded_ones(
        self, lake: ResultLake
    ) -> None:
        tally = lake.tally_run(
            succeeded=[succeeded_entry()],
            failed=[failed_entry(), failed_entry()],
            pending=[pending_entry(), pending_entry(), pending_entry()],
        )

        assert tally.succeeded == 1
        assert tally.failed == 5

    def test_leaves_failed_and_pending_entries_out_of_the_outcomes(
        self, lake: ResultLake
    ) -> None:
        output = json.dumps(wrapped_output(apply_response("registered")))
        failed = {**failed_entry(), "Output": output}
        pending = {**pending_entry(), "Output": output}

        tally = lake.tally_run(failed=[failed], pending=[pending])

        assert tally.outcomes == {}

    @pytest.mark.parametrize("outcome", OUTCOME_NAMES)
    def test_counts_an_applied_item_as_succeeded_whatever_its_outcome(
        self, lake: ResultLake, outcome: str
    ) -> None:
        tally = lake.tally_run(succeeded=[succeeded_entry(outcome)])

        assert tally.succeeded == 1
        assert tally.failed == 0
        assert tally.outcomes == {outcome: 1}

    def test_does_not_count_quarantined_rejected_or_conflicted_items_as_failed(
        self, lake: ResultLake
    ) -> None:
        outcomes = ["quarantined", "rejected", "conflicted"]

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in outcomes])

        assert tally.failed == 0
        assert tally.outcomes == {"conflicted": 1, "quarantined": 1, "rejected": 1}


class TestTallyOfSeveralResultFiles:
    def test_adds_up_the_files_of_every_status(self, lake: ResultLake) -> None:
        listings = {
            SUCCEEDED: [
                lake.put_entries(SUCCEEDED, [succeeded_entry("registered")] * 2),
                lake.put_entries(SUCCEEDED, [succeeded_entry("skipped")] * 3),
            ],
            FAILED: [
                lake.put_entries(FAILED, [failed_entry()]),
                lake.put_entries(FAILED, [failed_entry()] * 2),
            ],
            PENDING: [
                lake.put_entries(PENDING, [pending_entry()] * 4),
                lake.put_entries(PENDING, [pending_entry()]),
            ],
        }
        manifest_key = lake.put_manifest(manifest_document(listings))

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 5
        assert tally.failed == 8
        assert tally.outcomes == {"registered": 2, "skipped": 3}

    def test_counts_a_file_without_entries_as_nothing(self, lake: ResultLake) -> None:
        listing = lake.put_entries(SUCCEEDED, [])
        manifest_key = lake.put_manifest(manifest_document({SUCCEEDED: [listing]}))

        tally = lake.tally(manifest_key)

        assert tally == MapRunTally(succeeded=0, failed=0, outcomes={})

    @pytest.mark.parametrize(
        "result_files",
        [
            pytest.param({}, id="no-status-lists"),
            pytest.param({SUCCEEDED: []}, id="only-an-empty-succeeded-list"),
            pytest.param(
                {FAILED: [], PENDING: [], SUCCEEDED: []}, id="every-list-empty"
            ),
        ],
    )
    def test_tallies_nothing_when_the_status_lists_are_empty_or_absent(
        self, lake: ResultLake, result_files: dict[str, list[object]]
    ) -> None:
        manifest_key = lake.put_manifest(manifest_document(result_files))

        tally = lake.tally(manifest_key)

        assert tally == MapRunTally(succeeded=0, failed=0, outcomes={})

    def test_tallies_the_listed_status_when_the_others_are_absent(
        self, lake: ResultLake
    ) -> None:
        listing = lake.put_entries(FAILED, [failed_entry(), failed_entry()])
        manifest_key = lake.put_manifest(manifest_document({FAILED: [listing]}))

        tally = lake.tally(manifest_key)

        assert tally == MapRunTally(succeeded=0, failed=2, outcomes={})

    def test_reads_a_file_listing_that_names_only_the_key(
        self, lake: ResultLake
    ) -> None:
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        bare_listing = {"Key": listing["Key"]}
        manifest_key = lake.put_manifest(manifest_document({SUCCEEDED: [bare_listing]}))

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 1


class TestTallyReads:
    def test_reads_the_manifest_and_then_every_listed_file_once(self) -> None:
        recording = RecordingArchive(InMemoryArchive(ARCHIVE_LOCATION))
        lake = ResultLake(recording)
        listings = {
            SUCCEEDED: [
                lake.put_entries(SUCCEEDED, [succeeded_entry()]),
                lake.put_entries(SUCCEEDED, [succeeded_entry()]),
            ],
            FAILED: [lake.put_entries(FAILED, [failed_entry()])],
            PENDING: [lake.put_entries(PENDING, [pending_entry()])],
        }
        manifest_key = lake.put_manifest(manifest_document(listings))
        file_uris = [
            lake.uri_of(str(listing["Key"]))
            for listed in listings.values()
            for listing in listed
        ]

        lake.tally(manifest_key)

        assert recording.reads[0] == lake.uri_of(manifest_key)
        assert sorted(recording.reads[1:]) == sorted(file_uris)

    def test_reads_nothing_but_the_manifest_of_a_run_without_files(self) -> None:
        recording = RecordingArchive(InMemoryArchive(ARCHIVE_LOCATION))
        lake = ResultLake(recording)
        manifest_key = lake.put_manifest(manifest_document({}))

        lake.tally(manifest_key)

        assert recording.reads == [lake.uri_of(manifest_key)]

    def test_reads_the_result_files_from_the_destination_bucket(self) -> None:
        archive = TwoBucketArchive()
        lake = ResultLake(archive)
        result_uri = archive.result_side.put(
            f"{RUN_PREFIX}SUCCEEDED_0.json", json_bytes([succeeded_entry()] * 2)
        )
        listing = file_listing(key_of(result_uri))
        manifest = manifest_document({SUCCEEDED: [listing]}, RESULT_BUCKET)
        manifest_key = lake.put_manifest(manifest)

        tally = lake.tally(manifest_key)

        assert tally.succeeded == 2

    def test_reads_the_manifest_from_the_bucket_it_is_given(self) -> None:
        archive = TwoBucketArchive()
        result_uri = archive.lake_side.put(
            f"{RUN_PREFIX}SUCCEEDED_0.json", json_bytes([succeeded_entry()])
        )
        manifest = manifest_document({SUCCEEDED: [file_listing(key_of(result_uri))]})
        manifest_uri = archive.result_side.put(MANIFEST_NAME, json_bytes(manifest))

        tally = MapRunResults(archive).tally(RESULT_BUCKET, key_of(manifest_uri))

        assert tally.succeeded == 1

    def test_does_not_look_for_the_result_files_beside_the_manifest(
        self, lake: ResultLake
    ) -> None:
        listing = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        manifest = manifest_document({SUCCEEDED: [listing]}, RESULT_BUCKET)
        manifest_key = lake.put_manifest(manifest)
        elsewhere = f"{S3_SCHEME}{RESULT_BUCKET}/{listing['Key']}"

        with pytest.raises(RunSummaryError, match=re.escape(elsewhere)):
            lake.tally(manifest_key)


class TestRunSummaryErrorForTheManifest:
    def test_names_a_manifest_that_is_not_archived(self, lake: ResultLake) -> None:
        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(MISSING_KEY))):
            lake.tally(MISSING_KEY)

    @pytest.mark.parametrize("payload", NOT_UTF8_PAYLOADS)
    def test_names_a_manifest_that_is_not_utf_8(
        self, lake: ResultLake, payload: bytes
    ) -> None:
        key = lake.put(MANIFEST_NAME, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("payload", NOT_JSON_PAYLOADS)
    def test_names_a_manifest_that_is_not_json(
        self, lake: ResultLake, payload: bytes
    ) -> None:
        key = lake.put(MANIFEST_NAME, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("document", NOT_OBJECT_DOCUMENTS)
    def test_names_a_manifest_that_is_not_an_object(
        self, lake: ResultLake, document: object
    ) -> None:
        key = lake.put_manifest(document)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    def test_names_a_manifest_without_a_destination_bucket(
        self, lake: ResultLake
    ) -> None:
        key = lake.put_manifest({"MapRunArn": MAP_RUN_ARN, "ResultFiles": {}})

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("destination_bucket", NOT_BLANK_STRING_VALUES)
    def test_names_a_manifest_whose_destination_bucket_is_not_a_non_blank_string(
        self, lake: ResultLake, destination_bucket: object
    ) -> None:
        key = lake.put_manifest(manifest_document({}, destination_bucket))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("result_files", NOT_OBJECT_DOCUMENTS)
    def test_names_a_manifest_whose_result_files_are_not_an_object(
        self, lake: ResultLake, result_files: object
    ) -> None:
        key = lake.put_manifest(manifest_document(result_files))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize(
        "status_list",
        [
            pytest.param({}, id="object"),
            pytest.param("result.json", id="string"),
            pytest.param(42, id="number"),
            pytest.param(True, id="boolean"),
        ],
    )
    def test_names_a_manifest_whose_status_list_is_not_a_list(
        self, lake: ResultLake, status: str, status_list: object
    ) -> None:
        key = lake.put_manifest(manifest_document({status: status_list}))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize(
        "listing",
        [
            pytest.param({}, id="no-key"),
            pytest.param({"Size": 10}, id="only-a-size"),
            pytest.param({"Key": ""}, id="empty-key"),
            pytest.param({"Key": "   "}, id="blank-key"),
            pytest.param({"Key": 42}, id="numeric-key"),
            pytest.param({"Key": None}, id="null-key"),
            pytest.param({"Key": ["a.json"]}, id="list-key"),
            pytest.param("result.json", id="string-listing"),
            pytest.param([], id="list-listing"),
            pytest.param(None, id="null-listing"),
        ],
    )
    def test_names_a_manifest_with_a_file_that_has_no_usable_key(
        self, lake: ResultLake, status: str, listing: object
    ) -> None:
        key = lake.put_manifest(manifest_document({status: [listing]}))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)

    def test_names_a_manifest_with_a_bad_file_next_to_a_good_one(
        self, lake: ResultLake
    ) -> None:
        good = lake.put_entries(SUCCEEDED, [succeeded_entry()])
        key = lake.put_manifest(manifest_document({SUCCEEDED: [good, {"Size": 1}]}))

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(key))):
            lake.tally(key)


class TestRunSummaryErrorForResultFiles:
    @pytest.mark.parametrize("status", STATUSES)
    def test_names_a_result_file_that_is_not_archived(
        self, lake: ResultLake, status: str
    ) -> None:
        manifest = manifest_document({status: [file_listing(MISSING_KEY)]})
        manifest_key = lake.put_manifest(manifest)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(MISSING_KEY))):
            lake.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize("payload", NOT_UTF8_PAYLOADS)
    def test_names_a_result_file_that_is_not_utf_8(
        self, lake: ResultLake, status: str, payload: bytes
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(status, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize("payload", NOT_JSON_PAYLOADS)
    def test_names_a_result_file_that_is_not_json(
        self, lake: ResultLake, status: str, payload: bytes
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(status, payload)

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize("document", NOT_AN_ARRAY_DOCUMENTS)
    def test_names_a_result_file_that_is_not_a_json_array(
        self, lake: ResultLake, status: str, document: object
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(
            status, json_bytes(document)
        )

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    @pytest.mark.parametrize("entries", ENTRY_LISTS_WITH_A_BAD_ENTRY)
    def test_names_a_result_file_with_an_entry_that_is_not_an_object(
        self, lake: ResultLake, status: str, entries: list[object]
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(
            status, json_bytes(entries)
        )

        with pytest.raises(RunSummaryError, match=re.escape(lake.uri_of(result_key))):
            lake.tally(manifest_key)

    def test_names_the_result_file_rather_than_the_manifest(
        self, lake: ResultLake
    ) -> None:
        manifest_key, result_key = lake.put_run_with_result_file(SUCCEEDED, b"[")

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(manifest_key)

        assert lake.uri_of(result_key) in str(raised.value)

    def test_bounds_the_message_for_a_very_long_file_name(
        self, lake: ResultLake
    ) -> None:
        long_key = "k" * (MAXIMUM_MESSAGE_LENGTH * 2)
        manifest_key = lake.put_manifest(
            manifest_document({SUCCEEDED: [file_listing(long_key)]})
        )

        with pytest.raises(RunSummaryError) as raised:
            lake.tally(manifest_key)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH


class TestTallyProperties:
    @settings(max_examples=40, deadline=None)
    @given(
        outcomes=st.lists(st.sampled_from(OUTCOME_NAMES), max_size=12),
        failed=st.integers(min_value=0, max_value=5),
        pending=st.integers(min_value=0, max_value=5),
    )
    def test_counts_exactly_what_the_manifest_lists(
        self, outcomes: list[str], failed: int, pending: int
    ) -> None:
        lake = new_lake()

        tally = lake.tally_run(
            succeeded=[succeeded_entry(name) for name in outcomes],
            failed=[failed_entry()] * failed,
            pending=[pending_entry()] * pending,
        )

        assert tally.succeeded == len(outcomes)
        assert tally.failed == failed + pending
        assert dict(tally.outcomes) == dict(Counter(outcomes))
        assert list(tally.outcomes) == sorted(tally.outcomes)

    @settings(max_examples=40, deadline=None)
    @given(entries=st.lists(st.sampled_from(OUTCOME_NAMES), min_size=1, max_size=12))
    def test_counts_as_many_outcomes_as_there_are_succeeded_entries(
        self, entries: list[str]
    ) -> None:
        lake = new_lake()

        tally = lake.tally_run(succeeded=[succeeded_entry(name) for name in entries])

        assert sum(tally.outcomes.values()) == tally.succeeded


class TestRunStatus:
    @pytest.mark.parametrize(
        ("status", "text"),
        [
            (RunStatus.SUCCEEDED, "succeeded"),
            (RunStatus.ITEMS_FAILED, "itemsFailed"),
            (RunStatus.MAP_FAILED, "mapFailed"),
        ],
    )
    def test_serializes_as_the_status_text_the_state_machine_reads(
        self, status: RunStatus, text: str
    ) -> None:
        assert json.dumps({"status": status}) == json.dumps({"status": text})
