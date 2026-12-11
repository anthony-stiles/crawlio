from collections.abc import Callable, Iterator
from dataclasses import replace

import pytest
from crawlio.adapters.memory.object_store import InMemoryObjectStore, sha256_checksum_of
from crawlio.application.explain import Explainer, ExplainError
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.evolution import EvolutionOutcome
from crawlio.domain.file_format import CsvFormat, FileFormat, JsonFormat, ParquetFormat
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.object_store import ObjectStore

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    BUCKET,
    INVENTORY_SCHEMA,
    UNPARTITIONED_LAYOUT,
    Lake,
    parquet_bytes,
    partition_key,
    table_contract,
)

HOURLY_VALUES = ("2026", "10", "28", "15")
HOURLY_DIRECTORY = (
    "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=28/arrivalHour=15/"
)
INVENTORY_FILE = parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]})
OTHER_INVENTORY_FILE = parquet_bytes({"id": [9], "name": ["z"]})
PARQUET_WITH_GARBAGE_FOOTER = b"PAR1" + bytes(32) + b"PAR1"
CORRUPT_GZIP = b"\x1f\x8b\x08\x00" + b"not a gzip stream"
NON_UTF8_TEXT = b"id,name\n\xff\xfe,\xfd\n"

UNREADABLE_OBJECTS = [
    pytest.param(ParquetFormat(), "part-0.parquet", PARQUET_WITH_GARBAGE_FOOTER),
    pytest.param(JsonFormat(), "part-0.json", b'{"id": 1}\nnot json\n'),
    pytest.param(JsonFormat(), "part-0.json", b"[1, 2, 3]\n"),
    pytest.param(JsonFormat(), "part-0.json.gz", CORRUPT_GZIP),
    pytest.param(CsvFormat(), "part-0.csv", NON_UTF8_TEXT),
    pytest.param(CsvFormat(), "part-0.csv.gz", CORRUPT_GZIP),
]


