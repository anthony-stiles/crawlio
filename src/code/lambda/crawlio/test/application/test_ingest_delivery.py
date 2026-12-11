from collections import Counter
from collections.abc import Iterable

import pytest
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.ingest import IngestOutcome
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    Envelope,
    EventType,
    PartitionRemoved,
    SchemaChangeCause,
    SchemaChanged,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    ClaimStatus,
    PartitionStatus,
)

from .application_fixtures import (
    BUCKET,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    Lake,
    partition_key,
)
from .ingest_fixtures import (
    CONTRACT,
    DIRECTORY,
    LATER,
    MANUAL_CONTRACT,
    NOT_PARQUET,
    QUANTITY_FILE,
    RATES_CONTRACT,
    RATES_REF,
    STRICT_CONTRACT,
    TABLE_REF,
    VALUES,
    FlakyReceipts,
    ScriptedSink,
    ingest_service,
    inventory_rows,
    partition_ref,
    probe_claim,
    schema_of,
    state_lake,
    type_counts,
    wrapped,
)

EXPIRED_KEY = partition_key(CONTRACT, VALUES, "a.parquet")
MISPLACED_VERSION = ObjectVersion(
    ObjectKey(BUCKET, "lake/inventory/arrivalYear=2026/part-0.parquet"),
    10,
    "etag-misplaced",
)
STAGED_BY_AN_EVOLUTION = {
    EventType.SCHEMA_CHANGED: 1,
    EventType.PARTITION_AVAILABLE: 1,
}
NO_SCHEMA_CHANGE_CASES = [
    pytest.param(CONTRACT, inventory_rows(3), id="plain-data"),
    pytest.param(MANUAL_CONTRACT, QUANTITY_FILE, id="proposed-column"),
    pytest.param(STRICT_CONTRACT, QUANTITY_FILE, id="quarantined-column"),
    pytest.param(CONTRACT, NOT_PARQUET, id="rejected-object"),
]


def evolving_object(
    lake: Lake, contract: TableContract = CONTRACT, file_name: str = "a.parquet"
) -> tuple[ObjectVersion, ObjectEvent]:
    version = lake.put_in_partition(contract, VALUES, file_name, QUANTITY_FILE)

    return version, lake.created(version)


def schema_changed_ids(envelopes: Iterable[Envelope]) -> list[str]:
    return [
        envelope.id
        for envelope in envelopes
        if envelope.type is EventType.SCHEMA_CHANGED
    ]


def schema_changed_id_of(change: ChangeRecord) -> str:
    return SchemaChanged(
        change.table,
        change.id,
        tuple(resolved.change for resolved in change.changes),
        INVENTORY_SCHEMA.fingerprint(),
        change.observed_fingerprint,
        NOW,
        SchemaChangeCause.INGEST,
    ).event_id


def removed_envelope(lake: Lake) -> Envelope:
    return wrapped(
        lake,
        PartitionRemoved(
            partition_ref(CONTRACT, VALUES), DIRECTORY, "lifecycle_expired", NOW
        ),
    )


def expiring_partition(
    lake: Lake, contract: TableContract = CONTRACT, correlation_id: str = "message-1"
) -> ObjectEvent:
    lake.add_catalog_partition(contract, VALUES)

    return lake.expired(partition_key(contract, VALUES, "a.parquet"), correlation_id)


