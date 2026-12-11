import pytest
from crawlio.adapters.memory.object_store import InMemoryObjectStore
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.identity import (
    ETAG_GENERATION_PREFIX,
    SHA256_GENERATION_PREFIX,
    VERSION_ID_GENERATION_PREFIX,
    ObjectVersion,
)
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import InspectionError
from crawlio.ports.byte_source import ObjectGenerationChanged

from .application_fixtures import INVENTORY_SCHEMA, partition_key
from .ingest_fixtures import NOT_PARQUET
from .integrity_fixtures import (
    CHECKSUM,
    COMPOSITE_CHECKSUM,
    DATA,
    ETAG,
    OTHER_CHECKSUM,
    OTHER_DATA,
    OTHER_PART_COUNT_CHECKSUM,
    REGION_VALUES,
    ROWS,
    SHA256,
    ObservedObjects,
    Step,
    integrity_contract,
    notified,
    with_checksum,
)

SHA256_CONTRACT = integrity_contract("inventory", SHA256)
ETAG_CONTRACT = integrity_contract("inventory", ETAG)
KEY = partition_key(SHA256_CONTRACT, REGION_VALUES, "part-0.parquet")
UNSTORED = ObjectVersion(KEY, 10, "etag-unstored")
VERSIONED_UNSTORED = ObjectVersion(KEY, 10, "etag-unstored", version_id="version-9")

LACKING_CHECKSUM_CASES = [
    pytest.param(SHA256_CONTRACT, UNSTORED, True, id="sha256-without-checksum"),
    pytest.param(
        SHA256_CONTRACT, with_checksum(UNSTORED), False, id="sha256-with-checksum"
    ),
    pytest.param(
        SHA256_CONTRACT,
        VERSIONED_UNSTORED,
        True,
        id="sha256-versioned-without-checksum",
    ),
    pytest.param(
        SHA256_CONTRACT,
        with_checksum(VERSIONED_UNSTORED),
        False,
        id="sha256-versioned-with-checksum",
    ),
    pytest.param(ETAG_CONTRACT, UNSTORED, False, id="etag-without-checksum"),
    pytest.param(
        ETAG_CONTRACT, with_checksum(UNSTORED), False, id="etag-with-checksum"
    ),
]


def integrity_over(objects: InMemoryObjectStore) -> ObjectIntegrity:
    return ObjectIntegrity(objects, InspectorFactory(PyArrowFooterDecoder()))


class TestIdentifyInSha256Mode:
    def test_describes_the_object_with_the_checksum_it_is_stored_with(self) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA, CHECKSUM)

        identified = integrity_over(objects).identify(SHA256_CONTRACT, notified(stored))

        assert identified.checksum == CHECKSUM
        assert identified.generation == SHA256_GENERATION_PREFIX + CHECKSUM.sha256

    def test_heads_the_object_once_asking_for_its_checksum(self) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA, CHECKSUM)

        integrity_over(objects).identify(SHA256_CONTRACT, notified(stored))

        assert objects.steps_of(KEY) == [Step.CHECKSUM_HEAD]
        assert objects.head_flags() == [True]

    def test_describes_an_object_stored_without_a_checksum_as_having_none(
        self,
    ) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA)

        identified = integrity_over(objects).identify(SHA256_CONTRACT, notified(stored))

        assert identified.checksum is None
        assert identified.generation.startswith(ETAG_GENERATION_PREFIX)

    def test_keeps_the_version_id_of_a_versioned_object_and_adds_its_checksum(
        self,
    ) -> None:
        objects = ObservedObjects(versioned=True)
        stored = objects.put(KEY, DATA, CHECKSUM)

        identified = integrity_over(objects).identify(SHA256_CONTRACT, notified(stored))

        assert identified.version_id == stored.version_id
        assert identified.checksum == CHECKSUM
        assert identified.generation.startswith(VERSION_ID_GENERATION_PREFIX)
        assert identified.generation == stored.generation

    def test_reports_an_object_replaced_since_the_notification_as_changed(
        self,
    ) -> None:
        objects = ObservedObjects()
        stale = notified(objects.put(KEY, DATA, CHECKSUM))
        objects.put(KEY, OTHER_DATA, OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).identify(SHA256_CONTRACT, stale)

        assert raised.value.key == KEY.key
        assert raised.value.expected_generation == stale.generation


class TestIdentifyInEtagMode:
    def test_returns_the_version_it_was_given(self) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA, CHECKSUM)
        version = notified(stored)

        identified = integrity_over(objects).identify(ETAG_CONTRACT, version)

        assert identified is version

    def test_touches_neither_the_object_nor_its_checksum(self) -> None:
        objects = ObservedObjects()

        identified = integrity_over(objects).identify(ETAG_CONTRACT, UNSTORED)

        assert identified == UNSTORED
        assert objects.call_count() == 0


class TestLacksChecksum:
    @pytest.mark.parametrize(
        ("contract", "version", "expected"), LACKING_CHECKSUM_CASES
    )
    def test_lacks_one_only_when_the_table_demands_a_checksum_the_version_has_not(
        self, contract: TableContract, version: ObjectVersion, expected: bool
    ) -> None:
        integrity = integrity_over(ObservedObjects())

        assert integrity.lacks_checksum(contract, version) is expected

    def test_decides_without_touching_the_object_store(self) -> None:
        objects = ObservedObjects()

        integrity_over(objects).lacks_checksum(SHA256_CONTRACT, UNSTORED)

        assert objects.call_count() == 0


