import threading

import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.schema_committer import change_id
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import (
    EventOrigin,
    EventType,
    LayoutViolation,
    ObjectRejected,
    PartitionEmptyCandidate,
    PartitionRemoved,
    SchemaQuarantined,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    ClaimStatus,
    Receipt,
    ReceiptStatus,
)

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    BUCKET,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    SHADOW_DATABASE,
    UNPARTITIONED_LAYOUT,
    Lake,
    partition_key,
    table_contract,
)
from .ingest_fixtures import (
    CONTRACT,
    DIRECTORY,
    LATER,
    MANUAL_CONTRACT,
    NOT_PARQUET,
    OTHER_VALUES,
    QUANTITY_FILE,
    RATES_CONTRACT,
    STRICT_CONTRACT,
    TABLE_REF,
    TEXT_ID_FILE,
    THIRD_VALUES,
    VALUES,
    CountingSink,
    RecordingReceipts,
    active_lake,
    bootstrap_schema_changed,
    counting_lake,
    ingest_service,
    inventory_rows,
    partition_available,
    partition_ref,
    probe_claim,
    put_rows,
    schema_of,
    type_counts,
    untouched_version,
    wrapped,
)
from .schema_committer_fixtures import applied_bootstrap_of

FOREIGN_DEPLOYMENT = "other-prod"

BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)
UNPARTITIONED_CONTRACT = table_contract(layout=UNPARTITIONED_LAYOUT, evolution=ADDITIVE)
EXCLUDING_CONTRACT = table_contract(evolution=ADDITIVE, exclude=("**/*.crc",))
SHADOW_CONTRACT = table_contract(
    "customers", database=SHADOW_DATABASE, mode=TableMode.SHADOW, evolution=ADDITIVE
)

MISPLACED_KEY = ObjectKey(BUCKET, "lake/inventory/arrivalYear=2026/part-0.parquet")
MISPLACED_VERSION = ObjectVersion(MISPLACED_KEY, 10, "etag-misplaced")
MISPLACED_REASON = "expected 4 partition segments in 'arrivalYear=2026/part-0.parquet'"

IGNORED_KEYS = [
    pytest.param(
        ObjectKey("other-lake", partition_key(CONTRACT, VALUES, "a.parquet").key),
        id="other-bucket",
    ),
    pytest.param(ObjectKey(BUCKET, "elsewhere/a.parquet"), id="outside-the-tables"),
    pytest.param(partition_key(CONTRACT, VALUES, "_SUCCESS"), id="success-marker"),
    pytest.param(partition_key(CONTRACT, VALUES, "a.parquet.crc"), id="excluded"),
    pytest.param(partition_key(CONTRACT, VALUES, ""), id="directory-marker"),
]
QUARANTINE_CASES = [
    pytest.param(STRICT_CONTRACT, QUANTITY_FILE, id="strict-with-a-new-column"),
    pytest.param(MANUAL_CONTRACT, TEXT_ID_FILE, id="type-conflict"),
]
FOREIGN_OWNERS = [
    pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
    pytest.param(None, id="missing-owner"),
]


