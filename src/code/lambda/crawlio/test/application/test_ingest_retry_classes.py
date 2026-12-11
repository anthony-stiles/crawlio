from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.state import ChangeStatus, ClaimStatus, ReceiptStatus
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import FileInspector, InspectionResult
from crawlio.ports.byte_source import ByteSource, ObjectGenerationChanged
from crawlio.ports.receipt_store import ReceiptFenced, StagedEnvelopesTooLarge

from .application_fixtures import (
    ADDITIVE,
    BUCKET,
    DEPLOYMENT,
    Lake,
    partition_key,
    table_contract,
)
from .ingest_fixtures import (
    CONTRACT,
    OTHER_VALUES,
    QUANTITY_FILE,
    RATES_CONTRACT,
    VALUES,
    FlakyReceipts,
    Operation,
    RecordingReceipts,
    ScriptedSink,
    active_lake,
    ingest_service,
    inventory_rows,
    partition_available,
    probe_claim,
    put_rows,
    state_lake,
    untouched_version,
    wrapped,
)

LEASE = timedelta(minutes=15)
PAST_LEASE = LEASE + timedelta(minutes=1)

CUSTOMERS_CONTRACT = table_contract("customers", evolution=ADDITIVE)
ORIGINAL_FILE = inventory_rows(3)
REPLACEMENT_FILE = inventory_rows(4)
UNRELATED_VERSION = untouched_version(
    ObjectKey(BUCKET, "lake/inventory/unrelated.parquet")
)

DISPOSITIONS = {
    IngestOutcome.IGNORED: Disposition.TERMINAL,
    IngestOutcome.DUPLICATE: Disposition.TERMINAL,
    IngestOutcome.REGISTERED: Disposition.TERMINAL,
    IngestOutcome.QUARANTINED: Disposition.TERMINAL,
    IngestOutcome.REJECTED: Disposition.TERMINAL,
    IngestOutcome.NOT_OWNED: Disposition.TERMINAL,
    IngestOutcome.LAYOUT_VIOLATION: Disposition.TERMINAL,
    IngestOutcome.MARKED_EMPTY: Disposition.TERMINAL,
    IngestOutcome.REMOVED: Disposition.TERMINAL,
    IngestOutcome.SUPERSEDED: Disposition.TERMINAL,
    IngestOutcome.OBJECT_REMOVED: Disposition.TERMINAL,
    IngestOutcome.RETRY: Disposition.RETRY,
    IngestOutcome.BUSY: Disposition.RETRY,
    IngestOutcome.POISONED: Disposition.POISON,
}
OUTCOME_CASES = [pytest.param(outcome, id=outcome.name) for outcome in IngestOutcome]


class ObjectReplaced(ObjectGenerationChanged):
    pass


class FailingInspector:
    def __init__(
        self, inspector: FileInspector, failures: Mapping[str, Exception]
    ) -> None:
        self._inspector = inspector
        self._failures = failures

    def inspect(self, source: ByteSource) -> InspectionResult:
        failure = self._failures.get(source.key)
        if failure is not None:
            raise failure

        return self._inspector.inspect(source)


class FailingInspectors(InspectorFactory):
    def __init__(self, failures: Mapping[str, Exception]) -> None:
        super().__init__(PyArrowFooterDecoder())
        self._failures = failures

    def for_contract(self, contract: TableContract) -> FileInspector:
        return FailingInspector(super().for_contract(contract), self._failures)


class FailingCatalog(InMemoryCatalog):
    def __init__(self, table_name: str, failure: Exception) -> None:
        super().__init__()
        self._table_name = table_name
        self._failure = failure

    def get_partitions(
        self, table: CatalogTable, values: Sequence[PartitionValues]
    ) -> Mapping[PartitionValues, CatalogPartition]:
        if table.ref.name == self._table_name:
            raise self._failure

        return super().get_partitions(table, values)


def overwrite_object(lake: Lake) -> ObjectVersion:
    stale = lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", ORIGINAL_FILE)
    lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", REPLACEMENT_FILE)

    return stale


def rejecting_sink() -> ScriptedSink:
    sink = ScriptedSink()
    sink.rejected_types = set(EventType)

    return sink


def raising_sink() -> ScriptedSink:
    sink = ScriptedSink()
    sink.raising = True

    return sink


