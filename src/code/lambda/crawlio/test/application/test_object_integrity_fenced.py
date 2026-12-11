from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.object_store import sha256_checksum_of
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import (
    FencedInspection,
    FencedRejection,
    ObjectIntegrity,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.file_format import CsvFormat
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved
from crawlio.ports.errors import TransientError

from .application_fixtures import (
    INVENTORY_SCHEMA,
    REGION_LAYOUT,
    partition_key,
    table_contract,
)
from .ingest_fixtures import NOT_PARQUET
from .integrity_fixtures import (
    CHECKSUM,
    DATA,
    ETAG,
    OTHER_CHECKSUM,
    REGION_VALUES,
    ROWS,
    SHA256,
    ObservedObjects,
    Step,
    integrity_contract,
    notified,
)

WRITTEN_AT = datetime(2026, 10, 28, 15, 30, 7, tzinfo=UTC)
LISTED_AT = datetime(2026, 10, 28, 15, 29, 41, tzinfo=UTC)
REWRITTEN_AT = datetime(2026, 10, 28, 15, 45, 12, tzinfo=UTC)

SHA256_CONTRACT = integrity_contract("inventory", SHA256)
ETAG_CONTRACT = integrity_contract("inventory", ETAG)
KEY = partition_key(SHA256_CONTRACT, REGION_VALUES, "part-0.parquet")
EMPTY_KEY = partition_key(SHA256_CONTRACT, REGION_VALUES, "part-1.csv")
NO_BYTES = b""

MODES = [
    pytest.param(SHA256_CONTRACT, id="sha256"),
    pytest.param(ETAG_CONTRACT, id="etag"),
]
INSPECTED_OBJECTS = [
    pytest.param(SHA256_CONTRACT, DATA, id="sha256-readable"),
    pytest.param(SHA256_CONTRACT, NOT_PARQUET, id="sha256-rejected"),
    pytest.param(ETAG_CONTRACT, DATA, id="etag-readable"),
    pytest.param(ETAG_CONTRACT, NOT_PARQUET, id="etag-rejected"),
]


def csv_contract(contract: TableContract) -> TableContract:
    text_contract = table_contract(
        "inventory",
        file_format=CsvFormat(),
        baseline=INVENTORY_SCHEMA,
        layout=REGION_LAYOUT,
    )

    return replace(text_contract, integrity=contract.integrity)


def stamped_objects() -> tuple[ObservedObjects, ManualClock]:
    clock = ManualClock(WRITTEN_AT)

    return ObservedObjects(clock=clock), clock


def integrity_over(objects: ObservedObjects) -> ObjectIntegrity:
    return ObjectIntegrity(objects, InspectorFactory(PyArrowFooterDecoder()))


def version_of(
    contract: TableContract, stored: ObjectVersion, last_modified: datetime | None
) -> ObjectVersion:
    described = stored if contract.integrity is SHA256 else notified(stored)

    return replace(described, last_modified=last_modified)


def store_and_describe(
    contract: TableContract,
    data: bytes,
    last_modified: datetime | None = LISTED_AT,
    key: ObjectKey = KEY,
) -> tuple[ObservedObjects, ObjectVersion]:
    objects, _ = stamped_objects()
    stored = objects.put(key, data, sha256_checksum_of(data))

    return objects, version_of(contract, stored, last_modified)


def rejection_of(
    contract: TableContract, objects: ObservedObjects, version: ObjectVersion
) -> pytest.ExceptionInfo[InspectionError]:
    with pytest.raises(InspectionError) as raised:
        integrity_over(objects).inspect_fenced(contract, version)

    return raised


def plain_rejection_of(
    contract: TableContract, objects: ObservedObjects, version: ObjectVersion
) -> pytest.ExceptionInfo[InspectionError]:
    with pytest.raises(InspectionError) as raised:
        integrity_over(objects).inspect(contract, version)

    return raised


def calls_of_inspection(
    contract: TableContract, data: bytes, *, fenced: bool
) -> ObservedObjects:
    objects, version = store_and_describe(contract, data)
    integrity = integrity_over(objects)
    with suppress(InspectionError):
        if fenced:
            integrity.inspect_fenced(contract, version)
        else:
            integrity.inspect(contract, version)

    return objects


class TestFencedInspectionInSha256Mode:
    def test_returns_what_the_plain_inspection_returns(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, DATA)
        integrity = integrity_over(objects)

        fenced = integrity.inspect_fenced(SHA256_CONTRACT, version)

        assert isinstance(fenced, FencedInspection)
        assert fenced.result == integrity.inspect(SHA256_CONTRACT, version)
        assert fenced.result.schema == INVENTORY_SCHEMA
        assert fenced.result.record_count == RecordCount.exact(ROWS)

    def test_reports_the_last_modified_of_the_version_it_was_given(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, DATA, LISTED_AT)

        fenced = integrity_over(objects).inspect_fenced(SHA256_CONTRACT, version)

        assert fenced.last_modified == LISTED_AT

    def test_reports_the_last_modified_the_identifying_head_stamped(self) -> None:
        objects, _ = stamped_objects()
        stored = objects.put(KEY, DATA, CHECKSUM)
        integrity = integrity_over(objects)
        identified = integrity.identify(SHA256_CONTRACT, notified(stored))

        fenced = integrity.inspect_fenced(SHA256_CONTRACT, identified)

        assert identified.last_modified == WRITTEN_AT
        assert fenced.last_modified == WRITTEN_AT

    def test_keeps_the_identifying_stamp_when_the_object_is_rewritten_identically(
        self,
    ) -> None:
        objects, clock = stamped_objects()
        stored = objects.put(KEY, DATA, CHECKSUM)
        integrity = integrity_over(objects)
        identified = integrity.identify(SHA256_CONTRACT, notified(stored))
        clock.set(REWRITTEN_AT)
        objects.put(KEY, DATA, CHECKSUM)

        fenced = integrity.inspect_fenced(SHA256_CONTRACT, identified)

        assert fenced.last_modified == WRITTEN_AT

    def test_reports_none_when_the_version_has_no_last_modified(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, DATA, None)

        fenced = integrity_over(objects).inspect_fenced(SHA256_CONTRACT, version)

        assert fenced.last_modified is None
        assert fenced.result.record_count == RecordCount.exact(ROWS)

    def test_reports_the_version_last_modified_of_an_object_without_bytes(
        self,
    ) -> None:
        contract = csv_contract(SHA256_CONTRACT)
        objects, version = store_and_describe(contract, NO_BYTES, LISTED_AT, EMPTY_KEY)

        fenced = integrity_over(objects).inspect_fenced(contract, version)

        assert fenced.result.is_empty
        assert fenced.last_modified == LISTED_AT


class TestFencedInspectionInEtagMode:
    def test_returns_what_the_plain_inspection_returns(self) -> None:
        objects, version = store_and_describe(ETAG_CONTRACT, DATA)
        integrity = integrity_over(objects)

        fenced = integrity.inspect_fenced(ETAG_CONTRACT, version)

        assert isinstance(fenced, FencedInspection)
        assert fenced.result == integrity.inspect(ETAG_CONTRACT, version)
        assert fenced.result.schema == INVENTORY_SCHEMA
        assert fenced.result.record_count == RecordCount.exact(ROWS)

    def test_reports_the_last_modified_of_the_object_the_read_opened(self) -> None:
        objects, version = store_and_describe(ETAG_CONTRACT, DATA, LISTED_AT)

        fenced = integrity_over(objects).inspect_fenced(ETAG_CONTRACT, version)

        assert fenced.last_modified == WRITTEN_AT

    def test_reports_the_last_modified_of_the_read_when_the_version_has_none(
        self,
    ) -> None:
        objects, version = store_and_describe(ETAG_CONTRACT, DATA, None)

        fenced = integrity_over(objects).inspect_fenced(ETAG_CONTRACT, version)

        assert fenced.last_modified == WRITTEN_AT

    def test_reports_the_stamp_of_the_object_as_it_was_read(self) -> None:
        objects, clock = stamped_objects()
        listed = version_of(ETAG_CONTRACT, objects.put(KEY, DATA, CHECKSUM), LISTED_AT)
        clock.set(REWRITTEN_AT)
        objects.put(KEY, DATA, CHECKSUM)

        fenced = integrity_over(objects).inspect_fenced(ETAG_CONTRACT, listed)

        assert fenced.last_modified == REWRITTEN_AT

    def test_falls_back_to_the_version_last_modified_for_an_object_never_read(
        self,
    ) -> None:
        contract = csv_contract(ETAG_CONTRACT)
        objects, version = store_and_describe(contract, NO_BYTES, LISTED_AT, EMPTY_KEY)

        fenced = integrity_over(objects).inspect_fenced(contract, version)

        assert fenced.result.is_empty
        assert Step.READ not in objects.steps_of(EMPTY_KEY)
        assert fenced.last_modified == LISTED_AT

    def test_reports_none_for_an_object_never_read_when_the_version_has_none(
        self,
    ) -> None:
        contract = csv_contract(ETAG_CONTRACT)
        objects, version = store_and_describe(contract, NO_BYTES, None, EMPTY_KEY)

        fenced = integrity_over(objects).inspect_fenced(contract, version)

        assert fenced.result.is_empty
        assert fenced.last_modified is None


class TestFencedRejection:
    @pytest.mark.parametrize("contract", MODES)
    def test_is_raised_as_an_inspection_error(self, contract: TableContract) -> None:
        objects, version = store_and_describe(contract, NOT_PARQUET)

        raised = rejection_of(contract, objects, version)

        assert isinstance(raised.value, FencedRejection)

    @pytest.mark.parametrize("contract", MODES)
    def test_has_the_arguments_and_message_of_the_plain_rejection(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, NOT_PARQUET)

        fenced = rejection_of(contract, objects, version)
        plain = plain_rejection_of(contract, objects, version)

        assert fenced.value.args == plain.value.args
        assert str(fenced.value) == str(plain.value)

    @pytest.mark.parametrize("contract", MODES)
    def test_is_raised_from_the_original_inspection_error(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, NOT_PARQUET)

        raised = rejection_of(contract, objects, version)
        plain = plain_rejection_of(contract, objects, version)

        cause = raised.value.__cause__
        assert isinstance(cause, InspectionError)
        assert not isinstance(cause, FencedRejection)
        assert cause.args == plain.value.args

    def test_carries_the_last_modified_of_the_version_in_sha256_mode(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, NOT_PARQUET, LISTED_AT)

        raised = rejection_of(SHA256_CONTRACT, objects, version)

        assert isinstance(raised.value, FencedRejection)
        assert raised.value.last_modified == LISTED_AT

    def test_carries_none_in_sha256_mode_when_the_version_has_none(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, NOT_PARQUET, None)

        raised = rejection_of(SHA256_CONTRACT, objects, version)

        assert isinstance(raised.value, FencedRejection)
        assert raised.value.last_modified is None

    def test_carries_the_last_modified_of_the_object_the_read_opened_in_etag_mode(
        self,
    ) -> None:
        objects, version = store_and_describe(ETAG_CONTRACT, NOT_PARQUET, LISTED_AT)

        raised = rejection_of(ETAG_CONTRACT, objects, version)

        assert isinstance(raised.value, FencedRejection)
        assert Step.READ in objects.steps_of(KEY)
        assert raised.value.last_modified == WRITTEN_AT

    @pytest.mark.parametrize("contract", MODES)
    def test_falls_back_to_the_version_last_modified_for_an_object_without_bytes(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, NO_BYTES, LISTED_AT)

        raised = rejection_of(contract, objects, version)

        assert isinstance(raised.value, FencedRejection)
        assert Step.READ not in objects.steps_of(KEY)
        assert raised.value.last_modified == LISTED_AT

    @pytest.mark.parametrize("contract", MODES)
    def test_carries_none_for_an_object_without_bytes_when_the_version_has_none(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, NO_BYTES, None)

        raised = rejection_of(contract, objects, version)

        assert isinstance(raised.value, FencedRejection)
        assert raised.value.last_modified is None

    def test_still_heads_the_object_once_after_the_failed_read_in_sha256_mode(
        self,
    ) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, NOT_PARQUET)

        rejection_of(SHA256_CONTRACT, objects, version)

        assert objects.steps_of(KEY) == [Step.READ, Step.CHECKSUM_HEAD]
        assert objects.head_flags() == [True]


