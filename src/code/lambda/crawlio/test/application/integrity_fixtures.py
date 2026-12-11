from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum, auto
from itertools import groupby

from crawlio.adapters.memory.object_store import (
    InMemoryObjectStore,
    sha256_checksum_of,
)
from crawlio.application.ingest import IngestOutcome, IngestService
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.events import EventType, ObjectRejected
from crawlio.domain.evolution import EvolutionPolicy
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
    TableRef,
)
from crawlio.domain.layout import PartitionLayout
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.clock import Clock
from crawlio.ports.event_sink import EventSink

from .application_fixtures import (
    ADDITIVE,
    NOW,
    REGION_LAYOUT,
    Lake,
    partition_key,
    table_contract,
)
from .ingest_fixtures import (
    TABLE_REF,
    RecordingReceipts,
    ingest_service,
    inventory_rows,
    partition_available,
)

SHA256 = IntegrityMode.SHA256
ETAG = IntegrityMode.ETAG
REGION_VALUES = ("emea",)
ROWS = 3
DATA = inventory_rows(ROWS)
OTHER_DATA = inventory_rows(ROWS + 2)
CHECKSUM = sha256_checksum_of(DATA)
OTHER_CHECKSUM = sha256_checksum_of(b"replacement")
OTHER_DATA_CHECKSUM = sha256_checksum_of(OTHER_DATA)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{CHECKSUM.sha256}-3", ChecksumType.COMPOSITE)
OTHER_PART_COUNT_CHECKSUM = ObjectChecksum(
    f"{CHECKSUM.sha256}-4", ChecksumType.COMPOSITE
)


class Step(Enum):
    HEAD = auto()
    CHECKSUM_HEAD = auto()
    READ = auto()


@dataclass(frozen=True, slots=True)
class ObjectCall:
    step: Step
    key: str


class ObservedSource:
    def __init__(self, inner: ByteSource, calls: list[ObjectCall]) -> None:
        self._inner = inner
        self._calls = calls

    @property
    def key(self) -> str:
        return self._inner.key

    @property
    def size(self) -> int:
        return self._inner.size

    @property
    def etag(self) -> str:
        return self._inner.etag

    @property
    def last_modified(self) -> datetime | None:
        return self._inner.last_modified

    def read_range(self, offset: int, length: int) -> bytes:
        self._calls.append(ObjectCall(Step.READ, self.key))

        return self._inner.read_range(offset, length)


class ObservedObjects(InMemoryObjectStore):
    def __init__(self, versioned: bool = False, clock: Clock | None = None) -> None:
        super().__init__(versioned, clock)
        self._calls: list[ObjectCall] = []
        self._scripted_checksums: deque[ObjectChecksum] = deque()
        self._scripted_failures: deque[Exception | None] = deque()

    def report_checksums(self, *checksums: ObjectChecksum) -> None:
        self._scripted_checksums.extend(checksums)

    def script_head_failures(self, *failures: Exception | None) -> None:
        self._scripted_failures.extend(failures)

    def open(self, version: ObjectVersion) -> ByteSource:
        return ObservedSource(super().open(version), self._calls)

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        step = Step.CHECKSUM_HEAD if with_checksum else Step.HEAD
        self._calls.append(ObjectCall(step, version.key.key))
        if with_checksum:
            self._raise_scripted_failure()
        described = super().head(version, with_checksum)
        if not with_checksum or not self._scripted_checksums:
            return described

        return replace(described, checksum=self._scripted_checksums.popleft())

    def _raise_scripted_failure(self) -> None:
        if not self._scripted_failures:
            return
        failure = self._scripted_failures.popleft()
        if failure is not None:
            raise failure

    def steps_of(self, key: ObjectKey) -> list[Step]:
        steps = [call.step for call in self._calls if call.key == key.key]

        return [step for step, _ in groupby(steps)]

    def heads_around_reads(self, key: ObjectKey) -> tuple[int, int]:
        steps = [call.step for call in self._calls if call.key == key.key]
        first_read = steps.index(Step.READ)
        last_read = len(steps) - 1 - steps[::-1].index(Step.READ)

        return (
            steps[:first_read].count(Step.CHECKSUM_HEAD),
            steps[last_read + 1 :].count(Step.CHECKSUM_HEAD),
        )

    def first_steps(self, count: int) -> list[Step]:
        return [call.step for call in self._calls[:count]]

    def steps_since(self, call_count: int) -> list[Step]:
        return [call.step for call in self._calls[call_count:]]

    def head_flags(self) -> list[bool]:
        return [
            call.step is Step.CHECKSUM_HEAD
            for call in self._calls
            if call.step is not Step.READ
        ]

    def call_count(self) -> int:
        return len(self._calls)

    def calls(self) -> list[ObjectCall]:
        return list(self._calls)