class TestIngestNewPartition:
    def test_registers_the_partition_and_finalizes_the_receipt(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        location = lake.catalog.partition_descriptor(TABLE_REF, VALUES).location
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert location == DIRECTORY
        assert lake.sink.published == (
            wrapped(lake, partition_available(CONTRACT, VALUES, (version, 3))),
        )
        assert receipts.completed == [
            Receipt(
                version,
                ReceiptStatus.COMMITTED,
                partition_ref(CONTRACT, VALUES),
                INVENTORY_SCHEMA.fingerprint(),
                RecordCount.exact(3),
                TABLE_REF,
                last_modified=version.last_modified,
            )
        ]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_reports_a_redelivered_object_as_duplicate_and_publishes_nothing(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        service = ingest_service(lake, CONTRACT)
        service.handle_batch([lake.created(version)])
        redelivery = lake.created(version, "message-2")

        outcomes = service.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.DUPLICATE}
        assert len(lake.sink.published) == 1

    def test_announces_new_data_in_an_already_registered_partition(self) -> None:
        lake, catalog = counting_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        catalog.creations.clear()
        version = put_rows(lake, CONTRACT, VALUES, "part-1.parquet", rows=4)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert catalog.creations == []
        assert lake.sink.published == (
            wrapped(lake, partition_available(CONTRACT, VALUES, (version, 4))),
        )

    def test_stamps_partition_available_with_the_clock_at_handling_time(self) -> None:
        lake = active_lake(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)
        lake.clock.advance(LATER)

        ingest_service(lake, CONTRACT).handle_batch([event])

        assert lake.sink.published == (
            wrapped(
                lake,
                partition_available(CONTRACT, VALUES, (version, 3), at=NOW + LATER),
            ),
        )


class TestIngestSeveralObjects:
    def test_lists_two_objects_of_one_partition_sorted_by_key_in_one_event(
        self,
    ) -> None:
        lake, catalog = counting_lake(CONTRACT)
        first = put_rows(lake, CONTRACT, VALUES, "part-0.parquet", rows=2)
        second = put_rows(lake, CONTRACT, VALUES, "part-1.parquet", rows=4)
        events = [lake.created(second), lake.created(first)]
        catalog.creations.clear()

        outcomes = ingest_service(lake, CONTRACT).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.REGISTERED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert lake.sink.published == (
            wrapped(
                lake, partition_available(CONTRACT, VALUES, (first, 2), (second, 4))
            ),
        )
        assert catalog.created_values() == [("inventory", {VALUES})]
        assert probe_claim(lake, first).status is ClaimStatus.FINALIZED
        assert probe_claim(lake, second).status is ClaimStatus.FINALIZED

    def test_registers_several_partitions_with_one_create_and_one_publish_call(
        self,
    ) -> None:
        lake, catalog = counting_lake(CONTRACT)
        versions = {
            values: put_rows(lake, CONTRACT, values, "part-0.parquet")
            for values in (VALUES, OTHER_VALUES, THIRD_VALUES)
        }
        sink = CountingSink()
        catalog.creations.clear()
        catalog.thread_ids.clear()

        ingest_service(lake, CONTRACT, sink=sink, max_workers=4).handle_batch(
            [lake.created(version) for version in versions.values()]
        )

        assert catalog.created_values() == [("inventory", set(versions))]
        assert len(sink.calls) == 1
        assert sorted(sink.published, key=lambda envelope: envelope.id) == sorted(
            (
                wrapped(lake, partition_available(CONTRACT, values, (version, 3)))
                for values, version in versions.items()
            ),
            key=lambda envelope: envelope.id,
        )
        assert catalog.thread_ids == [threading.get_ident()]
        assert sink.thread_ids == [threading.get_ident()]


class TestIngestSchemaEvolution:
    def test_evolves_the_table_and_publishes_schema_changed_with_the_partition(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert schema_of(lake, CONTRACT) == INVENTORY_WITH_QUANTITY
        assert type_counts(lake.sink.published) == {
            EventType.SCHEMA_CHANGED: 1,
            EventType.PARTITION_AVAILABLE: 1,
        }
        assert receipts.completed[0].fingerprint == (
            INVENTORY_WITH_QUANTITY.fingerprint()
        )

    def test_lets_later_objects_see_the_table_evolved_by_an_earlier_one(self) -> None:
        lake = active_lake(CONTRACT)
        versions = [
            lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE),
            put_rows(lake, CONTRACT, VALUES, "b.parquet"),
            lake.put_in_partition(CONTRACT, VALUES, "c.parquet", QUANTITY_FILE),
        ]
        events = [lake.created(version) for version in versions]

        outcomes = ingest_service(lake, CONTRACT).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.REGISTERED)
        assert schema_of(lake, CONTRACT) == INVENTORY_WITH_QUANTITY
        assert type_counts(lake.sink.published) == {
            EventType.SCHEMA_CHANGED: 1,
            EventType.PARTITION_AVAILABLE: 1,
        }

    def test_proposes_a_new_column_of_a_manual_table_and_still_registers(
        self,
    ) -> None:
        lake = active_lake(MANUAL_CONTRACT)
        version = lake.put_in_partition(
            MANUAL_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(
            lake, MANUAL_CONTRACT, receipts=receipts
        ).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert schema_of(lake, MANUAL_CONTRACT) == INVENTORY_SCHEMA
        assert lake.catalog_partition_values(MANUAL_CONTRACT) == {VALUES}
        assert type_counts(lake.sink.published) == {
            EventType.SCHEMA_CHANGE_PROPOSED: 1,
            EventType.PARTITION_AVAILABLE: 1,
        }
        assert receipts.statuses == {version: ReceiptStatus.COMMITTED}


class TestIngestQuarantine:
    @pytest.mark.parametrize(("contract", "data"), QUARANTINE_CASES)
    def test_quarantines_the_object_without_registering_its_partition(
        self, contract: TableContract, data: bytes
    ) -> None:
        lake = active_lake(contract)
        version = lake.put_in_partition(contract, VALUES, "a.parquet", data)
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, contract, receipts=receipts).handle_batch(
            [event]
        )

        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert lake.catalog_partition_values(contract) == set()
        assert schema_of(lake, contract) == INVENTORY_SCHEMA
        assert type_counts(lake.sink.published) == {EventType.SCHEMA_QUARANTINED: 1}
        assert receipts.statuses == {version: ReceiptStatus.QUARANTINED}
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_publishes_one_schema_quarantined_for_objects_with_the_same_schema(
        self,
    ) -> None:
        lake = active_lake(STRICT_CONTRACT)
        versions = [
            lake.put_in_partition(STRICT_CONTRACT, values, "a.parquet", QUANTITY_FILE)
            for values in (VALUES, OTHER_VALUES)
        ]
        events = [lake.created(version) for version in versions]
        sink = CountingSink()

        outcomes = ingest_service(lake, STRICT_CONTRACT, sink=sink).handle_batch(events)

        assert outcomes == dict.fromkeys(events, IngestOutcome.QUARANTINED)
        assert len(sink.calls) == 1
        assert type_counts(sink.published) == {EventType.SCHEMA_QUARANTINED: 1}

    def test_quarantines_a_missing_table_and_announces_it_then_sees_it_once_created(
        self,
    ) -> None:
        lake = Lake.create()
        missing = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        receipts = RecordingReceipts(lake.receipts)
        service = ingest_service(lake, CONTRACT, receipts=receipts)
        first = lake.created(missing)

        quarantined = service.handle_batch([first])

        assert quarantined == {first: IngestOutcome.QUARANTINED}
        assert lake.table(CONTRACT) is None
        announcement = SchemaQuarantined.table_missing(TABLE_REF, missing, NOW)
        assert lake.sink.published == (wrapped(lake, announcement),)
        assert receipts.statuses == {missing: ReceiptStatus.QUARANTINED}
        assert probe_claim(lake, missing).status is ClaimStatus.FINALIZED

        lake.create_table(CONTRACT)
        later = put_rows(lake, CONTRACT, VALUES, "part-1.parquet", rows=4)
        event = lake.created(later)

        registered = service.handle_batch([event])

        assert registered == {event: IngestOutcome.REGISTERED}
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}


