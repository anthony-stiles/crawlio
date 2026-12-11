import threading
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Literal

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.ingest import (
    IngestError,
    IngestOutcome,
)
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    Envelope,
    EventOrigin,
    EventType,
    PartitionAvailable,
    RegisteredObject,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, PartitionRef, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ClaimStatus, Receipt, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import FileInspector, InspectionResult
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.catalog import CatalogConflict, NotOwned
from crawlio.ports.receipt_store import ReceiptFenced

from .application_fixtures import (
    ADDITIVE,
    BUCKET,
    CORRELATION_ID,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
    Lake,
    parquet_bytes,
    partition_key,
    table_contract,
    table_ref_of,
)
from .ingest_fixtures import (
    FlakyReceipts,
    RecordingReceipts,
    ScriptedSink,
    ingest_service,
    partition_ref,
    probe_claim,
)

VALUES = ("2026", "10", "28", "15")
OTHER_VALUES = ("2026", "10", "28", "16")
TABLE_REF = TableRef(DATABASE, "inventory")
PROBE_LEASE = timedelta(minutes=1)
BUSY_LEASE = timedelta(minutes=15)
LATER = timedelta(minutes=5)
RENDEZVOUS_TIMEOUT = 10.0

CONTRACT = table_contract(evolution=ADDITIVE)
MANUAL_CONTRACT = table_contract(evolution=MANUAL)
RATES_CONTRACT = table_contract("rates", evolution=ADDITIVE)

