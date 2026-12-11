from collections import Counter
from dataclasses import dataclass
from itertools import permutations

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.identity import ObjectKey
from crawlio.domain.object_events import ObjectEvent

from .application_fixtures import (
    ADDITIVE,
    BUCKET,
    CORRELATION_ID,
    DATABASE,
    MANUAL,
    SHADOW_DATABASE,
    STRICT,
    Lake,
    partition_key,
    table_contract,
)
from .ingest_fixtures import (
    CONTRACT,
    MANUAL_CONTRACT,
    NOT_PARQUET,
    OTHER_VALUES,
    QUANTITY_FILE,
    STRICT_CONTRACT,
    THIRD_VALUES,
    VALUES,
    ScriptedSink,
    active_lake,
    ingest_service,
    put_rows,
    type_counts,
    untouched_version,
)

SHADOW_CONTRACT = table_contract(
    "customers", database=SHADOW_DATABASE, mode=TableMode.SHADOW, evolution=ADDITIVE
)
MISPLACED_KEY = ObjectKey(BUCKET, "lake/inventory/arrivalYear=2026/part-0.parquet")

MIXED_BATCH_ENVELOPES = (
    (EventType.SCHEMA_CHANGED, "message-1"),
    (EventType.PARTITION_AVAILABLE, "message-1"),
    (EventType.OBJECT_REJECTED, "message-2"),
    (EventType.LAYOUT_VIOLATION, "message-3"),
    (EventType.SCHEMA_CHANGE_PROPOSED, "message-4"),
    (EventType.PARTITION_AVAILABLE, "message-4"),
    (EventType.SCHEMA_QUARANTINED, "message-5"),
    (EventType.PARTITION_EMPTY_CANDIDATE, "message-6"),
)

ORIGINS = [pytest.param(origin, id=origin.value) for origin in EventOrigin]
MODES_AND_DATABASES = [
    pytest.param(TableMode.ACTIVE, DATABASE, id="active"),
    pytest.param(TableMode.SHADOW, SHADOW_DATABASE, id="shadow"),
]
NON_NOTIFICATION_ORIGINS = [
    pytest.param(origin, id=origin.value)
    for origin in EventOrigin
    if origin is not EventOrigin.NOTIFICATION
]
STAGED_AND_RETRY_ORIGINS = [
    pytest.param(staged, retry, id=f"{staged.value}-then-{retry.value}")
    for staged, retry in permutations(EventOrigin, 2)
]


@dataclass(frozen=True, slots=True)
class MixedTables:
    evolving: TableContract
    proposing: TableContract
    quarantining: TableContract

    @classmethod
    def in_mode(cls, mode: TableMode, database: str) -> MixedTables:
        return cls(
            table_contract(evolution=ADDITIVE, mode=mode, database=database),
            table_contract("rates", evolution=MANUAL, mode=mode, database=database),
            table_contract("customers", evolution=STRICT, mode=mode, database=database),
        )

    @property
    def contracts(self) -> tuple[TableContract, ...]:
        return (self.evolving, self.proposing, self.quarantining)

    def stage_batch(self, lake: Lake) -> list[ObjectEvent]:
        lake.add_catalog_partition(self.evolving, THIRD_VALUES)
        evolving = lake.put_in_partition(
            self.evolving, VALUES, "a.parquet", QUANTITY_FILE
        )
        corrupt = lake.put_in_partition(
            self.evolving, OTHER_VALUES, "b.parquet", NOT_PARQUET
        )
        proposing = lake.put_in_partition(
            self.proposing, VALUES, "a.parquet", QUANTITY_FILE
        )
        quarantining = lake.put_in_partition(
            self.quarantining, VALUES, "a.parquet", QUANTITY_FILE
        )
        emptied = partition_key(self.evolving, THIRD_VALUES, "a.parquet")

        return [
            lake.created(evolving, "message-1"),
            lake.created(corrupt, "message-2"),
            lake.created(untouched_version(MISPLACED_KEY), "message-3"),
            lake.created(proposing, "message-4"),
            lake.created(quarantining, "message-5"),
            lake.removed(emptied, "message-6"),
        ]


def published_kinds(lake: Lake) -> list[tuple[EventType, EventOrigin]]:
    return [(envelope.type, envelope.origin) for envelope in lake.sink.published]


def rejecting_everything() -> ScriptedSink:
    sink = ScriptedSink()
    sink.rejected_types = set(EventType)

    return sink


def evolving_rejected_and_misplaced(lake: Lake) -> list[ObjectEvent]:
    evolving = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
    corrupt = lake.put_in_partition(CONTRACT, OTHER_VALUES, "b.parquet", NOT_PARQUET)

    return [
        lake.created(evolving),
        lake.created(corrupt),
        lake.created(untouched_version(MISPLACED_KEY)),
    ]