def integrity_contract(
    name: str = "inventory",
    integrity: IntegrityMode = SHA256,
    *,
    evolution: EvolutionPolicy = ADDITIVE,
    layout: PartitionLayout = REGION_LAYOUT,
) -> TableContract:
    contract = table_contract(name, layout=layout, evolution=evolution)

    return replace(contract, integrity=integrity)


def observed_lake(
    *contracts: TableContract, versioned: bool = False
) -> tuple[Lake, ObservedObjects]:
    observed = ObservedObjects(versioned)
    lake = replace(Lake.create(), objects=observed)
    for contract in contracts:
        lake.create_table(contract)

    return lake, observed


def put_object(
    lake: Lake,
    contract: TableContract,
    file_name: str,
    data: bytes = DATA,
    checksum: ObjectChecksum | None = None,
) -> ObjectVersion:
    key = partition_key(contract, REGION_VALUES, file_name)

    return lake.objects.put(key, data, checksum)


def notified(version: ObjectVersion) -> ObjectVersion:
    return ObjectVersion(
        version.key, version.size, version.etag, version.sequencer, version.version_id
    )


def with_checksum(
    version: ObjectVersion, checksum: ObjectChecksum = CHECKSUM
) -> ObjectVersion:
    return ObjectVersion(
        version.key,
        version.size,
        version.etag,
        version.sequencer,
        version.version_id,
        checksum,
    )


def announcement_id(contract: TableContract, *versions: ObjectVersion) -> str:
    objects = tuple((version, ROWS) for version in versions)

    return partition_available(contract, REGION_VALUES, *objects).event_id


def published_ids(lake: Lake, event_type: EventType) -> list[str]:
    return [
        envelope.id for envelope in lake.sink.published if envelope.type is event_type
    ]


def announced_keys(lake: Lake) -> set[str]:
    return {
        str(registered["key"])
        for envelope in lake.sink.published
        if envelope.type is EventType.PARTITION_AVAILABLE
        for registered in _registered_objects_of(envelope.detail["objects"])
    }


def _registered_objects_of(objects: object) -> list[dict[str, object]]:
    assert isinstance(objects, list)

    return objects


def receipt_generations(
    lake: Lake, table: TableRef, status: ReceiptStatus
) -> list[str]:
    receipts = lake.receipts.receipts_for_table(table, status)

    return sorted(receipt.version.generation for receipt in receipts)


def receipt_count(lake: Lake, table: TableRef) -> int:
    return sum(
        len(receipt_generations(lake, table, status)) for status in ReceiptStatus
    )


def rejection_id(version: ObjectVersion, table: TableRef = TABLE_REF) -> str:
    return ObjectRejected.checksum_missing(table, version, NOW).event_id


@dataclass(frozen=True, slots=True)
class Ingestion:
    lake: Lake
    objects: ObservedObjects
    receipts: RecordingReceipts
    service: IngestService

    @classmethod
    def over(
        cls,
        *contracts: TableContract,
        versioned: bool = False,
        sink: EventSink | None = None,
        max_workers: int = 2,
    ) -> Ingestion:
        lake, objects = observed_lake(*contracts, versioned=versioned)
        receipts = RecordingReceipts(lake.receipts)
        service = ingest_service(
            lake, *contracts, sink=sink, receipts=receipts, max_workers=max_workers
        )

        return cls(lake, objects, receipts, service)

    def store(
        self,
        contract: TableContract,
        file_name: str,
        data: bytes = DATA,
        checksum: ObjectChecksum | None = CHECKSUM,
    ) -> ObjectVersion:
        return put_object(self.lake, contract, file_name, data, checksum)

    def notify(self, *versions: ObjectVersion) -> list[IngestOutcome]:
        events = [
            self.lake.created(version, f"message-{number}")
            for number, version in enumerate(versions, start=1)
        ]
        outcomes = self.service.handle_batch(events)

        return [outcomes[event] for event in events]

    def claimed_generations(self) -> list[str]:
        return [version.generation for version in self.receipts.claimed]

    def superseded_generations(self) -> list[str]:
        return receipt_generations(self.lake, TABLE_REF, ReceiptStatus.SUPERSEDED)

    def completed_statuses(self) -> list[ReceiptStatus]:
        return [receipt.status for receipt in self.receipts.completed]
