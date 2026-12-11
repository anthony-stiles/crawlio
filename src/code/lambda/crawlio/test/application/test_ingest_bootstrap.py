from collections.abc import Iterable

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import ChangeStatus, ClaimStatus

from .application_fixtures import ADDITIVE_BOOTSTRAP, Lake, table_contract
from .ingest_fixtures import (
    LATER,
    TABLE_REF,
    VALUES,
    FlakyReceipts,
    ScriptedSink,
    ScriptedState,
    bootstrap_schema_changed,
    ingest_service,
    probe_claim,
    put_rows,
    type_counts,
)

BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)
BOOTSTRAP_EVENT_ID = bootstrap_schema_changed(BOOTSTRAP_CONTRACT).event_id
STAGED_BY_A_CREATION = {
    EventType.SCHEMA_CHANGED: 1,
    EventType.PARTITION_AVAILABLE: 1,
}


def bootstrapping_lake() -> tuple[Lake, ScriptedState]:
    lake = Lake.create()
    state = ScriptedState()
    lake.state = state

    return lake, state


def first_object(lake: Lake) -> tuple[ObjectVersion, ObjectEvent]:
    version = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "part-0.parquet")

    return version, lake.created(version)


def published_schema_change_ids(envelopes: Iterable[Envelope]) -> list[str]:
    return [
        envelope.id
        for envelope in envelopes
        if envelope.type is EventType.SCHEMA_CHANGED
    ]


class TestIngestBootstrapDelivery:
    @pytest.mark.parametrize(
        "raising", [False, True], ids=["rejected-by-the-sink", "sink-down"]
    )
    def test_keeps_the_creation_applying_when_schema_changed_is_not_accepted(
        self, raising: bool
    ) -> None:
        lake, state = bootstrapping_lake()
        version, event = first_object(lake)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        sink.raising = raising

        outcomes = ingest_service(lake, BOOTSTRAP_CONTRACT, sink=sink).handle_batch(
            [event]
        )

        pending = probe_claim(lake, version)
        assert outcomes == {event: IngestOutcome.RETRY}
        assert lake.table(BOOTSTRAP_CONTRACT) is not None
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]
        assert (pending.status, type_counts(pending.pending)) == (
            ClaimStatus.ACQUIRED,
            STAGED_BY_A_CREATION,
        )

    def test_replays_the_staged_bootstrap_event_and_confirms_the_creation(self) -> None:
        lake, state = bootstrapping_lake()
        version, event = first_object(lake)
        sink = ScriptedSink()
        sink.rejected_types = {EventType.SCHEMA_CHANGED}
        service = ingest_service(lake, BOOTSTRAP_CONTRACT, sink=sink)
        failure = service.handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        lake.clock.advance(LATER)
        lake.objects.delete(version.key)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failure == {event: IngestOutcome.RETRY}
        assert interim == [ChangeStatus.APPLYING]
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert published_schema_change_ids(
            envelope for attempt in sink.attempts for envelope in attempt
        ) == [BOOTSTRAP_EVENT_ID, BOOTSTRAP_EVENT_ID]
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(
        "new_service", [False, True], ids=["same-service", "new-service"]
    )
    def test_re_emits_the_bootstrap_event_for_a_fresh_claim_with_the_same_event_id(
        self, new_service: bool
    ) -> None:
        lake, state = bootstrapping_lake()
        version, event = first_object(lake)
        receipts = FlakyReceipts(lake.receipts)
        receipts.fail("stage", version, RuntimeError("receipt store is down"))
        service = ingest_service(lake, BOOTSTRAP_CONTRACT, receipts=receipts)
        failure = service.handle_batch([event])
        interim = state.change_statuses(TABLE_REF)
        receipts.recover()
        lake.clock.advance(LATER)
        redelivery = lake.created(version, "message-2")
        retrying = ingest_service(lake, BOOTSTRAP_CONTRACT) if new_service else service

        resumed = retrying.handle_batch([redelivery])

        assert failure == {event: IngestOutcome.RETRY}
        assert interim == [ChangeStatus.APPLYING]
        assert resumed == {redelivery: IngestOutcome.REGISTERED}
        assert published_schema_change_ids(lake.sink.published) == [BOOTSTRAP_EVENT_ID]
        assert type_counts(lake.sink.published) == STAGED_BY_A_CREATION
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_announces_the_creation_only_once(self) -> None:
        lake, state = bootstrapping_lake()
        _, first = first_object(lake)
        later = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "part-1.parquet", rows=4)
        second = lake.created(later)
        service = ingest_service(lake, BOOTSTRAP_CONTRACT)
        service.handle_batch([first])

        outcomes = service.handle_batch([second])

        assert outcomes == {second: IngestOutcome.REGISTERED}
        assert type_counts(lake.sink.published) == {
            EventType.SCHEMA_CHANGED: 1,
            EventType.PARTITION_AVAILABLE: 2,
        }
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