class TestDefaultOrigin:
    def test_stamps_notification_when_the_batch_gives_no_origin(self) -> None:
        lake = active_lake(CONTRACT)
        events = evolving_rejected_and_misplaced(lake)

        ingest_service(lake, CONTRACT).handle_batch(events)

        assert type_counts(lake.sink.published) == {
            EventType.SCHEMA_CHANGED: 1,
            EventType.PARTITION_AVAILABLE: 1,
            EventType.OBJECT_REJECTED: 1,
            EventType.LAYOUT_VIOLATION: 1,
        }
        assert {envelope.origin for envelope in lake.sink.published} == {
            EventOrigin.NOTIFICATION
        }

    def test_publishes_the_same_envelopes_as_an_explicit_notification_batch(
        self,
    ) -> None:
        defaulted = active_lake(CONTRACT)
        explicit = active_lake(CONTRACT)
        defaulted_events = evolving_rejected_and_misplaced(defaulted)
        explicit_events = evolving_rejected_and_misplaced(explicit)

        ingest_service(defaulted, CONTRACT).handle_batch(defaulted_events)
        ingest_service(explicit, CONTRACT).handle_batch(
            explicit_events, origin=EventOrigin.NOTIFICATION
        )

        assert len(defaulted.sink.published) == 4
        assert defaulted.sink.published == explicit.sink.published


class TestEveryEnvelopeKindCarriesTheBatchOrigin:
    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_schema_change_and_the_announcement_of_a_registration(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event], origin=origin)

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert published_kinds(lake) == [
            (EventType.SCHEMA_CHANGED, origin),
            (EventType.PARTITION_AVAILABLE, origin),
        ]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_schema_proposal_of_a_manual_table(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(MANUAL_CONTRACT)
        version = lake.put_in_partition(
            MANUAL_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, MANUAL_CONTRACT).handle_batch(
            [event], origin=origin
        )

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert published_kinds(lake) == [
            (EventType.SCHEMA_CHANGE_PROPOSED, origin),
            (EventType.PARTITION_AVAILABLE, origin),
        ]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_quarantine_of_a_strict_table(self, origin: EventOrigin) -> None:
        lake = active_lake(STRICT_CONTRACT)
        version = lake.put_in_partition(
            STRICT_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, STRICT_CONTRACT).handle_batch(
            [event], origin=origin
        )

        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert published_kinds(lake) == [(EventType.SCHEMA_QUARANTINED, origin)]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_rejection_of_a_corrupt_object(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT)
        corrupt = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", NOT_PARQUET)
        event = lake.created(corrupt)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event], origin=origin)

        assert outcomes == {event: IngestOutcome.REJECTED}
        assert published_kinds(lake) == [(EventType.OBJECT_REJECTED, origin)]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_layout_violation_of_a_misplaced_object(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT)
        event = lake.created(untouched_version(MISPLACED_KEY))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event], origin=origin)

        assert outcomes == {event: IngestOutcome.LAYOUT_VIOLATION}
        assert published_kinds(lake) == [(EventType.LAYOUT_VIOLATION, origin)]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_empty_candidate_of_a_removed_object(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        event = lake.removed(partition_key(CONTRACT, VALUES, "a.parquet"))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event], origin=origin)

        assert outcomes == {event: IngestOutcome.MARKED_EMPTY}
        assert published_kinds(lake) == [(EventType.PARTITION_EMPTY_CANDIDATE, origin)]

    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_the_removal_of_an_expired_object(self, origin: EventOrigin) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        event = lake.expired(partition_key(CONTRACT, VALUES, "a.parquet"))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event], origin=origin)

        assert outcomes == {event: IngestOutcome.REMOVED}
        assert published_kinds(lake) == [(EventType.PARTITION_REMOVED, origin)]

    @pytest.mark.parametrize(("mode", "database"), MODES_AND_DATABASES)
    @pytest.mark.parametrize("origin", ORIGINS)
    def test_stamps_every_kind_of_a_mixed_batch_across_tables(
        self, origin: EventOrigin, mode: TableMode, database: str
    ) -> None:
        tables = MixedTables.in_mode(mode, database)
        lake = active_lake(*tables.contracts)
        events = tables.stage_batch(lake)

        outcomes = ingest_service(lake, *tables.contracts).handle_batch(
            events, origin=origin
        )

        assert list(outcomes.values()) == [
            IngestOutcome.REGISTERED,
            IngestOutcome.REJECTED,
            IngestOutcome.LAYOUT_VIOLATION,
            IngestOutcome.REGISTERED,
            IngestOutcome.QUARANTINED,
            IngestOutcome.MARKED_EMPTY,
        ]
        assert Counter(
            (envelope.type, envelope.mode, envelope.origin, envelope.correlation_id)
            for envelope in lake.sink.published
        ) == Counter(
            (event_type, mode, origin, correlation_id)
            for event_type, correlation_id in MIXED_BATCH_ENVELOPES
        )

    @pytest.mark.parametrize("origin", NON_NOTIFICATION_ORIGINS)
    def test_combines_the_origin_with_each_contract_mode_and_event_correlation(
        self, origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT, SHADOW_CONTRACT)
        active = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        shadow = lake.put_in_partition(
            SHADOW_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )
        events = [lake.created(active, "message-1"), lake.created(shadow, "message-2")]

        ingest_service(lake, CONTRACT, SHADOW_CONTRACT).handle_batch(
            events, origin=origin
        )

        assert {
            (
                envelope.database,
                envelope.table,
                envelope.type,
                envelope.mode,
                envelope.origin,
                envelope.correlation_id,
            )
            for envelope in lake.sink.published
        } == {
            (database, table, event_type, mode, origin, correlation_id)
            for database, table, mode, correlation_id in (
                (DATABASE, "inventory", TableMode.ACTIVE, "message-1"),
                (SHADOW_DATABASE, "customers", TableMode.SHADOW, "message-2"),
            )
            for event_type in (EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE)
        }
        assert len(lake.sink.published) == 4