class RecordingObjectStore:
    def __init__(self, inner: InMemoryObjectStore) -> None:
        self._inner = inner
        self.calls: list[str] = []
        self.listed: list[S3Location] = []

    def open(self, version: ObjectVersion) -> ByteSource:
        self.calls.append("open")

        return self._inner.open(version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        self.calls.append("head")

        return self._inner.head(version, with_checksum)

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        self.calls.append("list_prefixes")

        return self._inner.list_prefixes(location)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        self.calls.append("list_objects")
        self.listed.append(location)

        return self._inner.list_objects(location)


class ObjectChangingOnOpen:
    def __init__(
        self, inner: InMemoryObjectStore, change: Callable[[InMemoryObjectStore], None]
    ) -> None:
        self._inner = inner
        self._change = change

    def open(self, version: ObjectVersion) -> ByteSource:
        self._change(self._inner)

        return self._inner.open(version)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        return self._inner.head(version, with_checksum)

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        return self._inner.list_prefixes(location)

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        return self._inner.list_objects(location)


def explainer_over(
    store: ObjectStore, lake: Lake, *contracts: TableContract
) -> Explainer:
    return Explainer(
        lake.registry(*contracts),
        store,
        InspectorFactory(PyArrowFooterDecoder()),
        lake.owned,
    )


def removed_by_another_writer(store: InMemoryObjectStore) -> None:
    store.delete(partition_key(table_contract(), HOURLY_VALUES, "part-0.parquet"))


def overwritten_by_another_writer(store: InMemoryObjectStore) -> None:
    store.put(
        partition_key(table_contract(), HOURLY_VALUES, "part-0.parquet"),
        OTHER_INVENTORY_FILE,
    )


def contract_for(file_format: FileFormat) -> TableContract:
    baseline = INVENTORY_SCHEMA if isinstance(file_format, CsvFormat) else None

    return table_contract(
        evolution=ADDITIVE_BOOTSTRAP, file_format=file_format, baseline=baseline
    )


class TestExplainObjectListing:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.store = RecordingObjectStore(self.lake.objects)

    def test_lists_only_the_directory_of_the_objects_partition(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(contract)
        key = partition_key(contract, HOURLY_VALUES, "part-0.parquet")
        self.lake.put(key, INVENTORY_FILE)
        self.lake.put(
            partition_key(contract, ("2026", "10", "28", "16"), "part-0.parquet"),
            INVENTORY_FILE,
        )

        explainer_over(self.store, self.lake, contract).explain(key)

        assert self.store.listed == [S3Location(BUCKET, HOURLY_DIRECTORY)]

    def test_lists_the_table_root_for_an_unpartitioned_table(self) -> None:
        contract = table_contract(evolution=ADDITIVE, layout=UNPARTITIONED_LAYOUT)
        self.lake.create_table(contract)
        key = ObjectKey(BUCKET, "lake/inventory/part-0.parquet")
        self.lake.put(key, INVENTORY_FILE)

        explainer_over(self.store, self.lake, contract).explain(key)

        assert self.store.listed == [S3Location(BUCKET, "lake/inventory/")]

    @pytest.mark.parametrize(
        "relative",
        [
            "staging/part-0.parquet",
            "_SUCCESS",
            "stray.parquet",
            "arrivalYear=abcd/arrivalMonth=10/arrivalDay=28/arrivalHour=15/a.parquet",
        ],
    )
    def test_object_crawlio_ignores_is_explained_without_touching_the_store(
        self, relative: str
    ) -> None:
        contract = table_contract(evolution=ADDITIVE, exclude=("staging/**",))
        self.lake.create_table(contract)
        key = ObjectKey(BUCKET, f"lake/inventory/{relative}")

        explainer_over(self.store, self.lake, contract).explain(key)

        assert self.store.calls == []

    def test_untracked_object_is_explained_without_touching_the_store(self) -> None:
        contract = table_contract(evolution=ADDITIVE)
        key = ObjectKey(BUCKET, "lake/reports/part-0.parquet")

        explainer_over(self.store, self.lake, contract).explain(key)

        assert self.store.calls == []


class TestExplainUnreadableFormats:
    def setup_method(self) -> None:
        self.lake = Lake.create()

    @pytest.mark.parametrize(("file_format", "file_name", "data"), UNREADABLE_OBJECTS)
    def test_unreadable_object_is_explained_with_a_reason_and_no_decision(
        self, file_format: FileFormat, file_name: str, data: bytes
    ) -> None:
        contract = contract_for(file_format)
        key = partition_key(contract, HOURLY_VALUES, file_name)
        self.lake.put(key, data)

        explanation = explainer_over(self.lake.objects, self.lake, contract).explain(
            key
        )

        assert explanation.reason is not None
        assert explanation.decision is None
        assert explanation.observed is None
        assert explanation.record_count is None
        assert explanation.owned is None


class TestExplainIntegrityMode:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.contract = replace(
            table_contract(evolution=ADDITIVE), integrity=IntegrityMode.SHA256
        )
        self.lake.create_table(self.contract)
        self.key = partition_key(self.contract, HOURLY_VALUES, "part-0.parquet")

    def test_object_without_a_checksum_is_explained_without_a_decision(self) -> None:
        self.lake.objects.put(self.key, INVENTORY_FILE)

        explanation = explainer_over(
            self.lake.objects, self.lake, self.contract
        ).explain(self.key)

        assert explanation.decision is None
        assert explanation.reason is not None

    def test_object_with_a_checksum_is_explained_with_its_decision(self) -> None:
        self.lake.objects.put(
            self.key, INVENTORY_FILE, sha256_checksum_of(INVENTORY_FILE)
        )

        explanation = explainer_over(
            self.lake.objects, self.lake, self.contract
        ).explain(self.key)

        assert explanation.decision is EvolutionOutcome.UNCHANGED


class TestExplainObjectChangingWhileExplained:
    def setup_method(self) -> None:
        self.lake = Lake.create()
        self.contract = table_contract(evolution=ADDITIVE)
        self.lake.create_table(self.contract)
        self.key = partition_key(self.contract, HOURLY_VALUES, "part-0.parquet")
        self.lake.put(self.key, INVENTORY_FILE)

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(removed_by_another_writer, id="removed"),
            pytest.param(overwritten_by_another_writer, id="overwritten"),
        ],
    )
    def test_object_changed_after_it_was_listed_raises_an_explain_error(
        self, change: Callable[[InMemoryObjectStore], None]
    ) -> None:
        store = ObjectChangingOnOpen(self.lake.objects, change)

        with pytest.raises(ExplainError, match=self.key.uri):
            explainer_over(store, self.lake, self.contract).explain(self.key)