class TestFailuresThatAreNotRejections:
    def test_a_checksum_change_takes_precedence_over_a_rejection(self) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, NOT_PARQUET)
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect_fenced(SHA256_CONTRACT, version)

        assert raised.value.key == KEY.key
        assert raised.value.expected_generation == version.generation

    def test_a_checksum_change_after_a_readable_object_is_a_generation_change(
        self,
    ) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, DATA)
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged):
            integrity_over(objects).inspect_fenced(SHA256_CONTRACT, version)

    def test_a_port_error_from_the_head_after_a_rejection_propagates_unwrapped(
        self,
    ) -> None:
        objects, version = store_and_describe(SHA256_CONTRACT, NOT_PARQUET)
        failure = TransientError("head", "SlowDown")
        objects.script_head_failures(failure)

        with pytest.raises(TransientError) as raised:
            integrity_over(objects).inspect_fenced(SHA256_CONTRACT, version)

        assert raised.value is failure

    @pytest.mark.parametrize("contract", MODES)
    def test_an_object_replaced_since_the_version_was_taken_is_a_generation_change(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, DATA)
        objects.put(KEY, NOT_PARQUET, sha256_checksum_of(NOT_PARQUET))

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect_fenced(contract, version)

        assert raised.value.key == KEY.key

    @pytest.mark.parametrize("contract", MODES)
    def test_an_object_removed_since_the_version_was_taken_is_reported_as_removed(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, DATA)
        objects.delete(KEY)

        with pytest.raises(ObjectRemoved) as raised:
            integrity_over(objects).inspect_fenced(contract, version)

        assert raised.value.key == KEY.key


