import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.domain.layout import S3Location
from crawlio.handlers.bounded_error import MAXIMUM_MESSAGE_LENGTH
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION
from crawlio.handlers.reconcile import ReconcileHandlers
from crawlio.handlers.run_summary import (
    MAXIMUM_RESULT_FILE_BYTES,
    MapRunResults,
    MapRunTally,
    ResultFileTooLarge,
    RunSummaryError,
)
from crawlio.handlers.runtime import CrawlioRuntime
from hypothesis import given, settings
from hypothesis import strategies as st

from .runtime_fixtures import DATABASE, INVENTORY, inventory_config, new_memory_ports
from .test_run_summary import (
    BUCKET,
    FAILED,
    MANIFEST_NAME,
    MAP_RUN_ARN,
    PENDING,
    RESULT_BUCKET,
    RUN_PREFIX,
    STATUSES,
    SUCCEEDED,
    ResultLake,
    failed_entry,
    file_listing,
    json_bytes,
    manifest_document,
    pending_entry,
    succeeded_entry,
)
from .test_summarize_run import STARTED_AT

RECONCILE_LOGGER = "crawlio.handlers.reconcile"
SUMMARIZED_MESSAGE = "reconcile run summarized"
EXECUTION_ARN = "arn:aws:states:us-east-1:123456789012:execution:reconcile-table:run-1"
SMALL_CAP = 4_096
OVER_THE_CAP = SMALL_CAP + 1
LISTED_SIZE = 123_456
ACTUAL_SIZE = SMALL_CAP + 777
OVER_THE_DEFAULT_LIMIT = MAXIMUM_RESULT_FILE_BYTES + 1
ROOMY_CAP = 1_000_000
ROOMY_LISTED_SIZE = 2_345_678
UNCHECKED_RESULTS: Callable[..., MapRunResults] = MapRunResults
ENTRY_BUILDERS: dict[str, Callable[[], dict[str, object]]] = {
    SUCCEEDED: succeeded_entry,
    FAILED: failed_entry,
    PENDING: pending_entry,
}
EXPECTED_TALLIES = {
    SUCCEEDED: MapRunTally(succeeded=1, failed=0, outcomes={"registered": 1}),
    FAILED: MapRunTally(succeeded=0, failed=1, outcomes={}),
    PENDING: MapRunTally(succeeded=0, failed=1, outcomes={}),
}

OVER_THE_CAP_SIZES = [
    pytest.param(OVER_THE_CAP, id="one-byte-over"),
    pytest.param(10**12, id="a-terabyte"),
    pytest.param(10**30, id="beyond-any-file"),
    pytest.param(10**400, id="beyond-float-range"),
]

SIZES_WITHIN_THE_CAP = [
    pytest.param(0, id="zero"),
    pytest.param(1, id="one-byte"),
    pytest.param(SMALL_CAP - 1, id="one-byte-under"),
    pytest.param(SMALL_CAP, id="exactly-the-cap"),
]