class TestIngestSchemaDelivery:
    def test_applies_the_change_once_schema_changed_was_published(self) -> None:
        lake, state = state_lake(CONTRACT)
        _, event = evolving_object(lake)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert schema_of(lake, CONTRACT) == INVENTORY_WITH_QUANTITY
        assert type_counts(lake.sink.published) == STAGED_BY_AN_EVOLUTION
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]

    @pytest.mark.parametrize(
        "raising", [False, True], ids=["rejected-by-the-sink", "sink-down"]
    )
    def test_keeps_the_change_applying_when_schema_changed_is_not_accepted(
        self, raising: bool
    ) -> None:
        lake, state = state_lake(CONTRACT)
        version, event = evolving_object(lake)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        sink.raising = raising

        outcomes = ingest_service(lake, CONTRACT, sink=sink).handle_batch([event])

        pending = probe_claim(lake, version)
        assert outcomes == {event: IngestOutcome.RETRY}
        assert schema_of(lake, CONTRACT) == INVENTORY_WITH_QUANTITY
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]
        assert (pending.status, type_counts(pending.pending)) == (
            ClaimStatus.ACQUIRED,
            STAGED_BY_AN_EVOLUTION,
        )

    def test_retries_only_the_table_whose_schema_changed_was_rejected(self) -> None:
        lake, state = state_lake(CONTRACT, RATES_CONTRACT)
        inventory, inventory_event = evolving_object(lake)
        rates, rates_event = evolving_object(lake, RATES_CONTRACT)
        sink = ScriptedSink()
        sink.rejected_pairs = {(EventType.SCHEMA_CHANGED, "inventory")}

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch([inventory_event, rates_event])

        assert outcomes == {
            inventory_event: IngestOutcome.RETRY,
            rates_event: IngestOutcome.REGISTERED,
        }
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]
        assert state.change_statuses(RATES_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, inventory).status is ClaimStatus.ACQUIRED
        assert probe_claim(lake, rates).status is ClaimStatus.FINALIZED

    def test_applies_the_change_after_replaying_the_staged_envelopes(self) -> None:
        lake, state = state_lake(CONTRACT)
        sink = ScriptedSink(on_publish=state.start_counting_reads)
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        service = ingest_service(lake, CONTRACT, sink=sink)
        version, event = evolving_object(lake)
        failure = service.handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        lake.clock.advance(LATER)
        lake.objects.delete(version.key)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        attempted = schema_changed_ids(sink.attempts[0])
        assert failure == {event: IngestOutcome.RETRY}
        assert interim == [ChangeStatus.APPLYING]
        assert len(attempted) == 1
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert schema_changed_ids(sink.accepted) == attempted
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED
        assert state.reads_after_publish == [TABLE_REF]

    @pytest.mark.parametrize(
        "new_service", [False, True], ids=["same-service", "new-service"]
    )
    def test_resumes_the_applying_change_for_a_fresh_claim_with_the_same_event_id(
        self, new_service: bool
    ) -> None:
        lake, state = state_lake(CONTRACT)
        version, event = evolving_object(lake)
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", version, RuntimeError("receipt store is down"))
        service = ingest_service(lake, CONTRACT, receipts=receipts)
        failure = service.handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        (change,) = state.change_records(TABLE_REF)
        receipts.recover()
        lake.clock.advance(LATER)
        redelivery = lake.created(version, "message-2")
        retrying = ingest_service(lake, CONTRACT) if new_service else service

        resumed = retrying.handle_batch([redelivery])

        assert failure == {event: IngestOutcome.RETRY}
        assert interim == [ChangeStatus.APPLYING]
        assert resumed == {redelivery: IngestOutcome.REGISTERED}
        assert schema_changed_ids(lake.sink.published) == [schema_changed_id_of(change)]
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_resumes_the_applying_change_after_the_receipt_was_lost(self) -> None:
        lake, state = state_lake(CONTRACT)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        version, event = evolving_object(lake)
        ingest_service(lake, CONTRACT, sink=sink).handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        sink.recover()
        lost_receipts = InMemoryReceiptStore(lake.clock)
        redelivery = lake.created(version, "message-2")

        resumed = ingest_service(
            lake, CONTRACT, sink=sink, receipts=lost_receipts
        ).handle_batch([redelivery])

        attempted = schema_changed_ids(sink.attempts[0])
        assert interim == [ChangeStatus.APPLYING]
        assert len(attempted) == 1
        assert resumed == {redelivery: IngestOutcome.REGISTERED}
        assert schema_changed_ids(sink.accepted) == attempted
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]