def limited_receipts(lake: Lake, max_staged_envelopes: int) -> None:
    lake.receipts = InMemoryReceiptStore(lake.clock, max_staged_envelopes)


def claim_statuses(lake: Lake, *versions: ObjectVersion) -> tuple[ClaimStatus, ...]:
    return tuple(probe_claim(lake, version).status for version in versions)


def catalog_failing_for(
    table_name: str, failure: Exception, *contracts: TableContract
) -> Lake:
    lake = Lake.create()
    catalog = FailingCatalog(table_name, failure)
    lake.catalog = catalog
    lake.owned = OwnedCatalog(catalog, DEPLOYMENT)
    for contract in contracts:
        lake.create_table(contract)

    return lake


RECEIPT_FAILURES = [
    pytest.param("claim", RuntimeError("receipt store is down"), id="claim-raises"),
    pytest.param("stage", RuntimeError("receipt store is down"), id="stage-raises"),
    pytest.param("stage", ReceiptFenced(UNRELATED_VERSION), id="stage-fenced"),
    pytest.param(
        "complete", RuntimeError("receipt store is down"), id="complete-raises"
    ),
    pytest.param("complete", ReceiptFenced(UNRELATED_VERSION), id="complete-fenced"),
]
CLASSIFIED_FAILURES = [
    pytest.param(
        ObjectGenerationChanged("part-0.parquet", "e:stale"), id="generation-changed"
    ),
    pytest.param(StagedEnvelopesTooLarge(UNRELATED_VERSION), id="staging-too-large"),
]
UNEXPECTED_FAILURES = [
    pytest.param(RuntimeError("cannot read the object"), id="runtime-error"),
    pytest.param(Exception("cannot read the object"), id="bare-exception"),
]


class TestIngestOutcomeDisposition:
    @pytest.mark.parametrize("outcome", OUTCOME_CASES)
    def test_maps_every_outcome_to_exactly_one_disposition(
        self, outcome: IngestOutcome
    ) -> None:
        assert outcome.disposition is DISPOSITIONS[outcome]