INVALID_SIZES = [
    pytest.param(-1, id="negative"),
    pytest.param(-(10**30), id="hugely-negative"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
    pytest.param(1.0, id="whole-float"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param(10.0, id="integral-float"),
    pytest.param(float(SMALL_CAP), id="integral-float-equal-to-the-cap"),
    pytest.param(1e30, id="huge-float"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param(float("nan"), id="not-a-number"),
    pytest.param("1024", id="numeric-string"),
    pytest.param("large", id="string"),
    pytest.param(None, id="null"),
    pytest.param([1_024], id="list"),
    pytest.param({"bytes": 1_024}, id="object"),
]

INVALID_CAPS = [
    pytest.param(-1, id="negative"),
    pytest.param(-(10**30), id="hugely-negative"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
    pytest.param(4096.0, id="integral-float"),
    pytest.param(1.5, id="fractional-float"),
    pytest.param("4096", id="numeric-string"),
    pytest.param(None, id="null"),
]

MULTIBYTE_CHARACTERS = [
    pytest.param("é", id="two-bytes"),
    pytest.param("€", id="three-bytes"),
    pytest.param("😀", id="four-bytes"),
]

OBJECT_KEY_LENGTHS = [
    pytest.param(900, id="uri-nearly-fills-the-message"),
    pytest.param(1_024, id="longest-object-key"),
    pytest.param(100_000, id="far-beyond-any-object-key"),
]

OVERSIZED_UNREADABLE_PAYLOADS = [
    pytest.param(b"\xff" * OVER_THE_CAP, id="not-utf-8"),
    pytest.param(b"x" * OVER_THE_CAP, id="not-json"),
    pytest.param(b"[" * OVER_THE_CAP, id="unclosed-array"),
    pytest.param(b"[" * 100_000 + b"]" * 100_000, id="deeply-nested-array"),
    pytest.param(b" " * OVER_THE_CAP, id="only-whitespace"),
]


def padded_to(length: int, document: object) -> bytes:
    content = json_bytes(document)
    assert len(content) <= length

    return content + b" " * (length - len(content))


def readable_payload(status: str) -> bytes:
    return json_bytes([ENTRY_BUILDERS[status]()])


def padded_payload(status: str, length: int) -> bytes:
    return padded_to(length, [ENTRY_BUILDERS[status]()])


def listing_without_size(key: str) -> dict[str, object]:
    return {"Key": key}


def unicode_json(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False).encode()


def result_file_with_note(note: str) -> list[dict[str, object]]:
    return [{**succeeded_entry(), "Note": note}]


def manifest_with_note(note: str, key: str) -> dict[str, object]:
    listings = {SUCCEEDED: [listing_without_size(key)]}

    return {**manifest_document(listings), "Note": note}


def multibyte_payload(
    byte_length: int, character: str, document: Callable[[str], object]
) -> bytes:
    bare_length = len(unicode_json(document("")))
    repeats, remainder = divmod(byte_length - bare_length, len(character.encode()))
    payload = unicode_json(document(character * repeats)) + b" " * remainder
    assert len(payload) == byte_length
    assert len(payload.decode()) <= SMALL_CAP

    return payload


def long_key_name(length: int) -> str:
    return f"{RUN_PREFIX}{'k' * length}.json"


def summary_event(manifest_key: str) -> dict[str, object]:
    return {
        "database": DATABASE,
        "table": INVENTORY,
        "apply": True,
        "scope": "all",
        "executionArn": EXECUTION_ARN,
        "startedAt": STARTED_AT,
        "result": {
            "MapRunArn": MAP_RUN_ARN,
            "ResultWriterDetails": {"Bucket": BUCKET, "Key": manifest_key},
        },
    }


def summarized_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == RECONCILE_LOGGER and record.getMessage() == SUMMARIZED_MESSAGE
    ]


class ReadRecordingArchive(InMemoryArchive):
    def __init__(self, location: S3Location) -> None:
        super().__init__(location)
        self.reads: list[str] = []

    def get(self, uri: str) -> bytes:
        self.reads.append(uri)

        return super().get(uri)


class ArchivedRun:
    def __init__(self) -> None:
        self.archive = ReadRecordingArchive(DEFAULT_ARCHIVE_LOCATION)
        self.lake = ResultLake(self.archive)
        self._stored_files = 0

    @property
    def reads(self) -> list[str]:
        return self.archive.reads

    def uri_of(self, key: str) -> str:
        return self.lake.uri_of(key)

    def store(self, status: str, payload: bytes) -> str:
        self._stored_files += 1

        return self.lake.put(f"{RUN_PREFIX}{status}_{self._stored_files}.json", payload)

    def store_manifest(self, listings: Mapping[str, Sequence[object]]) -> str:
        return self.lake.put_manifest(manifest_document(listings))

    def store_listed(self, status: str, size: int) -> str:
        key = self.store(status, readable_payload(status))

        return self.store_manifest({status: [file_listing(key, size)]})

    def tally(
        self, manifest_key: str, maximum_file_bytes: int = SMALL_CAP
    ) -> MapRunTally:
        results = MapRunResults(self.archive, maximum_file_bytes=maximum_file_bytes)

        return results.tally(BUCKET, manifest_key)

    def tally_by_default(self, manifest_key: str) -> MapRunTally:
        return MapRunResults(self.archive).tally(BUCKET, manifest_key)

    def default_handlers(self) -> ReconcileHandlers:
        return ReconcileHandlers(self._runtime())

    def capped_handlers(self, maximum_file_bytes: int) -> ReconcileHandlers:
        results = MapRunResults(self.archive, maximum_file_bytes=maximum_file_bytes)

        return ReconcileHandlers(self._runtime(), results=results)

    def _runtime(self) -> CrawlioRuntime:
        memory = new_memory_ports()
        memory.archive = self.archive

        return memory.runtime(inventory_config(), False)


@pytest.fixture
def run() -> ArchivedRun:
    return ArchivedRun()


class TestListedSizeAboveTheCap:
    @pytest.mark.parametrize("size", OVER_THE_CAP_SIZES)
    @pytest.mark.parametrize("status", STATUSES)
    def test_rejects_a_listing_whose_size_is_above_the_cap(
        self, run: ArchivedRun, status: str, size: int
    ) -> None:
        manifest_key = run.store_listed(status, size)

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

    def test_reports_it_as_a_run_summary_error(self, run: ArchivedRun) -> None:
        manifest_key = run.store_listed(SUCCEEDED, OVER_THE_CAP)

        with pytest.raises(RunSummaryError) as raised:
            run.tally(manifest_key)

        assert isinstance(raised.value, ResultFileTooLarge)

    def test_names_the_file_the_listed_size_and_the_limit(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest({SUCCEEDED: [file_listing(key, LISTED_SIZE)]})

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        message = str(raised.value)
        assert run.uri_of(key) in message
        assert str(LISTED_SIZE) in message
        assert str(SMALL_CAP) in message

    def test_says_the_run_is_too_large_to_summarize_in_memory(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.store_listed(SUCCEEDED, OVER_THE_CAP)

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        assert "too large to summarize in memory" in str(raised.value)

    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_no_result_file_when_only_the_manifest_lists_one_above_the_cap(
        self, run: ArchivedRun, status: str
    ) -> None:
        manifest_key = run.store_listed(status, OVER_THE_CAP)

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    def test_reads_no_result_file_when_a_listing_above_the_cap_follows_readable_ones(
        self, run: ArchivedRun
    ) -> None:
        readable = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        oversized = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [
                    file_listing(readable, 100),
                    file_listing(readable, 100),
                    file_listing(oversized, OVER_THE_CAP),
                ]
            }
        )

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(oversized))):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    @pytest.mark.parametrize("oversized_status", [FAILED, PENDING])
    def test_reads_no_result_file_when_another_status_lists_one_above_the_cap(
        self, run: ArchivedRun, oversized_status: str
    ) -> None:
        readable = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        oversized = run.store(oversized_status, readable_payload(oversized_status))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [file_listing(readable, 100)],
                oversized_status: [file_listing(oversized, OVER_THE_CAP)],
            }
        )

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(oversized))):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    @settings(max_examples=40, deadline=None)
    @given(size=st.integers(min_value=OVER_THE_CAP, max_value=10**15))
    def test_rejects_any_listed_size_above_the_cap(self, size: int) -> None:
        run = ArchivedRun()
        manifest_key = run.store_listed(SUCCEEDED, size)

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]


