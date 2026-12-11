import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta

import pytest
from botocore.stub import Stubber
from crawlio.adapters.faults.crash_plan import CrashTiming, FailurePoint, PortCall
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.object_store import StoredObjectSource, sha256_checksum_of
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.domain.events import Envelope, EventOrigin
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import Claim, ObjectReceipts, Receipt, ReceiptStatus
from crawlio.handlers.aws_runtime import AwsClients, AwsPorts
from crawlio.handlers.ingest import SqsBatchIngest
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.errors import TransientError
from moto import mock_aws

from ...adapters.aws.conftest import RealAwsCallBlocked
from ...formats.test_parquet_inspector import parquet_file_bytes, wide_table
from ..aws_fixtures import OBJECTS_TABLE, MotoLake, new_session, runtime_settings
from ..runtime_fixtures import (
    BOOTSTRAP_EVOLUTION,
    CRAWLIO_VERSION,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    RATES,
    config_document,
    event_bus_sink,
    inventory_key,
    inventory_parquet,
    inventory_with_numeric_name_parquet,
    inventory_with_quantity_parquet,
    log_sink,
    parse_config,
    table_entry,
)
from ..sqs_fixtures import created_notification, sqs_event, sqs_record
from .e2e_lifecycle_support import (
    AP_KEY,
    EU_KEY,
    INVENTORY_NAME,
    NO_FAILURES,
    QUANTITY_KEY,
    US_KEY,
    bootstrapped_world,
    quarantined_world,
    refresh_command,
)
from .e2e_moto_world import MotoWorld
from .e2e_notifications import S3Write, SqsMessage
from .e2e_orders_flavours import ETAG, SHA256, VERSIONED, Flavour
from .e2e_orders_observed import (
    DUPLICATE,
    SUPERSEDED,
    IngestLog,
    Nested,
    ObservedWorld,
    Reconciled,
)
from .e2e_orders_receipts import only_receipt, without_completion_time
from .e2e_orders_rewrites import Change, Rewrite, rewritten
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY, AWAITING_W4_OBJECT_REMOVED
from .e2e_world import CONFIG_OBJECT_KEY, CrawlioWorld

LOCAL_AWS_ENDPOINT = "http://127.0.0.1:9"
ONE_HOUR = timedelta(hours=1)
ONE_SECOND = timedelta(seconds=1)