class TestInspectInSha256Mode:
    def test_inspects_the_object_with_the_contract_inspector(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, DATA, CHECKSUM))

        result = integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert result.schema == INVENTORY_SCHEMA
        assert result.record_count == RecordCount.exact(ROWS)

    def test_heads_the_object_once_after_reading_it(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, DATA, CHECKSUM))

        integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert objects.steps_of(KEY) == [Step.READ, Step.CHECKSUM_HEAD]
        assert objects.head_flags() == [True]

    def test_raises_a_generation_change_when_the_checksum_differs_after_reading(
        self,
    ) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, DATA, CHECKSUM))
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.key == KEY.key
        assert raised.value.expected_generation == version.generation
        assert raised.value.expected_generation.startswith(SHA256_GENERATION_PREFIX)

    def test_names_the_version_id_generation_of_a_versioned_object_when_changed(
        self,
    ) -> None:
        objects = ObservedObjects(versioned=True)
        version = objects.put(KEY, DATA, CHECKSUM)
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.expected_generation == version.generation
        assert raised.value.expected_generation.startswith(VERSION_ID_GENERATION_PREFIX)

    def test_raises_a_generation_change_when_the_object_no_longer_has_a_checksum(
        self,
    ) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA)
        version = with_checksum(stored)

        with pytest.raises(ObjectGenerationChanged):
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

    def test_lets_an_inspection_failure_through(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET, CHECKSUM))

        with pytest.raises(InspectionError):
            integrity_over(objects).inspect(SHA256_CONTRACT, version)


class TestInspectParseFailureInSha256Mode:
    def test_heads_the_object_once_after_the_failed_read(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET, CHECKSUM))

        with pytest.raises(InspectionError):
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert objects.steps_of(KEY) == [Step.READ, Step.CHECKSUM_HEAD]
        assert objects.head_flags() == [True]

    def test_reports_a_generation_change_instead_of_the_parse_failure(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET, CHECKSUM))
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.key == KEY.key
        assert raised.value.expected_generation == version.generation
        assert raised.value.expected_generation.startswith(SHA256_GENERATION_PREFIX)

    def test_reports_a_generation_change_when_the_checksum_vanished_too(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET))

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.expected_generation == version.generation

    def test_names_the_version_id_generation_of_a_versioned_object(self) -> None:
        objects = ObservedObjects(versioned=True)
        version = objects.put(KEY, NOT_PARQUET, CHECKSUM)
        objects.report_checksums(OTHER_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.expected_generation == version.generation
        assert raised.value.expected_generation.startswith(VERSION_ID_GENERATION_PREFIX)

    def test_reports_the_object_as_changed_when_the_second_head_finds_it_gone(
        self,
    ) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET, CHECKSUM))
        objects.script_head_failures(
            ObjectGenerationChanged(KEY.key, version.generation)
        )

        with pytest.raises(ObjectGenerationChanged):
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

    def test_lets_the_parse_failure_through_unchanged_when_the_checksum_is_the_same(
        self,
    ) -> None:
        objects = ObservedObjects()
        version = with_checksum(objects.put(KEY, NOT_PARQUET, CHECKSUM))
        etag_objects = ObservedObjects()
        etag_version = notified(etag_objects.put(KEY, NOT_PARQUET, CHECKSUM))

        with pytest.raises(InspectionError) as sha256_failure:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)
        with pytest.raises(InspectionError) as etag_failure:
            integrity_over(etag_objects).inspect(ETAG_CONTRACT, etag_version)

        assert str(sha256_failure.value) == str(etag_failure.value)


class TestInspectParseFailureInEtagMode:
    def test_lets_the_parse_failure_through_without_any_head(self) -> None:
        objects = ObservedObjects()
        version = notified(objects.put(KEY, NOT_PARQUET, CHECKSUM))

        with pytest.raises(InspectionError):
            integrity_over(objects).inspect(ETAG_CONTRACT, version)

        assert objects.steps_of(KEY) == [Step.READ]
        assert objects.head_flags() == []


class TestCompositeChecksum:
    def test_identify_keeps_the_part_count_in_the_generation(self) -> None:
        objects = ObservedObjects()
        stored = objects.put(KEY, DATA, COMPOSITE_CHECKSUM)

        identified = integrity_over(objects).identify(SHA256_CONTRACT, notified(stored))

        assert identified.checksum == COMPOSITE_CHECKSUM
        assert identified.generation == (
            SHA256_GENERATION_PREFIX + COMPOSITE_CHECKSUM.sha256
        )
        assert identified.generation.endswith("-3")

    def test_inspect_accepts_an_unchanged_composite_checksum(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(
            objects.put(KEY, DATA, COMPOSITE_CHECKSUM), COMPOSITE_CHECKSUM
        )

        result = integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert result.record_count == RecordCount.exact(ROWS)

    def test_inspect_reports_a_change_when_only_the_part_count_differs(self) -> None:
        objects = ObservedObjects()
        version = with_checksum(
            objects.put(KEY, DATA, COMPOSITE_CHECKSUM), COMPOSITE_CHECKSUM
        )
        objects.report_checksums(OTHER_PART_COUNT_CHECKSUM)

        with pytest.raises(ObjectGenerationChanged) as raised:
            integrity_over(objects).inspect(SHA256_CONTRACT, version)

        assert raised.value.expected_generation == version.generation
        assert raised.value.expected_generation.endswith("-3")


class TestInspectInEtagMode:
    def test_inspects_the_object_without_any_head(self) -> None:
        objects = ObservedObjects()
        version = notified(objects.put(KEY, DATA, CHECKSUM))

        result = integrity_over(objects).inspect(ETAG_CONTRACT, version)

        assert result.schema == INVENTORY_SCHEMA
        assert result.record_count == RecordCount.exact(ROWS)
        assert objects.steps_of(KEY) == [Step.READ]
        assert objects.head_flags() == []