class TestListedSizeWithinTheCap:
    @pytest.mark.parametrize("size", SIZES_WITHIN_THE_CAP)
    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_a_file_whose_listed_size_is_within_the_cap(
        self, run: ArchivedRun, status: str, size: int
    ) -> None:
        key = run.store(status, readable_payload(status))
        manifest_key = run.store_manifest({status: [file_listing(key, size)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[status]
        assert run.reads == [run.uri_of(manifest_key), run.uri_of(key)]

    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_a_file_whose_size_is_not_listed(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, readable_payload(status))
        manifest_key = run.store_manifest({status: [listing_without_size(key)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[status]
        assert run.reads == [run.uri_of(manifest_key), run.uri_of(key)]

    def test_reads_every_file_of_a_run_that_lists_sizes_up_to_the_cap(
        self, run: ArchivedRun
    ) -> None:
        listings = {
            status: [
                file_listing(run.store(status, readable_payload(status)), SMALL_CAP)
            ]
            for status in STATUSES
        }
        manifest_key = run.store_manifest(listings)

        tally = run.tally(manifest_key)

        assert tally == MapRunTally(succeeded=1, failed=2, outcomes={"registered": 1})

    @settings(max_examples=40, deadline=None)
    @given(size=st.integers(min_value=0, max_value=SMALL_CAP))
    def test_reads_any_listed_size_up_to_the_cap(self, size: int) -> None:
        run = ArchivedRun()
        manifest_key = run.store_listed(SUCCEEDED, size)

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestInvalidListedSize:
    @pytest.mark.parametrize("size", INVALID_SIZES)
    @pytest.mark.parametrize("status", STATUSES)
    def test_rejects_a_size_that_is_not_a_non_negative_integer(
        self, run: ArchivedRun, status: str, size: object
    ) -> None:
        key = run.store(status, readable_payload(status))
        manifest_key = run.store_manifest({status: [{"Key": key, "Size": size}]})

        with pytest.raises(RunSummaryError) as raised:
            run.tally(manifest_key)

        assert not isinstance(raised.value, ResultFileTooLarge)
        assert run.uri_of(manifest_key) in str(raised.value)
        assert "Size" in str(raised.value)

    @pytest.mark.parametrize("size", INVALID_SIZES)
    def test_reads_no_result_file_when_a_later_listing_has_an_invalid_size(
        self, run: ArchivedRun, size: object
    ) -> None:
        readable = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        invalid = run.store(FAILED, readable_payload(FAILED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [file_listing(readable, 100)],
                FAILED: [{"Key": invalid, "Size": size}],
            }
        )

        with pytest.raises(RunSummaryError):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]


class TestPayloadAboveTheCap:
    @pytest.mark.parametrize("excess", [1, 2, 1_000])
    @pytest.mark.parametrize("status", STATUSES)
    def test_rejects_a_file_larger_than_its_understated_listed_size(
        self, run: ArchivedRun, status: str, excess: int
    ) -> None:
        key = run.store(status, padded_payload(status, SMALL_CAP + excess))
        manifest_key = run.store_manifest({status: [file_listing(key, 10)]})

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    def test_rejects_a_file_larger_than_the_cap_when_its_size_is_not_listed(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, padded_payload(status, OVER_THE_CAP))
        manifest_key = run.store_manifest({status: [listing_without_size(key)]})

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

    def test_names_the_file_its_actual_size_and_the_limit(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, ACTUAL_SIZE))
        manifest_key = run.store_manifest({SUCCEEDED: [file_listing(key, 10)]})

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        message = str(raised.value)
        assert run.uri_of(key) in message
        assert str(ACTUAL_SIZE) in message
        assert str(SMALL_CAP) in message

    @pytest.mark.parametrize("payload", OVERSIZED_UNREADABLE_PAYLOADS)
    def test_rejects_an_oversized_file_before_decoding_or_parsing_it(
        self, run: ArchivedRun, payload: bytes
    ) -> None:
        key = run.store(SUCCEEDED, payload)
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(key))):
            run.tally(manifest_key)

    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_a_file_whose_actual_size_is_exactly_the_cap(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, padded_payload(status, SMALL_CAP))
        manifest_key = run.store_manifest({status: [listing_without_size(key)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[status]

    def test_reads_a_file_larger_than_its_listed_size_while_it_fits_the_cap(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, SMALL_CAP))
        manifest_key = run.store_manifest({SUCCEEDED: [file_listing(key, 10)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]

    def test_stops_reading_at_the_first_file_above_the_cap(
        self, run: ArchivedRun
    ) -> None:
        before = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        oversized = run.store(SUCCEEDED, padded_payload(SUCCEEDED, OVER_THE_CAP))
        after = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        failed = run.store(FAILED, readable_payload(FAILED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [
                    listing_without_size(before),
                    listing_without_size(oversized),
                    listing_without_size(after),
                ],
                FAILED: [listing_without_size(failed)],
            }
        )

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [
            run.uri_of(manifest_key),
            run.uri_of(before),
            run.uri_of(oversized),
        ]

    @settings(max_examples=40, deadline=None)
    @given(length=st.integers(min_value=OVER_THE_CAP, max_value=3 * SMALL_CAP))
    def test_rejects_any_actual_size_above_the_cap(self, length: int) -> None:
        run = ArchivedRun()
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, length))
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

    @settings(max_examples=40, deadline=None)
    @given(length=st.integers(min_value=1_000, max_value=SMALL_CAP))
    def test_reads_any_actual_size_up_to_the_cap(self, length: int) -> None:
        run = ArchivedRun()
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, length))
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestManifestAboveTheCap:
    @pytest.mark.parametrize("excess", [1, 2, 1_000])
    def test_rejects_a_manifest_larger_than_the_cap(
        self, run: ArchivedRun, excess: int
    ) -> None:
        manifest_key = run.lake.put(
            MANIFEST_NAME, padded_to(SMALL_CAP + excess, manifest_document({}))
        )

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

    def test_names_the_manifest_its_actual_size_and_the_limit(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.lake.put(
            MANIFEST_NAME, padded_to(ACTUAL_SIZE, manifest_document({}))
        )

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        message = str(raised.value)
        assert run.uri_of(manifest_key) in message
        assert str(ACTUAL_SIZE) in message
        assert str(SMALL_CAP) in message

    @pytest.mark.parametrize("payload", OVERSIZED_UNREADABLE_PAYLOADS)
    def test_rejects_an_oversized_manifest_before_decoding_or_parsing_it(
        self, run: ArchivedRun, payload: bytes
    ) -> None:
        manifest_key = run.lake.put(MANIFEST_NAME, payload)

        with pytest.raises(
            ResultFileTooLarge, match=re.escape(run.uri_of(manifest_key))
        ):
            run.tally(manifest_key)

    def test_rejects_a_manifest_that_lists_more_files_than_the_cap_allows(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        listings = [file_listing(key, 100)] * 200
        manifest_key = run.store_manifest({SUCCEEDED: listings})

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    def test_reads_a_manifest_whose_size_is_exactly_the_cap(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest = manifest_document({SUCCEEDED: [file_listing(key, 100)]})
        manifest_key = run.lake.put(MANIFEST_NAME, padded_to(SMALL_CAP, manifest))

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]

    def test_reads_a_manifest_one_byte_under_the_cap(self, run: ArchivedRun) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest = manifest_document({SUCCEEDED: [file_listing(key, 100)]})
        manifest_key = run.lake.put(MANIFEST_NAME, padded_to(SMALL_CAP - 1, manifest))

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestDefaultLimit:
    def test_rejects_a_listing_one_byte_above_the_default_limit_without_reading_it(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.store_listed(SUCCEEDED, OVER_THE_DEFAULT_LIMIT)

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally_by_default(manifest_key)

        assert str(OVER_THE_DEFAULT_LIMIT) in str(raised.value)
        assert str(MAXIMUM_RESULT_FILE_BYTES) in str(raised.value)
        assert run.reads == [run.uri_of(manifest_key)]

    def test_reads_a_listing_exactly_at_the_default_limit(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.store_listed(SUCCEEDED, MAXIMUM_RESULT_FILE_BYTES)

        tally = run.tally_by_default(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]

    def test_reads_a_file_larger_than_the_small_test_cap_by_default(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, OVER_THE_CAP))
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        tally = run.tally_by_default(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestSummarizeRunWithAFileAboveTheCap:
    def test_propagates_the_error_for_a_listing_above_the_default_limit(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, OVER_THE_DEFAULT_LIMIT)]}
        )
        handlers = run.default_handlers()

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(key))):
            handlers.summarize_run(summary_event(manifest_key))

        assert run.reads == [run.uri_of(manifest_key)]

    def test_propagates_the_error_for_a_listing_above_an_injected_cap(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.store_listed(FAILED, OVER_THE_CAP)
        handlers = run.capped_handlers(SMALL_CAP)

        with pytest.raises(ResultFileTooLarge):
            handlers.summarize_run(summary_event(manifest_key))

        assert run.reads == [run.uri_of(manifest_key)]

    def test_propagates_the_error_for_a_file_that_is_larger_than_listed(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, OVER_THE_CAP))
        manifest_key = run.store_manifest({SUCCEEDED: [file_listing(key, 10)]})
        handlers = run.capped_handlers(SMALL_CAP)

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(key))):
            handlers.summarize_run(summary_event(manifest_key))

    def test_propagates_the_error_for_a_manifest_above_the_cap(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.lake.put(
            MANIFEST_NAME, padded_to(OVER_THE_CAP, manifest_document({}))
        )
        handlers = run.capped_handlers(SMALL_CAP)

        with pytest.raises(
            ResultFileTooLarge, match=re.escape(run.uri_of(manifest_key))
        ):
            handlers.summarize_run(summary_event(manifest_key))

    def test_propagates_a_rejected_size_as_a_run_summary_error(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest({SUCCEEDED: [{"Key": key, "Size": -1}]})
        handlers = run.default_handlers()

        with pytest.raises(RunSummaryError, match="Size"):
            handlers.summarize_run(summary_event(manifest_key))

        assert run.reads == [run.uri_of(manifest_key)]

    @pytest.mark.parametrize(
        "listing_size, payload_length",
        [
            pytest.param(OVER_THE_CAP, SMALL_CAP, id="listed-above-the-cap"),
            pytest.param(10, OVER_THE_CAP, id="actual-above-the-cap"),
        ],
    )
    def test_logs_nothing_as_summarized(
        self,
        run: ArchivedRun,
        caplog: pytest.LogCaptureFixture,
        listing_size: int,
        payload_length: int,
    ) -> None:
        caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, payload_length))
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, listing_size)]}
        )
        handlers = run.capped_handlers(SMALL_CAP)

        with pytest.raises(ResultFileTooLarge):
            handlers.summarize_run(summary_event(manifest_key))

        assert summarized_records(caplog) == []

    def test_still_summarizes_a_run_whose_files_fit_the_cap(
        self, run: ArchivedRun, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
        manifest_key = run.store_listed(SUCCEEDED, SMALL_CAP)
        handlers = run.capped_handlers(SMALL_CAP)

        response = handlers.summarize_run(summary_event(manifest_key))

        assert response["status"] == "succeeded"
        assert response["succeeded"] == 1
        assert len(summarized_records(caplog)) == 1

    @pytest.mark.parametrize(
        "readable_status, oversized_status",
        [(SUCCEEDED, FAILED), (SUCCEEDED, PENDING), (FAILED, PENDING)],
    )
    def test_reports_no_partial_counts_when_a_later_file_is_too_large(
        self,
        run: ArchivedRun,
        caplog: pytest.LogCaptureFixture,
        readable_status: str,
        oversized_status: str,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        readable = run.store(readable_status, readable_payload(readable_status))
        oversized = run.store(
            oversized_status, padded_payload(oversized_status, OVER_THE_CAP)
        )
        manifest_key = run.store_manifest(
            {
                readable_status: [listing_without_size(readable)],
                oversized_status: [listing_without_size(oversized)],
            }
        )
        handlers = run.capped_handlers(SMALL_CAP)

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(oversized))):
            handlers.summarize_run(summary_event(manifest_key))

        counted = [
            record
            for record in caplog.records
            if hasattr(record, "succeeded") or hasattr(record, "failed")
        ]
        assert run.reads == [
            run.uri_of(manifest_key),
            run.uri_of(readable),
            run.uri_of(oversized),
        ]
        assert counted == []