class TestIngestBusyClaim:
    def test_reports_busy_and_leaves_the_holders_claim_untouched(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        lake.receipts.claim(version, LEASE)
        receipts = RecordingReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.BUSY}
        assert outcomes[event].disposition is Disposition.RETRY
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert receipts.staged == {}
        assert receipts.completed == []
        assert probe_claim(lake, version).status is ClaimStatus.BUSY

    def test_registers_a_busy_object_on_redelivery_after_the_lease_expired(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        lake.receipts.claim(version, LEASE)
        service = ingest_service(lake, CONTRACT)
        service.handle_batch([lake.created(version)])
        lake.clock.advance(PAST_LEASE)
        redelivery = lake.created(version, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.REGISTERED}
        assert [envelope.type for envelope in lake.sink.published] == [
            EventType.PARTITION_AVAILABLE
        ]
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_replays_the_envelopes_the_holder_staged_once_its_lease_expired(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        holder = lake.receipts.claim(version, LEASE)
        staged = (wrapped(lake, partition_available(CONTRACT, VALUES, (version, 3))),)
        lake.receipts.stage(holder, staged)
        service = ingest_service(lake, CONTRACT)
        busy_event = lake.created(version)
        busy = service.handle_batch([busy_event])
        published_while_busy = lake.sink.published
        lake.clock.advance(PAST_LEASE)
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert busy == {busy_event: IngestOutcome.BUSY}
        assert published_while_busy == ()
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert lake.sink.published == staged


class TestIngestFailureAttribution:
    @pytest.mark.parametrize("failure", CLASSIFIED_FAILURES)
    def test_retries_every_object_of_a_table_whose_registration_failed(
        self, failure: Exception
    ) -> None:
        lake = catalog_failing_for("inventory", failure, CONTRACT, RATES_CONTRACT)
        first = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        second = put_rows(lake, CONTRACT, OTHER_VALUES, "part-1.parquet", 2)
        mate = put_rows(lake, RATES_CONTRACT, VALUES, "part-0.parquet")
        events = [lake.created(version) for version in (first, second, mate)]

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.RETRY,
            events[2]: IngestOutcome.REGISTERED,
        }
        assert [(each.type, each.table) for each in lake.sink.published] == [
            (EventType.PARTITION_AVAILABLE, "rates")
        ]
        assert claim_statuses(lake, first, second, mate) == (
            ClaimStatus.ACQUIRED,
            ClaimStatus.ACQUIRED,
            ClaimStatus.FINALIZED,
        )

    @pytest.mark.parametrize("failure", CLASSIFIED_FAILURES)
    def test_retries_every_object_of_a_table_whose_schema_confirmation_failed(
        self, failure: Exception
    ) -> None:
        lake, state = state_lake(CONTRACT, RATES_CONTRACT)
        state.fail_recording(ChangeStatus.APPLIED, "inventory", failure)
        first = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        second = lake.put_in_partition(
            CONTRACT, OTHER_VALUES, "b.parquet", QUANTITY_FILE
        )
        mate = lake.put_in_partition(RATES_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        events = [lake.created(version) for version in (first, second, mate)]

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.RETRY,
            events[2]: IngestOutcome.REGISTERED,
        }
        assert claim_statuses(lake, first, second, mate) == (
            ClaimStatus.ACQUIRED,
            ClaimStatus.ACQUIRED,
            ClaimStatus.FINALIZED,
        )

    @pytest.mark.parametrize("failure", CLASSIFIED_FAILURES)
    def test_retries_a_removal_whose_catalog_lookup_failed(
        self, failure: Exception
    ) -> None:
        lake = catalog_failing_for("inventory", failure, CONTRACT, RATES_CONTRACT)
        removal = lake.removed(partition_key(CONTRACT, VALUES, "part-0.parquet"))
        mate = put_rows(lake, RATES_CONTRACT, VALUES, "part-0.parquet")
        creation = lake.created(mate)

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(
            [removal, creation]
        )

        assert outcomes == {
            removal: IngestOutcome.RETRY,
            creation: IngestOutcome.REGISTERED,
        }
        assert [(each.type, each.table) for each in lake.sink.published] == [
            (EventType.PARTITION_AVAILABLE, "rates")
        ]


class TestIngestSupersededObject:
    def test_finalizes_an_overwritten_object_with_a_superseded_receipt(self) -> None:
        lake = active_lake(CONTRACT)
        stale = overwrite_object(lake)
        receipts = RecordingReceipts(lake.receipts)
        event = lake.created(stale)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        reclaimed = probe_claim(lake, stale)
        assert outcomes == {event: IngestOutcome.SUPERSEDED}
        assert outcomes[event].disposition is Disposition.TERMINAL
        assert receipts.staged == {}
        assert receipts.statuses == {stale: ReceiptStatus.SUPERSEDED}
        assert len(receipts.completed) == 1
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert (reclaimed.status, reclaimed.pending) == (ClaimStatus.FINALIZED, ())

    def test_treats_a_redelivered_stale_event_as_a_duplicate(self) -> None:
        lake = active_lake(CONTRACT)
        stale = overwrite_object(lake)
        service = ingest_service(lake, CONTRACT)
        service.handle_batch([lake.created(stale)])
        redelivery = lake.created(stale, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.DUPLICATE}
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert probe_claim(lake, stale).status is ClaimStatus.FINALIZED

    def test_registers_the_batch_mates_of_a_superseded_object(self) -> None:
        lake = active_lake(CONTRACT)
        stale = overwrite_object(lake)
        mate = put_rows(lake, CONTRACT, OTHER_VALUES, "part-1.parquet", 2)
        events = [lake.created(stale), lake.created(mate)]

        outcomes = ingest_service(lake, CONTRACT).handle_batch(events)

        announcement = partition_available(CONTRACT, OTHER_VALUES, (mate, 2))
        assert outcomes == {
            events[0]: IngestOutcome.SUPERSEDED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (wrapped(lake, announcement),)
        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}

    def test_registers_the_generation_that_replaced_the_stale_one(self) -> None:
        lake = active_lake(CONTRACT)
        stale = lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", ORIGINAL_FILE)
        current = lake.put_in_partition(
            CONTRACT, VALUES, "part-0.parquet", REPLACEMENT_FILE
        )
        events = [lake.created(stale), lake.created(current)]

        outcomes = ingest_service(lake, CONTRACT).handle_batch(events)

        announcement = partition_available(CONTRACT, VALUES, (current, 4))
        assert outcomes == {
            events[0]: IngestOutcome.SUPERSEDED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (wrapped(lake, announcement),)

    def test_keeps_a_stale_event_a_duplicate_once_the_same_bytes_are_uploaded_again(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        stale = overwrite_object(lake)
        service = ingest_service(lake, CONTRACT)
        service.handle_batch([lake.created(stale)])
        uploaded = lake.put_in_partition(
            CONTRACT, VALUES, "part-0.parquet", ORIGINAL_FILE
        )
        redelivery = lake.created(stale, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert uploaded.generation == stale.generation
        assert outcomes == {redelivery: IngestOutcome.DUPLICATE}
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert probe_claim(lake, stale).status is ClaimStatus.FINALIZED

    def test_finalizes_an_object_whose_read_raised_a_generation_changed_subclass(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        replaced = ObjectReplaced(version.key.key, version.etag)
        inspectors = FailingInspectors({version.key.key: replaced})
        receipts = RecordingReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(
            lake, CONTRACT, inspectors=inspectors, receipts=receipts
        ).handle_batch([event])

        assert outcomes == {event: IngestOutcome.SUPERSEDED}
        assert receipts.statuses == {version: ReceiptStatus.SUPERSEDED}
        assert lake.sink.published == ()
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED


class TestIngestOversizedStaging:
    def test_poisons_an_object_whose_envelopes_exceed_the_store_limit(self) -> None:
        lake = active_lake(CONTRACT)
        limited_receipts(lake, 0)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        receipts = RecordingReceipts(lake.receipts)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        reclaimed = probe_claim(lake, version)
        assert outcomes == {event: IngestOutcome.POISONED}
        assert outcomes[event].disposition is Disposition.POISON
        assert receipts.completed == []
        assert lake.sink.published == ()
        assert (reclaimed.status, reclaimed.pending) == (ClaimStatus.ACQUIRED, ())

    def test_registers_an_object_whose_envelopes_fit_the_store_limit(self) -> None:
        lake = active_lake(CONTRACT)
        limited_receipts(lake, 1)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert [envelope.type for envelope in lake.sink.published] == [
            EventType.PARTITION_AVAILABLE
        ]

    def test_poisons_only_the_object_whose_envelopes_exceed_the_limit(self) -> None:
        lake = active_lake(CONTRACT, RATES_CONTRACT)
        limited_receipts(lake, 1)
        fitting = put_rows(lake, CONTRACT, VALUES, "part-0.parquet", 2)
        oversized = lake.put_in_partition(
            RATES_CONTRACT, VALUES, "part-0.parquet", QUANTITY_FILE
        )
        events = [lake.created(oversized), lake.created(fitting)]

        outcomes = ingest_service(lake, CONTRACT, RATES_CONTRACT).handle_batch(events)

        announcement = partition_available(CONTRACT, VALUES, (fitting, 2))
        assert outcomes == {
            events[0]: IngestOutcome.POISONED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (wrapped(lake, announcement),)
        assert claim_statuses(lake, oversized, fitting) == (
            ClaimStatus.ACQUIRED,
            ClaimStatus.FINALIZED,
        )

    def test_registers_a_poisoned_object_on_redelivery_after_the_operator_fix(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", version, StagedEnvelopesTooLarge(version))
        service = ingest_service(lake, CONTRACT, receipts=receipts)
        poisoned = lake.created(version)
        failed = service.handle_batch([poisoned])
        receipts.recover()
        redelivery = lake.created(version, "message-2")

        recovered = service.handle_batch([redelivery])

        announcement = partition_available(CONTRACT, VALUES, (version, 3))
        assert failed == {poisoned: IngestOutcome.POISONED}
        assert recovered == {redelivery: IngestOutcome.REGISTERED}
        assert lake.sink.published == (
            wrapped(lake, announcement, correlation_id="message-2"),
        )
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_poisons_a_redelivery_while_the_envelopes_still_exceed_the_limit(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        limited_receipts(lake, 0)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        service = ingest_service(lake, CONTRACT)
        service.handle_batch([lake.created(version)])
        redelivery = lake.created(version, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.POISONED}
        assert lake.sink.published == ()
        assert probe_claim(lake, version).status is ClaimStatus.ACQUIRED

    def test_replays_staged_envelopes_without_staging_them_again(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        sink = rejecting_sink()
        service = ingest_service(lake, CONTRACT, sink=sink, receipts=receipts)
        event = lake.created(version)
        failed = service.handle_batch([event])
        receipts.fail("stage", version, StagedEnvelopesTooLarge(version))
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failed == {event: IngestOutcome.RETRY}
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert [envelope.type for envelope in sink.accepted] == [
            EventType.PARTITION_AVAILABLE
        ]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED


class TestIngestRetriedFailure:
    @pytest.mark.parametrize("failure", UNEXPECTED_FAILURES)
    def test_keeps_retrying_an_object_whose_read_raised_an_unexpected_error(
        self, failure: Exception
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        failures = {version.key.key: failure}
        event = lake.created(version)

        outcomes = ingest_service(
            lake, CONTRACT, inspectors=FailingInspectors(failures)
        ).handle_batch([event])

        assert outcomes == {event: IngestOutcome.RETRY}
        assert outcomes[event].disposition is Disposition.RETRY
        assert lake.sink.published == ()
        assert probe_claim(lake, version).status is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize(("operation", "error"), RECEIPT_FAILURES)
    def test_keeps_retrying_an_object_whose_receipt_operation_failed(
        self, operation: Operation, error: Exception
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail(operation, version, error)
        service = ingest_service(lake, CONTRACT, receipts=receipts)
        event = lake.created(version)
        failed = service.handle_batch([event])
        receipts.recover()
        redelivery = lake.created(version, "message-2")

        recovered = service.handle_batch([redelivery])

        assert failed == {event: IngestOutcome.RETRY}
        assert failed[event].disposition is Disposition.RETRY
        assert recovered == {redelivery: IngestOutcome.REGISTERED}

    @pytest.mark.parametrize("failing_sink", [rejecting_sink, raising_sink])
    def test_keeps_retrying_an_object_the_sink_did_not_accept(
        self, failing_sink: Callable[[], ScriptedSink]
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT, sink=failing_sink()).handle_batch(
            [event]
        )

        reclaimed = probe_claim(lake, version)
        assert outcomes == {event: IngestOutcome.RETRY}
        assert outcomes[event].disposition is Disposition.RETRY
        assert (reclaimed.status, reclaimed.has_pending) == (ClaimStatus.ACQUIRED, True)


class TestIngestMixedBatch:
    def test_reports_each_object_with_its_own_outcome_and_disposition(self) -> None:
        lake = active_lake(CONTRACT, RATES_CONTRACT, CUSTOMERS_CONTRACT)
        limited_receipts(lake, 1)
        busy = put_rows(lake, CONTRACT, VALUES, "busy.parquet")
        superseded = overwrite_object(lake)
        poisoned = lake.put_in_partition(
            RATES_CONTRACT, VALUES, "part-0.parquet", QUANTITY_FILE
        )
        registered = put_rows(lake, CONTRACT, OTHER_VALUES, "part-1.parquet", 2)
        retried = put_rows(lake, CUSTOMERS_CONTRACT, VALUES, "part-0.parquet")
        lake.receipts.claim(busy, LEASE)
        sink = ScriptedSink()
        sink.rejected_pairs = {(EventType.PARTITION_AVAILABLE, "customers")}
        events = [
            lake.created(version)
            for version in (busy, superseded, poisoned, registered, retried)
        ]

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, CUSTOMERS_CONTRACT, sink=sink
        ).handle_batch(events)

        assert [
            (event, outcomes[event], outcomes[event].disposition) for event in events
        ] == [
            (events[0], IngestOutcome.BUSY, Disposition.RETRY),
            (events[1], IngestOutcome.SUPERSEDED, Disposition.TERMINAL),
            (events[2], IngestOutcome.POISONED, Disposition.POISON),
            (events[3], IngestOutcome.REGISTERED, Disposition.TERMINAL),
            (events[4], IngestOutcome.RETRY, Disposition.RETRY),
        ]
        assert len(outcomes) == len(events)
        assert [(each.type, each.table) for each in sink.accepted] == [
            (EventType.PARTITION_AVAILABLE, "inventory")
        ]
        assert lake.catalog_partition_values(CONTRACT) == {OTHER_VALUES}
        assert claim_statuses(
            lake, busy, superseded, poisoned, registered, retried
        ) == (
            ClaimStatus.BUSY,
            ClaimStatus.FINALIZED,
            ClaimStatus.ACQUIRED,
            ClaimStatus.FINALIZED,
            ClaimStatus.ACQUIRED,
        )