class TestIngestBootstrap:
    def test_creates_the_missing_table_then_announces_it_and_registers_the_partition(
        self,
    ) -> None:
        lake = Lake.create()
        version = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(
            lake, BOOTSTRAP_CONTRACT, receipts=receipts
        ).handle_batch([event])

        table = lake.table(BOOTSTRAP_CONTRACT)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert table is not None
        assert (table.schema, table.owner) == (INVENTORY_SCHEMA, DEPLOYMENT)
        assert lake.catalog_partition_values(BOOTSTRAP_CONTRACT) == {VALUES}
        assert lake.sink.published == (
            wrapped(
                lake, bootstrap_schema_changed(BOOTSTRAP_CONTRACT), BOOTSTRAP_CONTRACT
            ),
            wrapped(
                lake,
                partition_available(BOOTSTRAP_CONTRACT, VALUES, (version, 3)),
                BOOTSTRAP_CONTRACT,
            ),
        )
        assert receipts.completed == [
            Receipt(
                version,
                ReceiptStatus.COMMITTED,
                partition_ref(BOOTSTRAP_CONTRACT, VALUES),
                INVENTORY_SCHEMA.fingerprint(),
                RecordCount.exact(3),
                TABLE_REF,
                last_modified=version.last_modified,
            )
        ]

    def test_confirms_the_creation_once_the_events_are_published(self) -> None:
        lake = Lake.create()
        version = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "part-0.parquet")

        ingest_service(lake, BOOTSTRAP_CONTRACT).handle_batch([lake.created(version)])

        assert list(lake.state.changes(TABLE_REF)) == [
            ChangeRecord(
                change_id(TABLE_REF, INVENTORY_SCHEMA.fingerprint(), None),
                TABLE_REF,
                ChangeStatus.APPLIED,
                applied_bootstrap_of(INVENTORY_SCHEMA),
                INVENTORY_SCHEMA.fingerprint(),
                version,
                None,
                NOW,
                None,
                INVENTORY_SCHEMA.fingerprint(),
            )
        ]