class TestInvalidMaximumFileBytes:
    @pytest.mark.parametrize("cap", INVALID_CAPS)
    def test_rejects_a_cap_that_is_not_a_non_negative_integer(
        self, cap: object
    ) -> None:
        archive = InMemoryArchive(DEFAULT_ARCHIVE_LOCATION)

        with pytest.raises(RunSummaryError):
            UNCHECKED_RESULTS(archive, maximum_file_bytes=cap)


class TestTinyCaps:
    @pytest.mark.parametrize(
        "cap, payload",
        [pytest.param(0, b"{", id="zero"), pytest.param(1, b"{}", id="one")],
    )
    def test_rejects_a_manifest_one_byte_above_the_cap_before_parsing_it(
        self, run: ArchivedRun, cap: int, payload: bytes
    ) -> None:
        manifest_key = run.lake.put(MANIFEST_NAME, payload)

        with pytest.raises(
            ResultFileTooLarge, match=re.escape(run.uri_of(manifest_key))
        ):
            run.tally(manifest_key, maximum_file_bytes=cap)

    @pytest.mark.parametrize(
        "cap, payload",
        [pytest.param(0, b"", id="zero"), pytest.param(1, b"1", id="one")],
    )
    def test_reads_a_manifest_of_exactly_the_cap(
        self, run: ArchivedRun, cap: int, payload: bytes
    ) -> None:
        manifest_key = run.lake.put(MANIFEST_NAME, payload)

        with pytest.raises(RunSummaryError) as raised:
            run.tally(manifest_key, maximum_file_bytes=cap)

        assert not isinstance(raised.value, ResultFileTooLarge)
        assert run.uri_of(manifest_key) in str(raised.value)

    def test_rejects_every_real_manifest_when_the_cap_is_zero(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.store_listed(SUCCEEDED, 0)

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key, maximum_file_bytes=0)

        assert run.reads == [run.uri_of(manifest_key)]