class TestObjectStoreCalls:
    @pytest.mark.parametrize(("contract", "data"), INSPECTED_OBJECTS)
    def test_issues_the_same_calls_as_the_plain_inspection(
        self, contract: TableContract, data: bytes
    ) -> None:
        plain = calls_of_inspection(contract, data, fenced=False)
        fenced = calls_of_inspection(contract, data, fenced=True)

        assert fenced.calls() == plain.calls()
        assert Step.READ in fenced.steps_of(KEY)

    @pytest.mark.parametrize("data", [DATA, NOT_PARQUET])
    def test_sha256_issues_exactly_one_head_after_the_reads(self, data: bytes) -> None:
        objects = calls_of_inspection(SHA256_CONTRACT, data, fenced=True)

        assert objects.steps_of(KEY) == [Step.READ, Step.CHECKSUM_HEAD]
        assert objects.head_flags() == [True]

    @pytest.mark.parametrize("data", [DATA, NOT_PARQUET])
    def test_etag_issues_no_head(self, data: bytes) -> None:
        objects = calls_of_inspection(ETAG_CONTRACT, data, fenced=True)

        assert objects.steps_of(KEY) == [Step.READ]
        assert objects.head_flags() == []


class TestPlainInspection:
    @pytest.mark.parametrize("contract", MODES)
    def test_still_returns_a_plain_inspection_result(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, DATA)

        result = integrity_over(objects).inspect(contract, version)

        assert type(result) is InspectionResult
        assert result.record_count == RecordCount.exact(ROWS)

    @pytest.mark.parametrize("contract", MODES)
    def test_still_raises_the_plain_inspection_error(
        self, contract: TableContract
    ) -> None:
        objects, version = store_and_describe(contract, NOT_PARQUET)

        raised = plain_rejection_of(contract, objects, version)

        assert not isinstance(raised.value, FencedRejection)