class TestWorldObservations:
    def test_fresh_worlds_have_independent_stores_and_repeatable_inputs(self) -> None:
        first, second = VERSIONED.world(), VERSIONED.world()
        written = first.put(EU_KEY, inventory_parquet())
        first_message = first.message(written)
        assert first.deliver(first_message) == NO_FAILURES
        first.advance(ONE_HOUR)

        assert second.catalog_snapshot().tables == ()
        assert second.published() == ()
        assert second.receipts_for(EU_KEY).final == ()
        assert second.calls() == ()
        second_write = second.put(EU_KEY, inventory_parquet())
        assert (
            second_write.notified_version.version_id
            == written.notified_version.version_id
        )
        assert second_write.notified_version.last_modified == NOW
        second_message = second.message(second_write)
        assert second_message == first_message
        assert second.deliver(second_message) == NO_FAILURES
        assert first.partition_available_ids_for(
            EU_KEY
        ) == second.partition_available_ids_for(EU_KEY)

    def test_partition_schema_drift_changes_the_snapshot(self) -> None:
        world = bootstrapped_world()
        catalog = world.stores.catalog
        original_table = catalog.get_table(INVENTORY_REF)
        assert original_table is not None
        assert (
            world.deliver(world.put(EU_KEY, inventory_with_quantity_parquet()))
            == NO_FAILURES
        )
        before = world.catalog_snapshot()
        [partition] = catalog.get_partitions(original_table, [("eu",)]).values()
        original_descriptor = catalog.partition_descriptor(
            INVENTORY_REF, partition.values
        )
        assert original_descriptor.schema != original_table.schema

        catalog.delete_partitions(original_table, [partition.values])
        catalog.create_partitions(original_table, [partition])

        assert (
            catalog.partition_descriptor(INVENTORY_REF, partition.values).schema
            == original_table.schema
        )
        assert world.catalog_snapshot() != before

    def test_s3_counter_includes_archive_io(self) -> None:
        world = ETAG.world()
        archive = world.ports().archive

        uri = archive.put("reconcile/example.json", b"[]")
        payload = archive.get(uri)

        assert payload == b"[]"
        assert world.s3_reads() == 2

    def test_glue_counter_includes_version_calls_during_a_delivery(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = ETAG.world()
        write = world.put(US_KEY, inventory_parquet())
        assert world.deliver(write) == NO_FAILURES
        versions = world.ports().table_versions

        def list_versions() -> None:
            tuple(versions.list_versions(INVENTORY_REF))

        world.when(PortCall.RECEIPTS_CLAIM, list_versions)

        delivery = ObservedWorld(world, IngestLog(caplog)).deliver(write)

        assert delivery.outcomes == {DUPLICATE: 1}
        assert world.calls_to(PortCall.TABLE_VERSIONS_LIST_VERSIONS) == 1
        assert delivery.spent.glue_calls == 1


class TestOfflineAws:
    def test_guard_intercepts_the_closed_loopback_endpoint(self) -> None:
        s3 = new_session().client("s3", endpoint_url=LOCAL_AWS_ENDPOINT)

        with pytest.raises(RealAwsCallBlocked, match=LOCAL_AWS_ENDPOINT):
            s3.list_buckets()

    def test_moto_same_schema_writes_create_dynamo_receipts_without_glue_versions(
        self,
    ) -> None:
        document = config_document(
            sinks=[event_bus_sink()], evolution=BOOTSTRAP_EVOLUTION
        )
        with mock_aws():
            world = MotoWorld.create(document)
            assert world.ingest(world.put(US_KEY, inventory_parquet())) == NO_FAILURES
            versions = world.glue_table_version_count(INVENTORY)
            keys = [inventory_key(f"part-{number}.parquet") for number in (1, 2, 3)]

            for key in keys:
                assert world.ingest(world.put(key, inventory_parquet())) == NO_FAILURES

            assert world.lake.item_count(OBJECTS_TABLE) == 1 + len(keys)
            assert world.glue_table_version_count(INVENTORY) == versions

    @AWAITING_W4_OBJECT_REMOVED
    @pytest.mark.parametrize(
        ("error_code", "pin"),
        [
            pytest.param("NoSuchKey", {"IfMatch": '"etag"'}, id="missing-key"),
            pytest.param(
                "NoSuchVersion", {"VersionId": "version-1"}, id="missing-version"
            ),
        ],
    )
    def test_s3_missing_generation_finalizes_as_removed(
        self, error_code: str, pin: dict[str, str]
    ) -> None:
        with mock_aws():
            session = new_session()
            settings = runtime_settings()
            lake = MotoLake.create(session, settings)
            s3 = session.client("s3", endpoint_url=LOCAL_AWS_ENDPOINT)
            clients = replace(AwsClients.from_session(session), s3=s3)
            ports = AwsPorts(clients, settings, ManualClock(NOW)).ports()
            config = parse_config(config_document(evolution=BOOTSTRAP_EVOLUTION))
            handler = SqsBatchIngest(
                CrawlioRuntime(config, ports, False, CRAWLIO_VERSION)
            )
            version = ObjectVersion(EU_KEY, 64, "etag", "f", pin.get("VersionId"))
            record = sqs_record("missing-generation", created_notification(version))

            with Stubber(s3) as stub:
                stub.add_client_error(
                    "get_object",
                    service_error_code=error_code,
                    http_status_code=404,
                    expected_params={
                        "Bucket": EU_KEY.bucket,
                        "Key": EU_KEY.key,
                        "Range": "bytes=0-63",
                        **pin,
                    },
                )
                assert handler.handle(sqs_event(record)) == NO_FAILURES
                stub.assert_no_pending_responses()

            receipts = ports.receipts.receipts_for_object(EU_KEY)
            assert [receipt.status for receipt in receipts.final] == [
                ReceiptStatus.REMOVED
            ]
            assert receipts.in_flight == ()
            assert (
                lake.glue.get_tables(DatabaseName=INVENTORY_REF.database)["TableList"]
                == []
            )


def interrupt_range(
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[], object],
    occurrence: int,
    timing: CrashTiming,
) -> list[tuple[int, int]]:
    original = StoredObjectSource.read_range
    reads: list[tuple[int, int]] = []

    def read(source: StoredObjectSource, offset: int, length: int) -> bytes:
        if source.key != EU_KEY.key:
            return original(source, offset, length)
        reads.append((offset, length))
        if len(reads) == occurrence and timing is CrashTiming.BEFORE:
            change()
        data = original(source, offset, length)
        if len(reads) == occurrence and timing is CrashTiming.AFTER:
            change()

        return data

    monkeypatch.setattr(StoredObjectSource, "read_range", read)

    return reads