class TestListedSizeEqualToTheCap:
    @pytest.mark.parametrize("status", STATUSES)
    def test_rejects_a_file_above_the_cap_whose_listed_size_is_exactly_the_cap(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, padded_payload(status, OVER_THE_CAP))
        manifest_key = run.store_manifest({status: [file_listing(key, SMALL_CAP)]})

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(key))):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key), run.uri_of(key)]

    @pytest.mark.parametrize("status", STATUSES)
    def test_reads_a_file_of_exactly_the_cap_whose_listed_size_is_exactly_the_cap(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, padded_payload(status, SMALL_CAP))
        manifest_key = run.store_manifest({status: [file_listing(key, SMALL_CAP)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[status]


class TestListedSizeBeyondWhatJsonParses:
    def test_names_a_listed_size_with_more_digits_than_json_parses(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        document = json_bytes(manifest_document({SUCCEEDED: [file_listing(key, 0)]}))
        manifest_key = run.lake.put(
            MANIFEST_NAME, document.replace(b'"Size": 0', b'"Size": ' + b"9" * 5_000)
        )

        with pytest.raises(RunSummaryError, match=re.escape(run.uri_of(manifest_key))):
            run.tally(manifest_key, maximum_file_bytes=ROOMY_CAP)

        assert run.reads == [run.uri_of(manifest_key)]


class TestDuplicateListings:
    def test_reads_no_file_when_a_later_listing_of_the_same_key_is_above_the_cap(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, 100), file_listing(key, OVER_THE_CAP)]}
        )

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(key))):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    @pytest.mark.parametrize("oversized_status", [FAILED, PENDING])
    def test_reads_no_file_when_another_status_lists_the_same_key_above_the_cap(
        self, run: ArchivedRun, oversized_status: str
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [file_listing(key, 100)],
                oversized_status: [file_listing(key, OVER_THE_CAP)],
            }
        )

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    def test_stops_at_the_first_read_of_a_file_above_the_cap_listed_twice(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, padded_payload(SUCCEEDED, OVER_THE_CAP))
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, 10), file_listing(key, 10)]}
        )

        with pytest.raises(ResultFileTooLarge):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key), run.uri_of(key)]

    @pytest.mark.parametrize("status", [SUCCEEDED, FAILED, PENDING])
    def test_counts_a_file_of_exactly_the_cap_once_for_each_listing(
        self, run: ArchivedRun, status: str
    ) -> None:
        key = run.store(status, padded_payload(status, SMALL_CAP))
        listing = file_listing(key, SMALL_CAP)
        manifest_key = run.store_manifest({status: [listing, listing]})

        tally = run.tally(manifest_key)

        expected = EXPECTED_TALLIES[status]
        assert tally.succeeded == 2 * expected.succeeded
        assert tally.failed == 2 * expected.failed
        assert run.reads == [run.uri_of(manifest_key), run.uri_of(key), run.uri_of(key)]