class TestIngestSchemaConfirmation:
    def test_leaves_the_receipt_open_when_the_confirmation_fails(self) -> None:
        lake, state = state_lake(CONTRACT, RATES_CONTRACT)
        inventory, inventory_event = evolving_object(lake)
        rates, rates_event = evolving_object(lake, RATES_CONTRACT)
        state.fail_recording(
            ChangeStatus.APPLIED, "inventory", RuntimeError("state store is down")
        )
        sink = ScriptedSink()

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch([inventory_event, rates_event])

        pending = probe_claim(lake, inventory)
        assert outcomes == {
            inventory_event: IngestOutcome.RETRY,
            rates_event: IngestOutcome.REGISTERED,
        }
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]
        assert state.change_statuses(RATES_REF) == [ChangeStatus.APPLIED]
        assert (pending.status, type_counts(pending.pending)) == (
            ClaimStatus.ACQUIRED,
            STAGED_BY_AN_EVOLUTION,
        )
        assert probe_claim(lake, rates).status is ClaimStatus.FINALIZED
        assert type_counts(sink.accepted) == {
            EventType.SCHEMA_CHANGED: 2,
            EventType.PARTITION_AVAILABLE: 2,
        }

    def test_applies_the_change_when_a_failed_confirmation_is_redelivered(
        self,
    ) -> None:
        lake, state = state_lake(CONTRACT)
        version, event = evolving_object(lake)
        state.fail_recording(
            ChangeStatus.APPLIED, "inventory", RuntimeError("state store is down")
        )
        sink = ScriptedSink()
        service = ingest_service(lake, CONTRACT, sink=sink)
        failure = service.handle_batch([event])
        staged = probe_claim(lake, version).pending
        state.recover()
        lake.clock.advance(LATER)
        lake.objects.delete(version.key)
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failure == {event: IngestOutcome.RETRY}
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert set(sink.attempts[-1]) == set(staged)
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_confirms_the_change_before_completing_the_receipt(self) -> None:
        lake, state = state_lake(CONTRACT)
        version, event = evolving_object(lake)
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("complete", version, RuntimeError("receipt store is down"))
        service = ingest_service(lake, CONTRACT, receipts=receipts)
        failure = service.handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        receipts.recover()
        lake.clock.advance(LATER)
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failure == {event: IngestOutcome.RETRY}
        assert interim == [ChangeStatus.APPLIED]
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_reads_the_applying_changes_once_per_table_to_confirm(self) -> None:
        lake, state = state_lake(CONTRACT, RATES_CONTRACT)
        sink = ScriptedSink(on_publish=state.start_counting_reads)
        events = [
            evolving_object(lake, CONTRACT, "a.parquet")[1],
            evolving_object(lake, CONTRACT, "b.parquet")[1],
            evolving_object(lake, RATES_CONTRACT)[1],
        ]

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.REGISTERED)
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert state.change_statuses(RATES_REF) == [ChangeStatus.APPLIED]
        assert Counter(state.reads_after_publish) == {TABLE_REF: 1, RATES_REF: 1}

    @pytest.mark.parametrize(("contract", "data"), NO_SCHEMA_CHANGE_CASES)
    def test_reads_no_changes_when_the_batch_published_no_schema_changed(
        self, contract: TableContract, data: bytes
    ) -> None:
        lake, state = state_lake(contract)
        sink = ScriptedSink(on_publish=state.start_counting_reads)
        version = lake.put_in_partition(contract, VALUES, "a.parquet", data)

        ingest_service(lake, contract, sink=sink).handle_batch([lake.created(version)])

        assert len(sink.attempts) == 1
        assert type_counts(sink.accepted)[EventType.SCHEMA_CHANGED] == 0
        assert state.reads_after_publish == []

    def test_reads_no_changes_for_a_removal_or_a_layout_violation(self) -> None:
        lake, state = state_lake(CONTRACT)
        sink = ScriptedSink(on_publish=state.start_counting_reads)
        events = [lake.created(MISPLACED_VERSION), expiring_partition(lake)]

        outcomes = ingest_service(lake, CONTRACT, sink=sink).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.LAYOUT_VIOLATION,
            events[1]: IngestOutcome.REMOVED,
        }
        assert state.reads_after_publish == []