MISPLACED_VERSION = ObjectVersion(
    ObjectKey(BUCKET, "lake/inventory/arrivalYear=2026/part-0.parquet"),
    10,
    "etag-misplaced",
)
SEEDED_VERSION = ObjectVersion(
    partition_key(CONTRACT, VALUES, "seeded.parquet"), 10, "etag-seeded"
)
NOT_PARQUET = b"x" * 64
GOOD_FILE = parquet_bytes({"id": [1, 2, 3], "name": ["a", "b", "c"]})
QUANTITY_FILE = parquet_bytes({"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]})
TEXT_ID_FILE = parquet_bytes({"id": ["1", "2"], "name": ["a", "b"]})

CatalogOperation = Literal["get_table", "create_partitions", "update_schema"]


def registered_receipt_of(version: ObjectVersion) -> Receipt:
    return Receipt(
        version,
        ReceiptStatus.COMMITTED,
        partition_ref(CONTRACT, VALUES),
        INVENTORY_SCHEMA.fingerprint(),
        RecordCount.exact(3),
        TABLE_REF,
        last_modified=version.last_modified,
    )


def rejected_receipt_of(version: ObjectVersion) -> Receipt:
    return Receipt(
        version,
        ReceiptStatus.REJECTED,
        table=TABLE_REF,
        last_modified=version.last_modified,
    )


def quarantined_receipt_of(version: ObjectVersion) -> Receipt:
    return Receipt(
        version,
        ReceiptStatus.QUARANTINED,
        table=TABLE_REF,
        last_modified=version.last_modified,
    )


REPLAY_CASES = [
    pytest.param(
        CONTRACT,
        GOOD_FILE,
        IngestOutcome.REGISTERED,
        registered_receipt_of,
        id="data-registered",
    ),
    pytest.param(
        CONTRACT,
        NOT_PARQUET,
        IngestOutcome.REJECTED,
        rejected_receipt_of,
        id="object-rejected",
    ),
    pytest.param(
        MANUAL_CONTRACT,
        TEXT_ID_FILE,
        IngestOutcome.QUARANTINED,
        quarantined_receipt_of,
        id="schema-quarantined",
    ),
]
STAGED_CASES = [
    pytest.param(
        (EventType.OBJECT_REJECTED, EventType.PARTITION_AVAILABLE),
        IngestOutcome.REJECTED,
        ReceiptStatus.REJECTED,
        id="rejected-wins-over-available",
    ),
    pytest.param(
        (EventType.SCHEMA_QUARANTINED, EventType.PARTITION_AVAILABLE),
        IngestOutcome.REGISTERED,
        ReceiptStatus.COMMITTED,
        id="available-wins-over-quarantined",
    ),
    pytest.param(
        (EventType.SCHEMA_QUARANTINED, EventType.OBJECT_REJECTED),
        IngestOutcome.REJECTED,
        ReceiptStatus.REJECTED,
        id="rejected-wins-over-quarantined",
    ),
    pytest.param(
        (EventType.SCHEMA_QUARANTINED,),
        IngestOutcome.QUARANTINED,
        ReceiptStatus.QUARANTINED,
        id="quarantined-alone",
    ),
    pytest.param(
        (EventType.OBJECT_REJECTED,),
        IngestOutcome.REJECTED,
        ReceiptStatus.REJECTED,
        id="rejected-alone",
    ),
    pytest.param(
        (EventType.SCHEMA_CHANGE_PROPOSED,),
        IngestOutcome.REGISTERED,
        ReceiptStatus.COMMITTED,
        id="proposed-alone",
    ),
    pytest.param(
        (EventType.SCHEMA_CHANGED, EventType.SCHEMA_CHANGE_PROPOSED),
        IngestOutcome.REGISTERED,
        ReceiptStatus.COMMITTED,
        id="changed-and-proposed",
    ),
]
STAGE_ERRORS = [
    pytest.param(RuntimeError("receipt store is down"), id="unexpected-error"),
    pytest.param(ReceiptFenced(MISPLACED_VERSION), id="fenced"),
]


class FaultyCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self._failures: dict[tuple[CatalogOperation, str], Exception] = {}

    def fail(
        self, operation: CatalogOperation, table_name: str, error: Exception
    ) -> None:
        self._failures[(operation, table_name)] = error

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self._raise_if_failing("get_table", ref)

        return super().get_table(ref)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        self._raise_if_failing("update_schema", table.ref)
        super().update_schema(table, schema, change_id=change_id)

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        self._raise_if_failing("create_partitions", table.ref)
        super().create_partitions(table, partitions)

    def _raise_if_failing(self, operation: CatalogOperation, ref: TableRef) -> None:
        error = self._failures.get((operation, ref.name))
        if error is not None:
            raise error


class ProbedInspector:
    def __init__(self, inspector: FileInspector, probe: ProbingInspectors) -> None:
        self._inspector = inspector
        self._probe = probe

    def inspect(self, source: ByteSource) -> InspectionResult:
        return self._probe.inspect(self._inspector, source)


class ProbingInspectors(InspectorFactory):
    def __init__(self, *, poisoned_key: str | None = None, rendezvous: int = 1) -> None:
        super().__init__(PyArrowFooterDecoder())
        self.peak = 0
        self._poisoned_key = poisoned_key
        self._active = 0
        self._lock = threading.Lock()
        self._barrier = threading.Barrier(rendezvous, timeout=RENDEZVOUS_TIMEOUT)

    def for_contract(self, contract: TableContract) -> FileInspector:
        return ProbedInspector(super().for_contract(contract), self)

    def inspect(self, inspector: FileInspector, source: ByteSource) -> InspectionResult:
        if source.key == self._poisoned_key:
            raise RuntimeError(f"cannot inspect {source.key}")
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
        try:
            self._barrier.wait()

            return inspector.inspect(source)
        finally:
            with self._lock:
                self._active -= 1


def active_lake(
    *contracts: TableContract, catalog: InMemoryCatalog | None = None
) -> Lake:
    lake = Lake.create()
    if catalog is not None:
        lake.catalog = catalog
        lake.owned = OwnedCatalog(catalog, DEPLOYMENT)
    for contract in contracts:
        lake.create_table(contract)

    return lake


def put_rows(
    lake: Lake,
    contract: TableContract,
    file_name: str,
    rows: int = 3,
    values: tuple[str, ...] = VALUES,
) -> ObjectVersion:
    ids = list(range(rows))
    data = parquet_bytes({"id": ids, "name": [f"item-{number}" for number in ids]})

    return lake.put_in_partition(contract, values, file_name, data)


def available(
    lake: Lake,
    *objects: tuple[ObjectVersion, int],
    contract: TableContract = CONTRACT,
    correlation_id: str = CORRELATION_ID,
) -> Envelope:
    event = PartitionAvailable(
        partition=PartitionRef(table_ref_of(contract), contract.layout.names, VALUES),
        location=PartitionContents.directory_of(contract, VALUES),
        objects=tuple(
            RegisteredObject(version, RecordCount.exact(rows))
            for version, rows in objects
        ),
        occurred_at=NOW,
    )

    return lake.envelopes.wrap(
        event, contract.mode, EventOrigin.NOTIFICATION, correlation_id
    )


def staged_envelope(event_type: EventType) -> Envelope:
    return Envelope(
        id=f"staged-{event_type.value}",
        type=event_type,
        occurred_at=NOW,
        deployment=DEPLOYMENT,
        database=DATABASE,
        table="inventory",
        crawlio_version=CRAWLIO_VERSION,
        mode=TableMode.ACTIVE,
        origin=EventOrigin.NOTIFICATION,
        correlation_id=CORRELATION_ID,
        detail={},
    )


def rejecting_everything() -> ScriptedSink:
    sink = ScriptedSink()
    sink.rejected_types = set(EventType)

    return sink


class TestIngestPublishFailure:
    def test_retries_only_the_object_whose_envelope_the_sink_rejected(self) -> None:
        lake = active_lake(CONTRACT, RATES_CONTRACT)
        inventory = put_rows(lake, CONTRACT, "part-0.parquet")
        rates = put_rows(lake, RATES_CONTRACT, "part-0.parquet")
        events = [lake.created(inventory), lake.created(rates)]
        rejected = available(lake, (inventory, 3))
        sink = ScriptedSink()
        sink.rejected_ids = {rejected.id}

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch(events)

        pending = probe_claim(lake, inventory)
        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert sink.accepted == [available(lake, (rates, 3), contract=RATES_CONTRACT)]
        assert (pending.status, pending.pending) == (
            ClaimStatus.ACQUIRED,
            (rejected,),
        )
        assert probe_claim(lake, rates).status is ClaimStatus.FINALIZED
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_replays_the_staged_envelopes_verbatim_without_reading_the_object(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        sink = rejecting_everything()
        receipts = FlakyReceipts(lake.receipts)
        service = ingest_service(lake, CONTRACT, sink=sink, receipts=receipts)
        failed = lake.created(version)
        failures = service.handle_batch([failed])
        lake.clock.advance(LATER)
        lake.objects.delete(version.key)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failures == {failed: IngestOutcome.RETRY}
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert sink.accepted == [available(lake, (version, 3))]
        assert sink.accepted == list(sink.attempts[0])
        assert receipts.completed == [registered_receipt_of(version)]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(
        ("contract", "data", "outcome", "receipt_of"), REPLAY_CASES
    )
    def test_completes_a_replay_with_the_receipt_that_was_staged(
        self,
        contract: TableContract,
        data: bytes,
        outcome: IngestOutcome,
        receipt_of: Callable[[ObjectVersion], Receipt],
    ) -> None:
        lake = active_lake(contract)
        version = lake.put_in_partition(contract, VALUES, "a.parquet", data)
        sink = rejecting_everything()
        receipts = FlakyReceipts(lake.receipts)
        service = ingest_service(lake, contract, sink=sink, receipts=receipts)
        service.handle_batch([lake.created(version)])
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert replayed == {redelivery: outcome}
        assert receipts.completed == [receipt_of(version)]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(("types", "outcome", "status"), STAGED_CASES)
    def test_infers_the_replay_status_from_the_staged_envelope_types(
        self,
        types: tuple[EventType, ...],
        outcome: IngestOutcome,
        status: ReceiptStatus,
    ) -> None:
        lake = Lake.create()
        version = SEEDED_VERSION
        staged = [staged_envelope(event_type) for event_type in types]
        claim = lake.receipts.claim(version, PROBE_LEASE)
        lake.receipts.stage(claim, staged)
        lake.receipts.release(claim)
        receipts = FlakyReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: outcome}
        assert receipts.completed == [Receipt(version, status, table=TABLE_REF)]
        assert set(lake.sink.published) == set(staged)

    def test_retries_both_objects_of_a_shared_rejected_partition_available(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        versions = [
            put_rows(lake, CONTRACT, "part-0.parquet", 2),
            put_rows(lake, CONTRACT, "part-1.parquet", 4),
        ]
        events = [lake.created(version) for version in versions]
        sink = ScriptedSink()
        sink.rejected_types = {EventType.PARTITION_AVAILABLE}
        service = ingest_service(lake, CONTRACT, sink=sink)

        failures = service.handle_batch(events)
        pending = [probe_claim(lake, version).pending for version in versions]
        sink.recover()
        replayed = service.handle_batch(
            [lake.created(version, "message-2") for version in versions]
        )

        assert failures == dict.fromkeys(events, IngestOutcome.RETRY)
        assert pending[0] == pending[1]
        assert [envelope.id for envelope in pending[0]] == [
            available(lake, (versions[0], 2), (versions[1], 4)).id
        ]
        assert set(replayed.values()) == {IngestOutcome.REGISTERED}
        assert [envelope.id for envelope in sink.accepted] == [pending[0][0].id]

    def test_replays_every_staged_envelope_when_only_schema_changed_was_rejected(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        service = ingest_service(lake, CONTRACT, sink=sink)
        event = lake.created(version)

        failures = service.handle_batch([event])
        pending = probe_claim(lake, version).pending
        sink.recover()
        replayed = service.handle_batch([lake.created(version, "message-2")])

        assert failures == {event: IngestOutcome.RETRY}
        assert sorted(envelope.type for envelope in pending) == sorted(
            [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE]
        )
        assert set(replayed.values()) == {IngestOutcome.REGISTERED}
        assert {envelope.id for envelope in sink.attempts[-1]} == {
            envelope.id for envelope in sink.attempts[0]
        }

    def test_contains_a_sink_that_raises_and_retries_every_object(self) -> None:
        lake = active_lake(CONTRACT)
        versions = [
            put_rows(lake, CONTRACT, "part-0.parquet"),
            put_rows(lake, CONTRACT, "part-1.parquet"),
        ]
        events = [lake.created(version) for version in versions]
        sink = ScriptedSink()
        sink.raising = True

        outcomes = ingest_service(lake, CONTRACT, sink=sink).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.RETRY)
        assert all(probe_claim(lake, v).has_pending for v in versions)

    def test_retries_a_rejected_layout_violation_with_the_same_id_on_redelivery(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        event = lake.created(MISPLACED_VERSION)
        redelivery = lake.created(MISPLACED_VERSION, "message-2")

        failed = service.handle_batch([event])
        sink.recover()
        recovered = service.handle_batch([redelivery])

        assert failed == {event: IngestOutcome.RETRY}
        assert recovered == {redelivery: IngestOutcome.LAYOUT_VIOLATION}
        assert [e.id for e in sink.accepted] == [sink.attempts[0][0].id]

    def test_retries_a_rejected_removal_with_the_same_id_on_redelivery(self) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        key = partition_key(CONTRACT, VALUES, "part-0.parquet")
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        event = lake.removed(key)
        redelivery = lake.removed(key, "message-2")

        failed = service.handle_batch([event])
        lake.clock.advance(LATER)
        sink.recover()
        recovered = service.handle_batch([redelivery])

        assert failed == {event: IngestOutcome.RETRY}
        assert recovered == {redelivery: IngestOutcome.MARKED_EMPTY}
        assert [e.id for e in sink.accepted] == [sink.attempts[0][0].id]

    def test_reports_retry_for_an_event_repeated_in_a_batch_with_a_rejecting_sink(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        event = lake.created(put_rows(lake, CONTRACT, "part-0.parquet"))

        outcomes = ingest_service(
            lake, CONTRACT, sink=rejecting_everything()
        ).handle_batch([event, event])

        assert outcomes == {event: IngestOutcome.RETRY}


class TestIngestStageFailure:
    @pytest.mark.parametrize("error", STAGE_ERRORS)
    def test_retries_an_object_whose_envelopes_could_not_be_staged(
        self, error: Exception
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", version, error)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        reclaimed = probe_claim(lake, version)
        assert outcomes == {event: IngestOutcome.RETRY}
        assert lake.sink.published == ()
        assert (reclaimed.status, reclaimed.pending) == (ClaimStatus.ACQUIRED, ())

    def test_publishes_the_shared_envelope_through_the_object_that_staged_it(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        unstaged = put_rows(lake, CONTRACT, "part-0.parquet", 2)
        staged = put_rows(lake, CONTRACT, "part-1.parquet", 4)
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", unstaged, RuntimeError("receipt store is down"))
        events = [lake.created(unstaged), lake.created(staged)]

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            events
        )
        published = [envelope.type for envelope in lake.sink.published]
        redelivery = lake.created(unstaged, "message-2")
        recovered = ingest_service(lake, CONTRACT).handle_batch([redelivery])

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert published == [EventType.PARTITION_AVAILABLE]
        assert recovered == {redelivery: IngestOutcome.REGISTERED}
        assert probe_claim(lake, unstaged).status is ClaimStatus.FINALIZED

    def test_swallows_a_fenced_release_after_a_failed_stage(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", version, ReceiptFenced(version))
        receipts.fail("release", version, ReceiptFenced(version))
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.RETRY}

    def test_retries_an_object_whose_receipt_could_not_be_completed(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("complete", version, RuntimeError("receipt store is down"))
        event = lake.created(version)
        service = ingest_service(lake, CONTRACT, receipts=receipts)

        outcomes = service.handle_batch([event])
        pending = probe_claim(lake, version).pending
        replayed = ingest_service(lake, CONTRACT).handle_batch(
            [lake.created(version, "message-2")]
        )

        assert outcomes == {event: IngestOutcome.RETRY}
        assert lake.sink.published[:1] == (available(lake, (version, 3)),)
        assert pending == (available(lake, (version, 3)),)
        assert set(replayed.values()) == {IngestOutcome.REGISTERED}
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED


class TestIngestClaims:
    def test_retries_an_object_whose_claim_raises_and_registers_the_other(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        broken = put_rows(lake, CONTRACT, "part-0.parquet", 2)
        healthy = put_rows(lake, CONTRACT, "part-1.parquet", 4)
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("claim", broken, RuntimeError("receipt store is down"))
        events = [lake.created(broken), lake.created(healthy)]

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            events
        )

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (available(lake, (healthy, 4)),)

    def test_reports_a_busy_object_until_its_lease_expires(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        lake.receipts.claim(version, BUSY_LEASE)
        service = ingest_service(lake, CONTRACT)
        busy = lake.created(version)

        outcomes = service.handle_batch([busy])
        untouched = (lake.sink.published, lake.catalog_partition_values(CONTRACT))
        lake.clock.advance(BUSY_LEASE + PROBE_LEASE)
        redelivery = lake.created(version, "message-2")
        recovered = service.handle_batch([redelivery])

        assert outcomes == {busy: IngestOutcome.BUSY}
        assert untouched == ((), set())
        assert recovered == {redelivery: IngestOutcome.REGISTERED}

    def test_replays_what_a_crashed_worker_staged_before_its_lease_expired(
        self,
    ) -> None:
        lake = Lake.create()
        version = SEEDED_VERSION
        staged = staged_envelope(EventType.PARTITION_AVAILABLE)
        crashed = lake.receipts.claim(version, BUSY_LEASE)
        lake.receipts.stage(crashed, [staged])
        lake.clock.advance(BUSY_LEASE + PROBE_LEASE)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.sink.published == (staged,)

    def test_claims_with_the_configured_lease(self) -> None:
        lake = active_lake(CONTRACT)
        receipts = FlakyReceipts(lake.receipts)
        lease = timedelta(minutes=3)
        event = lake.created(put_rows(lake, CONTRACT, "part-0.parquet"))

        ingest_service(lake, CONTRACT, receipts=receipts, lease=lease).handle_batch(
            [event]
        )

        assert receipts.leases == [lease]


class TestIngestGenerationChanged:
    def test_supersedes_an_object_overwritten_after_its_notification(self) -> None:
        lake = active_lake(CONTRACT)
        stale = put_rows(lake, CONTRACT, "part-0.parquet", 3)
        current = put_rows(lake, CONTRACT, "part-0.parquet", 4)
        other = put_rows(lake, CONTRACT, "part-1.parquet", 2)
        events = [lake.created(stale), lake.created(other)]
        service = ingest_service(lake, CONTRACT)

        outcomes = service.handle_batch(events)
        reclaimed = probe_claim(lake, stale)
        latest = lake.created(current)
        recovered = service.handle_batch([latest])

        assert outcomes == {
            events[0]: IngestOutcome.SUPERSEDED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert reclaimed.status is ClaimStatus.FINALIZED
        assert lake.sink.published[0] == available(lake, (other, 2))
        assert recovered == {latest: IngestOutcome.REGISTERED}
        assert lake.sink.published[1] == available(lake, (current, 4))

    def test_reports_an_object_deleted_before_it_was_read_as_removed(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        lake.objects.delete(version.key)
        receipts = RecordingReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.OBJECT_REMOVED}
        assert receipts.statuses == {version: ReceiptStatus.REMOVED}
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED


class TestIngestUnexpectedErrors:
    def test_retries_only_the_object_whose_inspection_raised(self) -> None:
        lake = active_lake(CONTRACT)
        poisoned = put_rows(lake, CONTRACT, "part-0.parquet", 2)
        healthy = put_rows(lake, CONTRACT, "part-1.parquet", 4)
        events = [lake.created(poisoned), lake.created(healthy)]
        inspectors = ProbingInspectors(poisoned_key=poisoned.key.key)

        outcomes = ingest_service(lake, CONTRACT, inspectors=inspectors).handle_batch(
            events
        )

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (available(lake, (healthy, 4)),)
        assert probe_claim(lake, poisoned).status is ClaimStatus.ACQUIRED

    def test_retries_only_the_tables_whose_commit_raised(self) -> None:
        catalog = FaultyCatalog()
        lake = active_lake(CONTRACT, RATES_CONTRACT, catalog=catalog)
        inventory = put_rows(lake, CONTRACT, "part-0.parquet")
        rates = put_rows(lake, RATES_CONTRACT, "part-0.parquet")
        events = [lake.created(rates), lake.created(inventory)]
        catalog.fail("get_table", "rates", RuntimeError("catalog is down"))

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (available(lake, (inventory, 3)),)
        assert probe_claim(lake, rates).status is ClaimStatus.ACQUIRED

    def test_retries_only_the_tables_whose_registration_raised(self) -> None:
        catalog = FaultyCatalog()
        lake = active_lake(CONTRACT, RATES_CONTRACT, catalog=catalog)
        inventory = put_rows(lake, CONTRACT, "part-0.parquet")
        rates = put_rows(lake, RATES_CONTRACT, "part-0.parquet")
        events = [lake.created(rates), lake.created(inventory)]
        catalog.fail("create_partitions", "rates", RuntimeError("catalog is down"))

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (available(lake, (inventory, 3)),)
        assert probe_claim(lake, rates).status is ClaimStatus.ACQUIRED

    def test_ignores_an_object_whose_table_was_taken_over_while_registering(
        self,
    ) -> None:
        catalog = FaultyCatalog()
        lake = active_lake(CONTRACT, catalog=catalog)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        catalog.fail(
            "create_partitions", "inventory", NotOwned(TABLE_REF, None, DEPLOYMENT)
        )
        receipts = FlakyReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.NOT_OWNED}
        assert receipts.completed == [
            Receipt(
                version,
                ReceiptStatus.IGNORED,
                table=TABLE_REF,
                last_modified=version.last_modified,
            )
        ]
        assert lake.sink.published == ()
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_retries_an_object_whose_schema_update_keeps_conflicting(self) -> None:
        catalog = FaultyCatalog()
        lake = active_lake(CONTRACT, catalog=catalog)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        catalog.fail("update_schema", "inventory", CatalogConflict(TABLE_REF))
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        table = lake.table(CONTRACT)
        assert outcomes == {event: IngestOutcome.RETRY}
        assert lake.sink.published == ()
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert probe_claim(lake, version).status is ClaimStatus.ACQUIRED


class TestIngestDuplicates:
    def test_registers_the_first_notification_of_a_version_and_skips_the_second(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        events = [
            lake.created(version, "message-1"),
            lake.created(version, "message-2"),
        ]

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            events
        )

        assert outcomes == {
            events[0]: IngestOutcome.REGISTERED,
            events[1]: IngestOutcome.DUPLICATE,
        }
        assert receipts.claimed == [version]
        assert lake.sink.published == (
            available(lake, (version, 3), correlation_id="message-1"),
        )


class TestIngestConstruction:
    @pytest.mark.parametrize("max_workers", [0, -1])
    def test_refuses_fewer_than_one_worker(self, max_workers: int) -> None:
        with pytest.raises(IngestError):
            ingest_service(Lake.create(), CONTRACT, max_workers=max_workers)

    @pytest.mark.parametrize("lease", [timedelta(0), timedelta(minutes=-1)])
    def test_refuses_a_lease_that_is_not_positive(self, lease: timedelta) -> None:
        with pytest.raises(IngestError):
            ingest_service(Lake.create(), CONTRACT, lease=lease)


class TestIngestParallelInspection:
    @pytest.mark.parametrize("max_workers", [1, 2, 8])
    def test_lists_objects_sorted_by_key_whatever_the_worker_count(
        self, max_workers: int
    ) -> None:
        lake = active_lake(CONTRACT)
        counted = [
            (put_rows(lake, CONTRACT, f"part-{number}.parquet", number + 1), number + 1)
            for number in range(6)
        ]
        events = [lake.created(version) for version, _ in reversed(counted)]

        outcomes = ingest_service(lake, CONTRACT, max_workers=max_workers).handle_batch(
            events
        )

        assert outcomes == dict.fromkeys(events, IngestOutcome.REGISTERED)
        assert lake.sink.published == (available(lake, *counted),)

    def test_inspects_concurrently_but_never_beyond_the_worker_count(self) -> None:
        lake = active_lake(CONTRACT)
        events = [
            lake.created(put_rows(lake, CONTRACT, f"part-{number}.parquet"))
            for number in range(4)
        ]
        inspectors = ProbingInspectors(rendezvous=2)

        outcomes = ingest_service(
            lake, CONTRACT, inspectors=inspectors, max_workers=2
        ).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.REGISTERED)
        assert inspectors.peak == 2