class TestListingsThatAreNotRead:
    def test_names_the_cap_rather_than_a_missing_file_listed_before_a_file_above_it(
        self, run: ArchivedRun
    ) -> None:
        missing = f"{RUN_PREFIX}missing.json"
        oversized = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [
                    file_listing(missing, 100),
                    file_listing(oversized, OVER_THE_CAP),
                ]
            }
        )

        with pytest.raises(ResultFileTooLarge, match=re.escape(run.uri_of(oversized))):
            run.tally(manifest_key)

        assert run.reads == [run.uri_of(manifest_key)]

    def test_ignores_a_listing_above_the_cap_under_another_status(
        self, run: ArchivedRun
    ) -> None:
        counted = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {
                SUCCEEDED: [listing_without_size(counted)],
                "ABORTED": [file_listing(f"{RUN_PREFIX}aborted.json", OVER_THE_CAP)],
            }
        )

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]
        assert run.reads == [run.uri_of(manifest_key), run.uri_of(counted)]

    def test_names_the_destination_bucket_of_the_listed_file(
        self, run: ArchivedRun
    ) -> None:
        key = f"{RUN_PREFIX}part.json"
        document = manifest_document(
            {SUCCEEDED: [file_listing(key, OVER_THE_CAP)]}, RESULT_BUCKET
        )
        manifest_key = run.lake.put_manifest(document)

        with pytest.raises(
            ResultFileTooLarge, match=re.escape(f"s3://{RESULT_BUCKET}/{key}")
        ):
            run.tally(manifest_key)

    def test_summarizes_a_run_that_fits_after_rejecting_one_that_does_not(
        self, run: ArchivedRun
    ) -> None:
        results = MapRunResults(run.archive, maximum_file_bytes=SMALL_CAP)
        rejected_key = run.store_listed(SUCCEEDED, OVER_THE_CAP)
        with pytest.raises(ResultFileTooLarge):
            results.tally(BUCKET, rejected_key)
        accepted_key = run.store_listed(SUCCEEDED, SMALL_CAP)

        tally = results.tally(BUCKET, accepted_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestManifestListingItself:
    def test_rejects_a_self_listing_whose_size_is_above_the_cap_without_rereading(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.lake.put(MANIFEST_NAME, b"")
        document = manifest_document({SUCCEEDED: [file_listing(manifest_key, 1_000)]})
        run.lake.put(MANIFEST_NAME, json_bytes(document))

        with pytest.raises(
            ResultFileTooLarge, match=re.escape(run.uri_of(manifest_key))
        ):
            run.tally(manifest_key, maximum_file_bytes=500)

        assert run.reads == [run.uri_of(manifest_key)]

    def test_names_the_manifest_when_it_lists_itself_at_exactly_the_cap(
        self, run: ArchivedRun
    ) -> None:
        manifest_key = run.lake.put(MANIFEST_NAME, b"")
        document = manifest_document(
            {SUCCEEDED: [file_listing(manifest_key, SMALL_CAP)]}
        )
        run.lake.put(MANIFEST_NAME, padded_to(SMALL_CAP, document))

        with pytest.raises(RunSummaryError) as raised:
            run.tally(manifest_key)

        assert not isinstance(raised.value, ResultFileTooLarge)
        assert run.uri_of(manifest_key) in str(raised.value)
        assert "array" in str(raised.value)
        assert run.reads == [run.uri_of(manifest_key)] * 2


class TestMultiByteContent:
    @pytest.mark.parametrize("character", MULTIBYTE_CHARACTERS)
    def test_rejects_a_result_file_whose_bytes_but_not_characters_are_above_the_cap(
        self, run: ArchivedRun, character: str
    ) -> None:
        payload = multibyte_payload(OVER_THE_CAP, character, result_file_with_note)
        key = run.store(SUCCEEDED, payload)
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        assert run.uri_of(key) in str(raised.value)
        assert str(OVER_THE_CAP) in str(raised.value)

    @pytest.mark.parametrize("character", MULTIBYTE_CHARACTERS)
    def test_reads_a_result_file_whose_bytes_are_exactly_the_cap(
        self, run: ArchivedRun, character: str
    ) -> None:
        payload = multibyte_payload(SMALL_CAP, character, result_file_with_note)
        key = run.store(SUCCEEDED, payload)
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]

    @pytest.mark.parametrize("character", MULTIBYTE_CHARACTERS)
    def test_rejects_a_manifest_whose_bytes_but_not_characters_are_above_the_cap(
        self, run: ArchivedRun, character: str
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        payload = multibyte_payload(
            OVER_THE_CAP, character, lambda note: manifest_with_note(note, key)
        )
        manifest_key = run.lake.put(MANIFEST_NAME, payload)

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key)

        assert run.uri_of(manifest_key) in str(raised.value)
        assert str(OVER_THE_CAP) in str(raised.value)
        assert run.reads == [run.uri_of(manifest_key)]

    @pytest.mark.parametrize("character", MULTIBYTE_CHARACTERS)
    def test_reads_a_manifest_whose_bytes_are_exactly_the_cap(
        self, run: ArchivedRun, character: str
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        payload = multibyte_payload(
            SMALL_CAP, character, lambda note: manifest_with_note(note, key)
        )
        manifest_key = run.lake.put(MANIFEST_NAME, payload)

        tally = run.tally(manifest_key)

        assert tally == EXPECTED_TALLIES[SUCCEEDED]


class TestBoundedMessages:
    @pytest.mark.parametrize("length", OBJECT_KEY_LENGTHS)
    def test_bounds_the_message_for_a_listing_with_a_long_key(
        self, run: ArchivedRun, length: int
    ) -> None:
        key = long_key_name(length)
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, ROOMY_LISTED_SIZE)]}
        )

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key, maximum_file_bytes=ROOMY_CAP)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH

    @pytest.mark.parametrize("length", OBJECT_KEY_LENGTHS)
    def test_keeps_the_size_the_limit_and_the_reason_for_a_listing_with_a_long_key(
        self, run: ArchivedRun, length: int
    ) -> None:
        key = long_key_name(length)
        manifest_key = run.store_manifest(
            {SUCCEEDED: [file_listing(key, ROOMY_LISTED_SIZE)]}
        )

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key, maximum_file_bytes=ROOMY_CAP)

        message = str(raised.value)
        assert str(ROOMY_LISTED_SIZE) in message
        assert str(ROOMY_CAP) in message
        assert "too large to summarize in memory" in message

    @pytest.mark.parametrize("length", [900, 1_024])
    def test_keeps_the_size_the_limit_and_the_reason_for_a_file_with_a_long_key(
        self, run: ArchivedRun, length: int
    ) -> None:
        payload = padded_payload(SUCCEEDED, ROOMY_CAP + 1)
        key = run.lake.put(long_key_name(length), payload)
        manifest_key = run.store_manifest({SUCCEEDED: [listing_without_size(key)]})

        with pytest.raises(ResultFileTooLarge) as raised:
            run.tally(manifest_key, maximum_file_bytes=ROOMY_CAP)

        message = str(raised.value)
        assert len(message) <= MAXIMUM_MESSAGE_LENGTH
        assert str(ROOMY_CAP + 1) in message
        assert "too large to summarize in memory" in message

    def test_bounds_the_message_for_an_invalid_size_with_a_huge_value(
        self, run: ArchivedRun
    ) -> None:
        key = run.store(SUCCEEDED, readable_payload(SUCCEEDED))
        manifest_key = run.store_manifest(
            {SUCCEEDED: [{"Key": key, "Size": "x" * 100_000}]}
        )

        with pytest.raises(RunSummaryError) as raised:
            run.tally(manifest_key, maximum_file_bytes=ROOMY_CAP)

        assert len(str(raised.value)) <= MAXIMUM_MESSAGE_LENGTH