class TestIngestRemovalDelivery:
    def test_removes_the_partition_state_once_partition_removed_was_published(
        self,
    ) -> None:
        lake, state = state_lake(CONTRACT)
        event = expiring_partition(lake)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REMOVED}
        assert lake.sink.published == (removed_envelope(lake),)
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert state.partition_status(TABLE_REF, VALUES) is PartitionStatus.REMOVED

    def test_keeps_the_partition_state_when_partition_removed_is_rejected(
        self,
    ) -> None:
        lake, state = state_lake(CONTRACT)
        event = expiring_partition(lake)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.PARTITION_REMOVED}

        outcomes = ingest_service(lake, CONTRACT, sink=sink).handle_batch([event])

        assert outcomes == {event: IngestOutcome.RETRY}
        assert sink.accepted == []
        assert state.partition_status(TABLE_REF, VALUES) is not PartitionStatus.REMOVED

    def test_republishes_the_same_partition_removed_id_on_redelivery(self) -> None:
        lake, state = state_lake(CONTRACT)
        event = expiring_partition(lake)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.PARTITION_REMOVED}
        service = ingest_service(lake, CONTRACT, sink=sink)
        service.handle_batch([event])
        lake.clock.advance(LATER)
        sink.recover()
        redelivery = lake.expired(EXPIRED_KEY, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.REMOVED}
        assert [envelope.id for envelope in sink.accepted] == [
            removed_envelope(lake).id
        ]
        assert [envelope.id for envelope in sink.attempts[0]] == [
            removed_envelope(lake).id
        ]
        assert state.partition_status(TABLE_REF, VALUES) is PartitionStatus.REMOVED

    def test_retries_only_the_table_whose_partition_removed_was_rejected(
        self,
    ) -> None:
        lake, state = state_lake(CONTRACT, RATES_CONTRACT)
        events = [
            expiring_partition(lake, CONTRACT),
            expiring_partition(lake, RATES_CONTRACT),
        ]
        sink = ScriptedSink()
        sink.rejected_pairs = {(EventType.PARTITION_REMOVED, "inventory")}

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.RETRY,
            events[1]: IngestOutcome.REMOVED,
        }
        assert state.partition_status(TABLE_REF, VALUES) is not PartitionStatus.REMOVED
        assert state.partition_status(RATES_REF, VALUES) is PartitionStatus.REMOVED

    def test_republishes_the_same_partition_removed_id_after_a_failed_confirmation(
        self,
    ) -> None:
        lake, state = state_lake(CONTRACT)
        event = expiring_partition(lake)
        state.fail_saving(PartitionStatus.REMOVED, RuntimeError("state store is down"))
        sink = ScriptedSink()
        service = ingest_service(lake, CONTRACT, sink=sink)
        failure = service.handle_batch([event])
        interim = state.partition_status(TABLE_REF, VALUES)
        state.recover()
        lake.clock.advance(LATER)
        redelivery = lake.expired(EXPIRED_KEY, "message-2")

        outcomes = service.handle_batch([redelivery])

        removed_id = removed_envelope(lake).id
        assert failure == {event: IngestOutcome.RETRY}
        assert interim is not PartitionStatus.REMOVED
        assert outcomes == {redelivery: IngestOutcome.REMOVED}
        assert [envelope.id for envelope in sink.accepted] == [removed_id, removed_id]
        assert state.partition_status(TABLE_REF, VALUES) is PartitionStatus.REMOVED