class TestGenerationFence:
    @pytest.mark.parametrize("flavour", [ETAG, SHA256], ids=str)
    def test_overwrite_between_footer_reads_never_commits_old_evidence(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        flavour: Flavour,
    ) -> None:
        world = flavour.world()
        assert (
            world.deliver(flavour.put(world, US_KEY, inventory_parquet()))
            == NO_FAILURES
        )
        older = flavour.put(world, EU_KEY, parquet_file_bytes(wide_table(1000)))
        newest: list[S3Write] = []
        reads = interrupt_range(
            monkeypatch,
            lambda: newest.append(
                flavour.put(world, EU_KEY, inventory_with_quantity_parquet())
            ),
            2,
            CrashTiming.BEFORE,
        )

        aborted = ObservedWorld(world, IngestLog(caplog)).deliver(older)

        [tail, follow_up] = reads
        assert follow_up[0] + follow_up[1] == tail[0]
        assert aborted.outcomes == {SUPERSEDED: 1}
        assert aborted.spent.catalog_writes == aborted.spent.published == 0
        assert only_receipt(world, EU_KEY).status is ReceiptStatus.SUPERSEDED
        [replacement] = newest
        assert world.deliver(replacement) == NO_FAILURES
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )
        assert len(world.partition_available_ids_for(EU_KEY)) == 1

    def test_sha256_is_fenced_even_when_the_etag_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = SHA256.world()
        body = inventory_parquet()
        older = SHA256.put(world, EU_KEY, body)
        new_checksum = sha256_checksum_of(inventory_with_quantity_parquet())
        reads = interrupt_range(
            monkeypatch,
            lambda: world.stores.objects.put(EU_KEY, body, new_checksum),
            1,
            CrashTiming.AFTER,
        )

        aborted = ObservedWorld(world, IngestLog(caplog)).deliver(older)

        assert len(reads) == 1
        assert aborted.outcomes == {SUPERSEDED: 1}
        assert aborted.spent.catalog_writes == aborted.spent.published == 0
        assert only_receipt(world, EU_KEY).status is ReceiptStatus.SUPERSEDED
        assert world.catalog_snapshot().tables == ()