class TestIngestOwnership:
    @pytest.mark.parametrize("owner", FOREIGN_OWNERS)
    def test_leaves_a_foreign_table_untouched_and_registers_an_owned_one(
        self, owner: str | None
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT, owner=owner)
        lake.create_table(RATES_CONTRACT)
        foreign = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        owned = put_rows(lake, RATES_CONTRACT, VALUES, "a.parquet")
        events = [lake.created(foreign), lake.created(owned)]
        receipts = RecordingReceipts(lake.receipts)
        service = ingest_service(lake, CONTRACT, RATES_CONTRACT, receipts=receipts)

        outcomes = service.handle_batch(events)
        redelivery = lake.created(foreign, "message-2")
        redelivered = service.handle_batch([redelivery])

        assert outcomes == {
            events[0]: IngestOutcome.NOT_OWNED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert schema_of(lake, CONTRACT) == INVENTORY_SCHEMA
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert lake.catalog_partition_values(RATES_CONTRACT) == {VALUES}
        assert [envelope.table for envelope in lake.sink.published] == ["rates"]
        assert receipts.statuses == {
            foreign: ReceiptStatus.IGNORED,
            owned: ReceiptStatus.COMMITTED,
        }
        assert redelivered == {redelivery: IngestOutcome.DUPLICATE}


class TestIngestRejection:
    def test_rejects_a_corrupt_object_and_registers_the_good_one_next_to_it(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        key = partition_key(CONTRACT, VALUES, "part-0.parquet")
        corrupt = lake.put(key, NOT_PARQUET)
        good = put_rows(lake, CONTRACT, VALUES, "part-1.parquet", rows=2)
        events = [lake.created(corrupt), lake.created(good)]
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            events
        )

        rejection = ObjectRejected(
            TABLE_REF, corrupt, f"{key.key} is not a parquet file", NOW
        )
        assert outcomes == {
            events[0]: IngestOutcome.REJECTED,
            events[1]: IngestOutcome.REGISTERED,
        }
        assert set(lake.sink.published) == {
            wrapped(lake, rejection),
            wrapped(lake, partition_available(CONTRACT, VALUES, (good, 2))),
        }
        assert receipts.statuses == {
            corrupt: ReceiptStatus.REJECTED,
            good: ReceiptStatus.COMMITTED,
        }
        assert probe_claim(lake, corrupt).status is ClaimStatus.FINALIZED


class TestIngestResolution:
    @pytest.mark.parametrize("key", IGNORED_KEYS)
    def test_ignores_untracked_keys_without_claiming_a_receipt(
        self, key: ObjectKey
    ) -> None:
        lake = active_lake(EXCLUDING_CONTRACT)
        event = lake.created(untouched_version(key))
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(
            lake, EXCLUDING_CONTRACT, receipts=receipts
        ).handle_batch([event])

        assert outcomes == {event: IngestOutcome.IGNORED}
        assert receipts.claimed == []
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(EXCLUDING_CONTRACT) == set()

    def test_publishes_layout_violation_for_a_misplaced_key_without_a_receipt(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        event = lake.created(MISPLACED_VERSION, "message-9")
        redelivery = lake.created(MISPLACED_VERSION, "message-10")
        receipts = RecordingReceipts(lake.receipts)
        service = ingest_service(lake, CONTRACT, receipts=receipts)

        outcomes = service.handle_batch([event])
        lake.clock.advance(LATER)
        redelivered = service.handle_batch([redelivery])

        violation = LayoutViolation(TABLE_REF, MISPLACED_KEY, MISPLACED_REASON, NOW)
        assert outcomes == {event: IngestOutcome.LAYOUT_VIOLATION}
        assert redelivered == {redelivery: IngestOutcome.LAYOUT_VIOLATION}
        assert lake.sink.published == (
            wrapped(lake, violation, CONTRACT, "message-9"),
            wrapped(lake, violation, CONTRACT, "message-10"),
        )
        assert receipts.claimed == []
        assert lake.catalog_partition_values(CONTRACT) == set()


class TestIngestUnpartitionedTable:
    def test_registers_without_partition_available_or_registrar_calls(self) -> None:
        lake, catalog = counting_lake(UNPARTITIONED_CONTRACT)
        key = partition_key(UNPARTITIONED_CONTRACT, (), "part-0.parquet")
        version = lake.put(key, inventory_rows(3))
        event = lake.created(version)
        receipts = RecordingReceipts(lake.receipts)
        sink = CountingSink()
        catalog.creations.clear()

        outcomes = ingest_service(
            lake, UNPARTITIONED_CONTRACT, sink=sink, receipts=receipts
        ).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert catalog.creations == []
        assert sink.calls == []
        assert receipts.completed == [
            Receipt(
                version,
                ReceiptStatus.COMMITTED,
                None,
                INVENTORY_SCHEMA.fingerprint(),
                RecordCount.exact(3),
                TABLE_REF,
                last_modified=version.last_modified,
            )
        ]
        assert probe_claim(lake, version).status is ClaimStatus.FINALIZED

    def test_publishes_only_the_commit_events_of_an_unpartitioned_table(self) -> None:
        lake = active_lake(UNPARTITIONED_CONTRACT)
        key = partition_key(UNPARTITIONED_CONTRACT, (), "part-0.parquet")
        event = lake.created(lake.put(key, QUANTITY_FILE))

        outcomes = ingest_service(lake, UNPARTITIONED_CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert type_counts(lake.sink.published) == {EventType.SCHEMA_CHANGED: 1}


class TestIngestEnvelopes:
    def test_wraps_envelopes_as_notification_with_the_event_correlation_id(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)

        ingest_service(lake, CONTRACT).handle_batch(
            [lake.created(version, "message-7")]
        )

        assert len(lake.sink.published) == 2
        assert {
            (
                envelope.origin,
                envelope.correlation_id,
                envelope.mode,
                envelope.deployment,
                envelope.crawlio_version,
                (envelope.database, envelope.table),
            )
            for envelope in lake.sink.published
        } == {
            (
                EventOrigin.NOTIFICATION,
                "message-7",
                TableMode.ACTIVE,
                DEPLOYMENT,
                CRAWLIO_VERSION,
                (DATABASE, "inventory"),
            )
        }

    @pytest.mark.parametrize(
        ("first_file", "second_file", "correlation_id"),
        [
            ("part-0.parquet", "part-1.parquet", "message-1"),
            ("part-1.parquet", "part-0.parquet", "message-2"),
        ],
    )
    def test_gives_a_shared_partition_available_the_correlation_id_of_its_first_listed(
        self, first_file: str, second_file: str, correlation_id: str
    ) -> None:
        lake = active_lake(CONTRACT)
        first = put_rows(lake, CONTRACT, VALUES, first_file, rows=2)
        second = put_rows(lake, CONTRACT, VALUES, second_file, rows=4)

        ingest_service(lake, CONTRACT).handle_batch(
            [lake.created(first, "message-1"), lake.created(second, "message-2")]
        )

        assert [e.correlation_id for e in lake.sink.published] == [correlation_id]

    def test_writes_the_shadow_table_and_wraps_its_envelopes_as_shadow(self) -> None:
        lake = active_lake(SHADOW_CONTRACT)
        version = put_rows(lake, SHADOW_CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, SHADOW_CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert lake.catalog_partition_values(SHADOW_CONTRACT) == {VALUES}
        assert lake.sink.published == (
            wrapped(
                lake,
                partition_available(SHADOW_CONTRACT, VALUES, (version, 3)),
                SHADOW_CONTRACT,
            ),
        )
        assert lake.sink.published[0].mode is TableMode.SHADOW


class TestIngestRemoval:
    def test_marks_a_partition_empty_when_its_last_object_is_removed(self) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        event = lake.removed(partition_key(CONTRACT, VALUES, "a.parquet"), "message-4")
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        candidate = PartitionEmptyCandidate(
            partition_ref(CONTRACT, VALUES), DIRECTORY, NOW, NOW
        )
        assert outcomes == {event: IngestOutcome.MARKED_EMPTY}
        assert lake.sink.published == (wrapped(lake, candidate, CONTRACT, "message-4"),)
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert (receipts.claimed, receipts.completed) == ([], [])

    def test_removes_an_empty_partition_when_its_object_expires(self) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        event = lake.expired(partition_key(CONTRACT, VALUES, "a.parquet"))
        receipts = RecordingReceipts(lake.receipts)

        outcomes = ingest_service(lake, CONTRACT, receipts=receipts).handle_batch(
            [event]
        )

        removed = PartitionRemoved(
            partition_ref(CONTRACT, VALUES), DIRECTORY, "lifecycle_expired", NOW
        )
        assert outcomes == {event: IngestOutcome.REMOVED}
        assert lake.sink.published == (wrapped(lake, removed),)
        assert lake.catalog_partition_values(CONTRACT) == set()
        assert (receipts.claimed, receipts.completed) == ([], [])

    @pytest.mark.parametrize("expires", [False, True], ids=["removed", "expired"])
    def test_ignores_a_removal_while_the_partition_still_holds_data(
        self, expires: bool
    ) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        put_rows(lake, CONTRACT, VALUES, "part-1.parquet")
        key = partition_key(CONTRACT, VALUES, "a.parquet")
        event = lake.expired(key) if expires else lake.removed(key)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.IGNORED}
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_ignores_the_removal_of_an_untracked_key(self) -> None:
        lake = active_lake(CONTRACT)
        event = lake.removed(ObjectKey(BUCKET, "elsewhere/a.parquet"))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.IGNORED}
        assert lake.sink.published == ()

    def test_leaves_the_partition_of_a_foreign_table_alone(self) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT, owner=FOREIGN_DEPLOYMENT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        event = lake.expired(partition_key(CONTRACT, VALUES, "a.parquet"))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.NOT_OWNED}
        assert lake.sink.published == ()
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_wraps_the_removal_envelope_with_the_shadow_mode(self) -> None:
        lake = active_lake(SHADOW_CONTRACT)
        lake.add_catalog_partition(SHADOW_CONTRACT, VALUES)
        event = lake.removed(partition_key(SHADOW_CONTRACT, VALUES, "a.parquet"))

        ingest_service(lake, SHADOW_CONTRACT).handle_batch([event])

        assert [(e.type, e.mode) for e in lake.sink.published] == [
            (EventType.PARTITION_EMPTY_CANDIDATE, TableMode.SHADOW)
        ]


class TestIngestBatchPublishing:
    def test_publishes_a_whole_mixed_batch_in_one_call(self) -> None:
        lake, catalog = counting_lake(CONTRACT, RATES_CONTRACT)
        lake.add_catalog_partition(CONTRACT, OTHER_VALUES)
        inventory = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        rates = put_rows(lake, RATES_CONTRACT, VALUES, "part-0.parquet")
        events = [
            lake.created(inventory),
            lake.created(rates),
            lake.created(MISPLACED_VERSION),
            lake.removed(partition_key(CONTRACT, OTHER_VALUES, "part-9.parquet")),
        ]
        sink = CountingSink()
        catalog.creations.clear()

        outcomes = ingest_service(
            lake, CONTRACT, RATES_CONTRACT, sink=sink
        ).handle_batch(events)

        assert outcomes == {
            events[0]: IngestOutcome.REGISTERED,
            events[1]: IngestOutcome.REGISTERED,
            events[2]: IngestOutcome.LAYOUT_VIOLATION,
            events[3]: IngestOutcome.MARKED_EMPTY,
        }
        assert len(sink.calls) == 1
        assert type_counts(sink.published) == {
            EventType.PARTITION_AVAILABLE: 2,
            EventType.LAYOUT_VIOLATION: 1,
            EventType.PARTITION_EMPTY_CANDIDATE: 1,
        }
        assert sorted(catalog.created_values(), key=lambda item: item[0]) == [
            ("inventory", {VALUES}),
            ("rates", {VALUES}),
        ]

    def test_makes_no_publish_call_and_no_claim_when_there_is_nothing_to_do(
        self,
    ) -> None:
        lake = active_lake(CONTRACT)
        sink = CountingSink()
        receipts = RecordingReceipts(lake.receipts)
        ignored = lake.created(untouched_version(ObjectKey(BUCKET, "elsewhere/a.csv")))
        service = ingest_service(lake, CONTRACT, sink=sink, receipts=receipts)

        outcomes = service.handle_batch([ignored])
        empty = service.handle_batch([])

        assert outcomes == {ignored: IngestOutcome.IGNORED}
        assert empty == {}
        assert sink.calls == []
        assert receipts.claimed == []

    def test_reports_an_outcome_for_every_event_of_a_mixed_batch(self) -> None:
        lake = active_lake(CONTRACT)
        lake.add_catalog_partition(CONTRACT, OTHER_VALUES)
        good = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        corrupt = lake.put(
            partition_key(CONTRACT, VALUES, "part-1.parquet"), NOT_PARQUET
        )
        marker = untouched_version(partition_key(CONTRACT, VALUES, "_SUCCESS"))
        removal = partition_key(CONTRACT, OTHER_VALUES, "part-9.parquet")
        events = {
            "ignored": lake.created(marker),
            "violation": lake.created(MISPLACED_VERSION),
            "registered": lake.created(good),
            "rejected": lake.created(corrupt),
            "duplicate": lake.created(good, "message-2"),
            "removal": lake.removed(removal),
        }

        outcomes = ingest_service(lake, CONTRACT).handle_batch(list(events.values()))

        assert outcomes == {
            events["ignored"]: IngestOutcome.IGNORED,
            events["violation"]: IngestOutcome.LAYOUT_VIOLATION,
            events["registered"]: IngestOutcome.REGISTERED,
            events["rejected"]: IngestOutcome.REJECTED,
            events["duplicate"]: IngestOutcome.DUPLICATE,
            events["removal"]: IngestOutcome.MARKED_EMPTY,
        }

    def test_keeps_the_first_outcome_when_the_same_event_appears_twice(self) -> None:
        lake = active_lake(CONTRACT)
        event = lake.created(put_rows(lake, CONTRACT, VALUES, "part-0.parquet"))

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event, event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert len(lake.sink.published) == 1