class TestOriginIsNotPartOfEventIdentity:
    @pytest.mark.parametrize("origin", NON_NOTIFICATION_ORIGINS)
    def test_publishes_the_event_ids_a_notification_batch_would_publish(
        self, origin: EventOrigin
    ) -> None:
        notified = active_lake(CONTRACT)
        stamped = active_lake(CONTRACT)
        notified_events = evolving_rejected_and_misplaced(notified)
        stamped_events = evolving_rejected_and_misplaced(stamped)

        ingest_service(notified, CONTRACT).handle_batch(notified_events)
        ingest_service(stamped, CONTRACT).handle_batch(stamped_events, origin=origin)

        assert len(stamped.sink.published) == 4
        assert [envelope.id for envelope in stamped.sink.published] == [
            envelope.id for envelope in notified.sink.published
        ]


class TestReplayedEnvelopes:
    @pytest.mark.parametrize(
        ("staged_origin", "retry_origin"), STAGED_AND_RETRY_ORIGINS
    )
    def test_publishes_staged_envelopes_with_the_origin_they_were_staged_with(
        self, staged_origin: EventOrigin, retry_origin: EventOrigin
    ) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        failed = lake.created(version)
        failures = service.handle_batch([failed], origin=staged_origin)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery], origin=retry_origin)

        assert failures == {failed: IngestOutcome.RETRY}
        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert sink.accepted == list(sink.attempts[0])
        assert [
            (envelope.type, envelope.origin, envelope.correlation_id)
            for envelope in sink.accepted
        ] == [
            (EventType.SCHEMA_CHANGED, staged_origin, CORRELATION_ID),
            (EventType.PARTITION_AVAILABLE, staged_origin, CORRELATION_ID),
        ]

    def test_keeps_the_staged_origin_when_the_retry_batch_gives_no_origin(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "a.parquet")
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        service.handle_batch([lake.created(version)], origin=EventOrigin.RECONCILE)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert replayed == {redelivery: IngestOutcome.REGISTERED}
        assert [envelope.origin for envelope in sink.accepted] == [
            EventOrigin.RECONCILE
        ]

    def test_stamps_a_new_object_with_the_batch_origin_next_to_a_replayed_one(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        staged = put_rows(lake, CONTRACT, VALUES, "a.parquet")
        fresh = put_rows(lake, CONTRACT, OTHER_VALUES, "b.parquet")
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        service.handle_batch([lake.created(staged)], origin=EventOrigin.RECONCILE)
        sink.recover()
        events = [lake.created(staged, "message-2"), lake.created(fresh, "message-3")]

        outcomes = service.handle_batch(events, origin=EventOrigin.OPERATOR)

        assert set(outcomes.values()) == {IngestOutcome.REGISTERED}
        assert [
            (envelope.origin, envelope.correlation_id) for envelope in sink.accepted
        ] == [
            (EventOrigin.RECONCILE, CORRELATION_ID),
            (EventOrigin.OPERATOR, "message-3"),
        ]


class TestConsecutiveBatches:
    def test_gives_each_batch_its_own_origin_on_one_service(self) -> None:
        lake = active_lake(CONTRACT)
        versions = [
            put_rows(lake, CONTRACT, values, "a.parquet")
            for values in (VALUES, OTHER_VALUES, THIRD_VALUES)
        ]
        service = ingest_service(lake, CONTRACT)

        service.handle_batch([lake.created(versions[0])], origin=EventOrigin.RECONCILE)
        service.handle_batch([lake.created(versions[1])], origin=EventOrigin.OPERATOR)
        service.handle_batch([lake.created(versions[2])])

        assert [envelope.origin for envelope in lake.sink.published] == [
            EventOrigin.RECONCILE,
            EventOrigin.OPERATOR,
            EventOrigin.NOTIFICATION,
        ]

    def test_does_not_carry_a_failed_batch_origin_into_the_next_batch(self) -> None:
        lake = active_lake(CONTRACT)
        failing = put_rows(lake, CONTRACT, VALUES, "a.parquet")
        later = put_rows(lake, CONTRACT, OTHER_VALUES, "b.parquet")
        sink = rejecting_everything()
        service = ingest_service(lake, CONTRACT, sink=sink)
        service.handle_batch([lake.created(failing)], origin=EventOrigin.OPERATOR)
        sink.recover()

        service.handle_batch([lake.created(later)])

        assert [envelope.origin for envelope in sink.accepted] == [
            EventOrigin.NOTIFICATION
        ]