class TestReconcileBoundaries:
    def test_driver_plans_and_summarizes_two_tables_independently(self) -> None:
        entry = table_entry(RATES)
        world = CrawlioWorld.memory(
            config_document(
                tables=[table_entry(INVENTORY), entry], evolution=BOOTSTRAP_EVOLUTION
            )
        )
        rates_key = replace(AP_KEY, key=AP_KEY.key.replace("/inventory/", "/rates/"))
        world.put(EU_KEY, inventory_parquet())
        world.put(rates_key, inventory_parquet())

        run = world.reconcile(apply=False)

        inventory, rates = run.for_table(INVENTORY), run.for_table(RATES)
        assert inventory.execution_arn != rates.execution_arn
        assert inventory.plan["key"] != rates.plan["key"]
        assert [item.values for item in inventory.items] == [("eu",)]
        assert [item.values for item in rates.items] == [("ap",)]
        assert [table.summary["succeeded"] for table in (inventory, rates)] == [1, 1]

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_recent_replays_only_unseen_objects_inside_the_lookback(self) -> None:
        entry = table_entry(INVENTORY, reconcile={"lookbackHours": 1})
        world = CrawlioWorld.memory(
            config_document(tables=[entry], evolution=BOOTSTRAP_EVOLUTION)
        )
        assert world.deliver(world.put(US_KEY, inventory_parquet())) == NO_FAILURES
        older = inventory_key("earlier.parquet", "eu")
        world.put(older, inventory_parquet())
        world.advance(ONE_HOUR + ONE_SECOND)
        world.put(EU_KEY, inventory_parquet())

        run = world.reconcile().for_table(INVENTORY)

        assert run.failures == ()
        assert world.partition_available_ids_for(older) == ()
        assert world.receipts_for(older) == ObjectReceipts()
        assert only_receipt(world, EU_KEY).status is ReceiptStatus.COMMITTED

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_all_replays_missing_partitions_without_replaying_existing_ones(
        self,
    ) -> None:
        world = bootstrapped_world()
        already_cataloged = inventory_key("part-dropped.parquet")
        world.put(already_cataloged, inventory_parquet())
        world.put(EU_KEY, inventory_parquet())

        run = world.reconcile(scope="all").for_table(INVENTORY)

        assert run.failures == ()
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )
        assert world.receipts_for(already_cataloged) == ObjectReceipts()
        assert world.partition_available_ids_for(already_cataloged) == ()
        assert only_receipt(world, EU_KEY).status is ReceiptStatus.COMMITTED

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_reconcile_cannot_register_a_corrupt_object_from_a_valid_sample(
        self,
    ) -> None:
        world = bootstrapped_world()
        corrupt = inventory_key("earlier.parquet", "eu")
        world.put(corrupt, b"not parquet")
        world.put(EU_KEY, inventory_parquet())

        world.reconcile()

        assert world.partition_available_ids_for(corrupt) == ()
        assert only_receipt(world, corrupt).status is ReceiptStatus.REJECTED
        assert only_receipt(world, EU_KEY).status is ReceiptStatus.COMMITTED

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_repair_of_catalog_drift_emits_no_object_events(self) -> None:
        world = bootstrapped_world()
        table = world.stores.catalog.get_table(INVENTORY_REF)
        assert table is not None
        world.stores.catalog.delete_partitions(table, [("us",)])
        before = world.published(), world.receipts_for(US_KEY)

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert (world.published(), world.receipts_for(US_KEY)) == before

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_reconcile_skips_an_object_owned_by_an_in_flight_notification(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = bootstrapped_world()
        write = world.put(EU_KEY, inventory_parquet())
        observed = ObservedWorld(world, IngestLog(caplog))
        nested = Nested[Reconciled]()

        def while_in_flight() -> Reconciled:
            assert world.receipts_for(EU_KEY).in_flight == (write.notified_version,)

            return observed.reconcile()

        world.when(
            PortCall.RECEIPTS_CLAIM,
            nested.capture(while_in_flight),
            timing=CrashTiming.AFTER,
        )

        response = world.deliver(write)

        assert response == NO_FAILURES
        during_claim = nested.single
        assert during_claim.run.for_table(INVENTORY).failures == ()
        assert during_claim.spent.catalog_writes == during_claim.spent.published == 0
        assert len(world.partition_available_ids_for(EU_KEY)) == 1

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_reconcile_recovers_the_current_s3_version_after_a_dropped_notification(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = VERSIONED.world()
        assert world.deliver(world.put(US_KEY, inventory_parquet())) == NO_FAILURES
        world.put(EU_KEY, inventory_parquet())
        current = world.put(EU_KEY, inventory_with_quantity_parquet())

        world.reconcile()

        assert (
            only_receipt(world, EU_KEY).version.generation
            == current.notified_version.generation
        )
        [event_id] = world.partition_available_ids_for(EU_KEY)
        assert [
            event.origin for event in world.published() if event.id == event_id
        ] == [EventOrigin.RECONCILE]
        late = ObservedWorld(world, IngestLog(caplog)).deliver(current)
        assert late.outcomes == {DUPLICATE: 1}
        assert late.spent.catalog_writes == late.spent.published == 0


class TestStagedIntent:
    @pytest.mark.parametrize("change", list(Change), ids=str)
    def test_replay_preserves_the_actual_staged_envelopes_and_receipt(
        self, monkeypatch: pytest.MonkeyPatch, change: Change
    ) -> None:
        document = config_document(
            sinks=[log_sink(), event_bus_sink()], evolution=BOOTSTRAP_EVOLUTION
        )
        world = CrawlioWorld.memory(document)
        assert world.deliver(world.put(US_KEY, inventory_parquet())) == NO_FAILURES
        message = world.message(world.put(EU_KEY, inventory_parquet()))
        staged = self.capture_staged_intent(monkeypatch)
        refusal = FailurePoint(
            PortCall.SINK_PUBLISH,
            CrashTiming.BEFORE,
            TransientError("publish", "SlowDown"),
            2,
        )
        faulty = world.with_crashes(refusal)
        before = len(world.publications())
        assert faulty.deliver(message) != NO_FAILURES
        assert faulty.crash_plan is not None
        assert faulty.crash_plan.fired == (refusal,)
        [(pending, intended)] = staged
        assert intended is not None
        [sent_before_failure] = world.publications()[before:]
        change.apply(ETAG, world, EU_KEY)

        assert world.deliver(message.redelivered) == NO_FAILURES

        replayed = world.publications()[before + 1 :]
        assert any(entry.sink != sent_before_failure.sink for entry in replayed)
        assert (
            tuple(
                entry.envelope
                for entry in replayed
                if entry.sink != sent_before_failure.sink
            )
            == pending
        )
        assert all(entry.envelope in pending for entry in replayed)
        assert without_completion_time(
            only_receipt(world, EU_KEY)
        ) == without_completion_time(intended)

    @staticmethod
    def capture_staged_intent(
        monkeypatch: pytest.MonkeyPatch,
    ) -> list[tuple[tuple[Envelope, ...], Receipt | None]]:
        stage = InMemoryReceiptStore.stage
        staged: list[tuple[tuple[Envelope, ...], Receipt | None]] = []

        def capture(
            store: InMemoryReceiptStore,
            claim: Claim,
            envelopes: Sequence[Envelope],
            intended_receipt: Receipt | None = None,
        ) -> None:
            stage(store, claim, envelopes, intended_receipt)
            staged.append((tuple(envelopes), intended_receipt))

        monkeypatch.setattr(InMemoryReceiptStore, "stage", capture)

        return staged


class TestReceiptEvidence:
    def test_rewrite_records_normalized_same_key_sequencer_and_fenced_timestamp(
        self,
    ) -> None:
        world = bootstrapped_world()
        original = replace(world.put(EU_KEY, inventory_parquet()), sequencer="f")
        assert world.deliver(original) == NO_FAILURES
        before = only_receipt(world, EU_KEY)
        world.advance(ONE_SECOND)
        unrelated = replace(world.put(AP_KEY, inventory_parquet()), sequencer="ff")
        assert world.deliver(unrelated) == NO_FAILURES
        replay = replace(world.put(EU_KEY, inventory_parquet()), sequencer="10")

        assert world.deliver(replay) == NO_FAILURES

        receipt = only_receipt(world, EU_KEY)
        assert before.sequencer is not None and before.sequencer.value == f"{15:032X}"
        assert receipt.sequencer is not None and receipt.sequencer.value == f"{16:032X}"
        assert receipt.last_modified == replay.notified_version.last_modified
        assert receipt.last_modified == NOW + timedelta(minutes=1, seconds=1)
        assert receipt.write_ordinal == 1
        assert len(world.partition_available_ids_for(EU_KEY)) == 2

    def test_no_sequencer_receipt_uses_last_modified_to_distinguish_rewrites(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        world = bootstrapped_world()
        original = world.put(EU_KEY, inventory_parquet())
        unidentified = replace(original.notified_version, sequencer=None)
        assert (
            world.deliver(
                SqsMessage("no-sequencer", created_notification(unidentified))
            )
            == NO_FAILURES
        )
        assert only_receipt(world, EU_KEY).sequencer is None
        observed = ObservedWorld(world, IngestLog(caplog))

        unchanged = observed.deliver(original)
        world.advance(ONE_SECOND)
        assert world.deliver(world.put(EU_KEY, inventory_parquet())) == NO_FAILURES

        assert unchanged.outcomes == {DUPLICATE: 1}
        assert unchanged.spent.s3_reads == 1
        assert unchanged.spent.inspections == 0
        assert unchanged.spent.catalog_writes == unchanged.spent.published == 0
        assert only_receipt(world, EU_KEY).write_ordinal == 1

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_reconcile_reopen_clears_the_previous_notification_sequencer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        scenario = rewritten(ETAG, IngestLog(caplog), Rewrite.BACK_AND_FORTH)
        world = scenario.world
        before = next(
            receipt
            for receipt in world.receipts_for(scenario.key).final
            if receipt.version.generation == scenario.generation
        )
        assert before.sequencer is not None

        world.reconcile()

        reopened = next(
            receipt
            for receipt in world.receipts_for(scenario.key).final
            if receipt.version.generation == scenario.generation
        )
        assert reopened.write_ordinal == 1
        assert reopened.sequencer is None
        assert reopened.last_modified is not None and before.last_modified is not None
        assert reopened.last_modified > before.last_modified

    def test_reopened_quarantine_still_enforces_reader_safety(self) -> None:
        world = bootstrapped_world()
        original_body = inventory_with_numeric_name_parquet()
        before = world.catalog_snapshot()
        assert world.deliver(world.put(EU_KEY, original_body)) == NO_FAILURES
        initial = only_receipt(world, EU_KEY)
        assert initial.status is ReceiptStatus.QUARANTINED
        world.delete(EU_KEY)
        world.advance(ONE_SECOND)
        world.reset_counters()

        assert world.deliver(world.put(EU_KEY, original_body)) == NO_FAILURES

        reopened = only_receipt(world, EU_KEY)
        assert reopened.status is ReceiptStatus.QUARANTINED
        assert reopened.write_ordinal == initial.write_ordinal + 1
        assert world.byte_range_reads() > 0
        assert world.catalog_snapshot() == before
        assert world.partition_available_ids_for(EU_KEY) == ()


class TestCliReviewEdges:
    @pytest.mark.parametrize("hours", [1056, 1057])
    def test_validate_checks_lookback_against_the_receipt_ttl(self, hours: int) -> None:
        world = ETAG.world()
        entry = table_entry(INVENTORY, reconcile={"lookbackHours": hours})
        world.put(
            CONFIG_OBJECT_KEY, json.dumps(config_document(tables=[entry])).encode()
        )

        result = world.cli("validate", world.config_uri)

        if hours == 1056:
            assert result.exit_code == 0
        else:
            assert result.exit_code != 0
            assert "lookbackHours" in result.stderr

    def test_readmit_dry_run_does_not_consume_the_quarantine_receipt(self) -> None:
        world = quarantined_world()
        before = world.receipts_for(QUANTITY_KEY)
        [receipt] = before.final
        assert receipt.status is ReceiptStatus.QUARANTINED

        result = world.cli(*refresh_command(world, QUANTITY_KEY, "--readmit"))

        assert result.exit_code == 0
        assert world.receipts_for(QUANTITY_KEY) == before
