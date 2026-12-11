from dataclasses import replace

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, PortCall
from crawlio.domain.events import EventOrigin, EventType
from crawlio.domain.layout import S3Location
from crawlio.domain.state import ChangeStatus, ReceiptStatus

from ..runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    inventory_key,
    inventory_parquet,
    inventory_with_numeric_name_parquet,
    inventory_with_quantity_parquet,
)
from .e2e_cli import WorldCliEnvironment, run_cli
from .e2e_lifecycle_support import (
    ADDITIONAL_REGIONS,
    AP_KEY,
    CLI_SCENARIOS,
    CSV_CASE,
    EU_KEY,
    EXPORT_URI,
    INGEST_SCENARIOS,
    INVENTORY_NAME,
    JSON_CASE,
    MALFORMED_MESSAGE,
    NO_FAILURES,
    NUMERIC_NAME_KEY,
    ONE_MINUTE,
    QUANTITY_KEY,
    STRICT_BOOTSTRAP_EVOLUTION,
    SWEEP_CASES,
    SWEEP_IDS,
    TEST_EVENT_MESSAGE,
    US_KEY,
    CliScenario,
    IngestScenario,
    TextFormatCase,
    bootstrapped_world,
    evolution_change_of,
    evolved_world,
    exported_version_uri,
    failed_message_ids,
    ingest,
    inventory_world,
    lease_takeover,
    mixed_batch,
    observe,
    prune_command,
    published_of_type,
    published_types,
    quarantined_world,
    refresh_command,
    removal_grace_of,
    rollback_command,
    schema_race,
    seeded_world,
    settled_ingest,
    write_points_of_one_ingest,
)
from .e2e_notifications import Wrap
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY


class TestBootstrap:
    def test_the_first_object_creates_the_table_from_its_own_schema(self) -> None:
        world = inventory_world()

        response = world.deliver(world.put(US_KEY, inventory_parquet()))

        assert response == NO_FAILURES
        assert world.catalog_snapshot().table(INVENTORY_NAME).schema == INVENTORY_SCHEMA

    def test_the_first_object_announces_the_schema_and_then_the_partition(
        self,
    ) -> None:
        world = inventory_world()

        world.deliver(world.put(US_KEY, inventory_parquet()))

        assert published_types(world) == BOOTSTRAP_EVENT_TYPES
        assert {item.origin for item in world.published()} == {EventOrigin.NOTIFICATION}

    def test_the_first_object_registers_its_partition_and_finalizes_its_receipt(
        self,
    ) -> None:
        world = inventory_world()

        world.deliver(world.put(US_KEY, inventory_parquet()))

        receipts = world.receipts_for(US_KEY)
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.COMMITTED
        ]
        assert receipts.in_flight == ()

    def test_the_first_object_records_one_applied_change(self) -> None:
        world = bootstrapped_world()

        [change] = world.change_records(INVENTORY_REF)

        assert change.status is ChangeStatus.APPLIED

    def test_a_later_region_adds_a_partition_without_touching_the_schema(self) -> None:
        world = bootstrapped_world()
        versions_before = world.table_version_count(INVENTORY_REF)

        response = ingest(world, EU_KEY, inventory_parquet())

        assert response == NO_FAILURES
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )
        assert world.table_version_count(INVENTORY_REF) == versions_before


class TestFormatIngest:
    def test_a_parquet_object_registers_the_partition_with_the_file_schema(
        self,
    ) -> None:
        world = inventory_world()

        world.deliver(world.put(US_KEY, inventory_parquet()))

        table = world.catalog_snapshot().table(INVENTORY_NAME)
        assert [column.name for column in table.schema.columns] == ["id", "name"]
        assert table.partitions[0].values == ("us",)

    @pytest.mark.parametrize("case", [CSV_CASE, JSON_CASE], ids=["csv", "json"])
    def test_a_text_object_registers_the_partition_with_the_table_columns(
        self, case: TextFormatCase
    ) -> None:
        world = case.world()

        response = world.deliver(world.put(case.key, case.body))

        table = world.catalog_snapshot().table(f"example_db.{case.table}")
        assert response == NO_FAILURES
        assert tuple(column.name for column in table.schema.columns) == case.columns
        assert table.partitions[0].values == ("us",)

    @pytest.mark.parametrize("case", [CSV_CASE, JSON_CASE], ids=["csv", "json"])
    def test_a_text_object_is_announced_once_and_its_receipt_finalizes(
        self, case: TextFormatCase
    ) -> None:
        world = case.world()

        world.deliver(world.put(case.key, case.body))

        assert len(world.partition_available_ids_for(case.key)) == 1
        assert len(world.receipts_for(case.key).final) == 1
        assert world.receipts_for(case.key).in_flight == ()


class TestAutomaticEvolution:
    def test_an_added_column_is_applied_to_the_table(self) -> None:
        world = bootstrapped_world()

        ingest(world, EU_KEY, inventory_with_quantity_parquet())

        table = world.catalog_snapshot().table(INVENTORY_NAME)
        assert table.schema == INVENTORY_WITH_QUANTITY

    def test_an_added_column_is_announced_before_the_partition_it_unlocks(self) -> None:
        world = bootstrapped_world()
        announced_before = len(world.published())

        ingest(world, EU_KEY, inventory_with_quantity_parquet())

        new_types = published_types(world)[announced_before:]
        assert new_types == [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE]

    def test_an_added_column_creates_exactly_one_table_version(self) -> None:
        world = bootstrapped_world()
        versions_before = world.table_version_count(INVENTORY_REF)

        ingest(world, EU_KEY, inventory_with_quantity_parquet())

        assert world.table_version_count(INVENTORY_REF) == versions_before + 1

    def test_an_added_column_records_an_applied_change(self) -> None:
        world = bootstrapped_world()

        ingest(world, EU_KEY, inventory_with_quantity_parquet())

        statuses = [record.status for record in world.change_records(INVENTORY_REF)]
        assert statuses == [ChangeStatus.APPLIED, ChangeStatus.APPLIED]

    def test_later_objects_of_the_evolved_schema_create_no_further_version(
        self,
    ) -> None:
        world = bootstrapped_world()
        ingest(world, EU_KEY, inventory_with_quantity_parquet())
        versions_after_evolution = world.table_version_count(INVENTORY_REF)

        ingest(
            world,
            inventory_key("part-1.parquet", "us"),
            inventory_with_quantity_parquet(),
        )

        assert world.table_version_count(INVENTORY_REF) == versions_after_evolution
        assert len(published_of_type(world, EventType.SCHEMA_CHANGED)) == 2


class TestQuarantineAndReadmission:
    def test_a_strict_table_quarantines_an_added_column_instead_of_evolving(
        self,
    ) -> None:
        world = quarantined_world()

        receipts = world.receipts_for(QUANTITY_KEY)
        assert world.catalog_snapshot().table(INVENTORY_NAME).schema == INVENTORY_SCHEMA
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.QUARANTINED
        ]
        assert len(published_of_type(world, EventType.SCHEMA_QUARANTINED)) == 1
        assert world.partition_available_ids_for(QUANTITY_KEY) == ()

    def test_an_additive_table_quarantines_a_type_conflict(self) -> None:
        world = bootstrapped_world()

        ingest(world, NUMERIC_NAME_KEY, inventory_with_numeric_name_parquet())

        receipts = world.receipts_for(NUMERIC_NAME_KEY)
        assert world.catalog_snapshot().table(INVENTORY_NAME).schema == INVENTORY_SCHEMA
        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.QUARANTINED
        ]
        assert len(published_of_type(world, EventType.SCHEMA_QUARANTINED)) == 1

    def test_a_quarantined_object_that_is_delivered_again_changes_nothing(self) -> None:
        world = bootstrapped_world(STRICT_BOOTSTRAP_EVOLUTION)
        write = world.put(QUANTITY_KEY, inventory_with_quantity_parquet())
        world.deliver(write)
        before = observe(world)
        world.reset_counters()

        response = world.deliver(write)

        assert response == NO_FAILURES
        assert observe(world) == before
        assert world.catalog_writes() == 0

    def test_a_refresh_dry_run_plans_the_merge_and_changes_nothing(self) -> None:
        world = quarantined_world()
        before = observe(world)

        result = world.cli(*refresh_command(world, QUANTITY_KEY))

        assert result.exit_code == 0
        assert result.stdout.splitlines()[0] == f"table: {INVENTORY_NAME}"
        assert "target: id bigint, name string, quantity int" in result.stdout
        assert observe(world) == before

    def test_a_refresh_with_readmit_evolves_the_table_and_registers_the_object(
        self,
    ) -> None:
        world = quarantined_world()

        result = world.cli(
            *refresh_command(world, QUANTITY_KEY, "--apply", "--readmit")
        )

        assert result.exit_code == 0
        assert f"readmitted {QUANTITY_KEY.uri} -> registered" in result.stdout
        assert world.catalog_snapshot().table(INVENTORY_NAME).schema == (
            INVENTORY_WITH_QUANTITY
        )
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )

    def test_a_readmitted_object_is_finalized_and_announced_by_the_operator(
        self,
    ) -> None:
        world = quarantined_world()

        world.cli(*refresh_command(world, QUANTITY_KEY, "--apply", "--readmit"))

        [announcement] = [
            item
            for item in published_of_type(world, EventType.PARTITION_AVAILABLE)
            if item.id in world.partition_available_ids_for(QUANTITY_KEY)
        ]
        receipts = world.receipts_for(QUANTITY_KEY)
        assert announcement.origin is EventOrigin.OPERATOR
        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.COMMITTED
        ]
        assert receipts.in_flight == ()

    def test_a_second_readmission_finds_nothing_left_to_readmit(self) -> None:
        world = quarantined_world()
        command = refresh_command(world, QUANTITY_KEY, "--apply", "--readmit")
        world.cli(*command)
        before = observe(world)

        result = world.cli(*command)

        assert result.exit_code == 0
        assert observe(world) == before


class TestOverwrite:
    def test_an_overwritten_object_is_inspected_again_and_announced_anew(self) -> None:
        world = bootstrapped_world()

        ingest(world, US_KEY, inventory_parquet(5))

        assert len(world.partition_available_ids_for(US_KEY)) == 2

    def test_an_overwrite_that_adds_a_column_leaves_the_catalog_as_if_only_it_existed(
        self,
    ) -> None:
        overwritten = bootstrapped_world()
        newest_only = inventory_world()

        ingest(overwritten, US_KEY, inventory_with_quantity_parquet())
        ingest(newest_only, US_KEY, inventory_with_quantity_parquet())

        overwritten_table = overwritten.catalog_snapshot().table(INVENTORY_NAME)
        newest_only_table = newest_only.catalog_snapshot().table(INVENTORY_NAME)
        assert replace(overwritten_table, partitions=()) == replace(
            newest_only_table, partitions=()
        )
        [kept] = overwritten_table.partitions
        [created] = newest_only_table.partitions
        assert (kept.values, kept.location) == (created.values, created.location)
        assert kept.schema == INVENTORY_SCHEMA
        assert created.schema == newest_only_table.schema

    def test_an_overwritten_object_ends_with_no_receipt_in_flight(self) -> None:
        world = bootstrapped_world()

        ingest(world, US_KEY, inventory_parquet(5))

        assert world.receipts_for(US_KEY).in_flight == ()
        assert {r.status for r in world.receipts_for(US_KEY).final} == {
            ReceiptStatus.COMMITTED
        }


class TestRemovalGracePeriod:
    def test_removing_the_last_object_marks_the_partition_empty_but_keeps_it(
        self,
    ) -> None:
        world = bootstrapped_world()

        response = world.deliver(world.delete(US_KEY))

        assert response == NO_FAILURES
        assert len(published_of_type(world, EventType.PARTITION_EMPTY_CANDIDATE)) == 1
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)

    def test_removing_one_of_two_objects_leaves_the_partition_unannounced(self) -> None:
        world = bootstrapped_world()
        ingest(world, inventory_key("part-1.parquet", "us"), inventory_parquet())
        announced_before = len(world.published())

        world.deliver(world.delete(US_KEY))

        assert len(world.published()) == announced_before

    def test_reconcile_inside_the_grace_period_keeps_the_partition(self) -> None:
        world = bootstrapped_world()
        world.deliver(world.delete(US_KEY))
        world.advance(removal_grace_of(world) - ONE_MINUTE)

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert published_of_type(world, EventType.PARTITION_REMOVED) == []

    def test_reconcile_after_the_grace_period_removes_the_partition(self) -> None:
        world = bootstrapped_world()
        world.deliver(world.delete(US_KEY))
        world.advance(removal_grace_of(world) + ONE_MINUTE)

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == ()
        assert len(published_of_type(world, EventType.PARTITION_REMOVED)) == 1

    def test_an_object_that_returns_within_the_grace_period_keeps_the_partition(
        self,
    ) -> None:
        world = bootstrapped_world()
        world.deliver(world.delete(US_KEY))
        ingest(world, US_KEY, inventory_parquet())
        world.advance(removal_grace_of(world) + ONE_MINUTE)

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert published_of_type(world, EventType.PARTITION_REMOVED) == []

    def test_a_dropped_removal_notification_is_marked_empty_by_reconcile(self) -> None:
        world = bootstrapped_world()
        world.delete(US_KEY)

        world.reconcile(scope="all")

        [candidate] = published_of_type(world, EventType.PARTITION_EMPTY_CANDIDATE)
        assert candidate.origin is EventOrigin.RECONCILE
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)

    def test_a_dropped_removal_notification_is_removed_by_reconcile_after_the_grace(
        self,
    ) -> None:
        world = bootstrapped_world()
        world.delete(US_KEY)
        world.reconcile(scope="all")
        world.advance(removal_grace_of(world) + ONE_MINUTE)

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == ()
        assert len(published_of_type(world, EventType.PARTITION_REMOVED)) == 1


class TestMixedSqsBatch:
    def test_every_decodable_record_registers_its_partition(self) -> None:
        world = inventory_world()

        world.deliver(*mixed_batch(world))

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("ap",),
            ("eu",),
            ("us",),
        )
        for key in (US_KEY, EU_KEY, AP_KEY):
            assert len(world.receipts_for(key).final) == 1

    def test_only_the_malformed_record_is_reported_as_failed(self) -> None:
        world = inventory_world()

        response = world.deliver(*mixed_batch(world))

        assert failed_message_ids(response) == [MALFORMED_MESSAGE.message_id]

    def test_an_s3_test_event_alone_is_acknowledged_and_leaves_no_trace(self) -> None:
        world = inventory_world()

        response = world.deliver(TEST_EVENT_MESSAGE)

        assert response == NO_FAILURES
        assert world.catalog_snapshot().tables == ()
        assert world.published() == ()

    def test_one_object_notified_through_every_wrap_is_announced_once(self) -> None:
        world = inventory_world()
        write = world.put(US_KEY, inventory_parquet())

        response = world.deliver(
            world.message(write, Wrap.DIRECT),
            world.message(write, Wrap.SNS),
            world.message(write, Wrap.EVENTBRIDGE),
        )

        assert response == NO_FAILURES
        assert len(world.partition_available_ids_for(US_KEY)) == 1
        assert len(world.receipts_for(US_KEY).final) == 1
        assert len(published_of_type(world, EventType.PARTITION_AVAILABLE)) == 1


class TestDroppedNotificationRecovery:
    def test_reconcile_registers_the_partition_of_a_dropped_notification(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )

    def test_reconcile_announces_the_recovered_partition_as_a_reconcile_event(
        self,
    ) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        world.reconcile(scope="all")

        [announcement] = [
            item
            for item in published_of_type(world, EventType.PARTITION_AVAILABLE)
            if item.id in world.partition_available_ids_for(EU_KEY)
        ]
        assert announcement.origin is EventOrigin.RECONCILE

    def test_reconcile_summarizes_the_run_as_succeeded(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        table_run = world.reconcile(scope="all").for_table(INVENTORY)

        record = world.run_record(table_run.execution_arn)
        assert table_run.summary["status"] == "succeeded"
        assert table_run.summary["failed"] == 0
        assert record is not None
        assert record.summary.status == "succeeded"

    def test_a_second_reconcile_has_nothing_left_to_register(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())
        world.reconcile(scope="all")
        before = observe(world)
        world.reset_counters()

        world.reconcile(scope="all")

        assert observe(world) == before
        assert world.catalog_writes() == 0

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_a_late_notification_after_reconcile_is_a_duplicate_that_changes_nothing(
        self,
    ) -> None:
        world = bootstrapped_world()
        write = world.put(EU_KEY, inventory_parquet())
        world.reconcile(scope="all")
        announced_before = len(world.published())
        world.reset_counters()

        response = world.deliver(write)

        assert response == NO_FAILURES
        assert world.catalog_writes() == 0
        assert len(world.published()) == announced_before
        assert world.calls_to(PortCall.OBJECTS_HEAD) == 1
        assert world.s3_reads() == 1


class TestRollbackThroughTheCli:
    def test_a_dry_run_describes_the_change_and_changes_nothing(self) -> None:
        world = evolved_world()
        change = evolution_change_of(world)
        before = observe(world)

        result = world.cli(*rollback_command(world, change))

        assert result.exit_code == 0
        assert f"change {change.id} (applied)" in result.stdout
        assert observe(world) == before

    def test_apply_restores_the_schema_from_before_the_change(self) -> None:
        world = evolved_world()
        change = evolution_change_of(world)

        result = world.cli(*rollback_command(world, change, "--apply"))

        assert result.exit_code == 0
        assert world.catalog_snapshot().table(INVENTORY_NAME).schema == INVENTORY_SCHEMA

    def test_apply_keeps_the_partitions_registered_after_the_change(self) -> None:
        world = evolved_world()
        change = evolution_change_of(world)

        world.cli(*rollback_command(world, change, "--apply"))

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )

    def test_apply_marks_the_change_rolled_back_and_records_one_rollback_change(
        self,
    ) -> None:
        world = evolved_world()
        change = evolution_change_of(world)
        records_before = len(world.change_records(INVENTORY_REF))

        world.cli(*rollback_command(world, change, "--apply"))

        records = world.change_records(INVENTORY_REF)
        statuses = {record.id: record.status for record in records}
        assert len(records) == records_before + 1
        assert len(statuses) == len(records)
        assert statuses[change.id] is ChangeStatus.ROLLED_BACK
        assert list(statuses.values()).count(ChangeStatus.APPLIED) == records_before

    def test_apply_announces_the_rollback_as_an_operator_schema_change(self) -> None:
        world = evolved_world()
        change = evolution_change_of(world)

        world.cli(*rollback_command(world, change, "--apply"))

        rollback_event = published_of_type(world, EventType.SCHEMA_CHANGED)[-1]
        assert rollback_event.origin is EventOrigin.OPERATOR
        assert rollback_event.detail["cause"] == "rollback"

    def test_apply_creates_one_table_version(self) -> None:
        world = evolved_world()
        change = evolution_change_of(world)
        versions_before = world.table_version_count(INVENTORY_REF)

        world.cli(*rollback_command(world, change, "--apply"))

        assert world.table_version_count(INVENTORY_REF) == versions_before + 1

    def test_a_second_apply_of_the_same_change_is_refused_and_changes_nothing(
        self,
    ) -> None:
        world = evolved_world()
        command = rollback_command(world, evolution_change_of(world), "--apply")
        world.cli(*command)
        before = observe(world)

        result = world.cli(*command)

        assert result.exit_code != 0
        assert observe(world) == before


class TestVersionsPruneThroughTheCli:
    def test_a_dry_run_lists_what_it_would_keep_and_prune_and_deletes_nothing(
        self,
    ) -> None:
        world = seeded_world()
        before = observe(world)

        result = world.cli(*prune_command())

        assert result.exit_code == 0
        assert result.stdout.splitlines() == ["keep 4", "keep 3", "prune 2", "prune 1"]
        assert observe(world) == before

    def test_apply_deletes_all_but_the_newest_versions(self) -> None:
        world = seeded_world()

        result = world.cli(*prune_command("--apply"))

        assert result.exit_code == 0
        assert observe(world).table_versions == ("3", "4")

    def test_apply_exports_every_pruned_snapshot_before_deleting_it(self) -> None:
        world = seeded_world()
        environment = WorldCliEnvironment(world.stores, world.ports)

        run_cli(environment, *prune_command("--apply"))

        archive = environment.exports[S3Location.parse(EXPORT_URI)]
        for version_id in ("1", "2"):
            exported = archive.get(exported_version_uri(version_id)).decode()
            assert exported.endswith(f"#{int(version_id) - 1}")

    def test_apply_leaves_the_table_and_its_partitions_as_they_are(self) -> None:
        world = seeded_world()
        catalog_before = world.catalog_snapshot()
        versions_before = world.table_version_count(INVENTORY_REF)

        world.cli(*prune_command("--apply"))

        assert world.catalog_snapshot() == catalog_before
        assert world.table_version_count(INVENTORY_REF) == versions_before

    def test_a_second_apply_has_nothing_left_to_prune(self) -> None:
        world = seeded_world()
        world.cli(*prune_command("--apply"))
        before = observe(world)

        result = world.cli(*prune_command("--apply"))

        assert result.exit_code == 0
        assert observe(world) == before


class TestCliDryRunVersusApply:
    @pytest.mark.parametrize(
        "scenario", CLI_SCENARIOS, ids=[scenario.name for scenario in CLI_SCENARIOS]
    )
    def test_a_dry_run_changes_nothing(self, scenario: CliScenario) -> None:
        world = scenario.build()
        before = observe(world)

        result = world.cli(*scenario.command(world, ()))

        assert result.exit_code == 0
        assert observe(world) == before

    @pytest.mark.parametrize(
        "scenario", CLI_SCENARIOS, ids=[scenario.name for scenario in CLI_SCENARIOS]
    )
    def test_apply_changes_the_lake(self, scenario: CliScenario) -> None:
        world = scenario.build()
        before = observe(world)

        result = world.cli(*scenario.command(world, ("--apply",)))

        assert result.exit_code == 0
        assert observe(world) != before

    def test_a_reconcile_dry_run_changes_nothing(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())
        before = observe(world)

        world.reconcile(apply=False, scope="all")

        assert observe(world) == before


class TestNoSchemaChangeNoTableVersion:
    def test_many_ingests_with_an_unchanged_schema_create_no_table_version(
        self,
    ) -> None:
        world = bootstrapped_world()
        versions_before = world.table_version_count(INVENTORY_REF)
        world.reset_counters()

        for region in ADDITIONAL_REGIONS:
            ingest(world, inventory_key("part-1.parquet", region), inventory_parquet())

        assert world.table_version_count(INVENTORY_REF) == versions_before
        assert world.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == 0
        assert world.calls_to(PortCall.CATALOG_CREATE_TABLE) == 0
        assert len(world.change_records(INVENTORY_REF)) == 1

    def test_a_reconcile_that_recovers_objects_creates_no_table_version(self) -> None:
        world = bootstrapped_world()
        versions_before = world.table_version_count(INVENTORY_REF)
        world.put(EU_KEY, inventory_parquet())
        world.put(AP_KEY, inventory_parquet())
        world.reset_counters()

        world.reconcile(scope="all")

        assert world.table_version_count(INVENTORY_REF) == versions_before
        assert world.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == 0

    def test_a_batch_delivered_a_second_time_creates_no_table_version(self) -> None:
        world = inventory_world()
        batch = mixed_batch(world)
        world.deliver(*batch)
        versions_before = world.table_version_count(INVENTORY_REF)
        world.reset_counters()

        world.deliver(*(message.redelivered for message in batch))

        assert world.table_version_count(INVENTORY_REF) == versions_before
        assert world.catalog_writes() == 0


class TestReceiptsFinalize:
    def test_every_object_of_a_batch_ends_with_one_final_receipt(self) -> None:
        world = inventory_world()
        world.deliver(*mixed_batch(world))

        for key in (US_KEY, EU_KEY, AP_KEY):
            receipts = world.receipts_for(key)
            assert [receipt.status for receipt in receipts.final] == [
                ReceiptStatus.COMMITTED
            ]
            assert receipts.in_flight == ()

    def test_a_quarantined_object_ends_with_one_final_quarantined_receipt(
        self,
    ) -> None:
        world = quarantined_world()

        receipts = world.receipts_for(QUANTITY_KEY)

        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.QUARANTINED
        ]
        assert receipts.in_flight == ()

    def test_redelivery_of_a_finalized_object_adds_no_receipt(self) -> None:
        world = bootstrapped_world()
        write = world.put(EU_KEY, inventory_parquet())
        world.deliver(write)
        receipts_before = world.receipts_for(EU_KEY)

        world.deliver(world.message(write).redelivered)

        assert world.receipts_for(EU_KEY) == receipts_before


class TestNoDuplicateChangeRecords:
    def test_a_redelivered_evolving_object_records_no_second_change(self) -> None:
        world = bootstrapped_world()
        write = world.put(EU_KEY, inventory_with_quantity_parquet())
        world.deliver(write)
        records_before = world.change_records(INVENTORY_REF)

        world.deliver(world.message(write).redelivered)

        assert world.change_records(INVENTORY_REF) == records_before

    def test_two_objects_adding_the_same_column_record_one_change(self) -> None:
        world = bootstrapped_world()

        ingest(world, EU_KEY, inventory_with_quantity_parquet())
        ingest(world, AP_KEY, inventory_with_quantity_parquet())

        records = world.change_records(INVENTORY_REF)
        assert len(records) == 2
        assert len({record.id for record in records}) == len(records)

    def test_a_quarantined_object_delivered_twice_records_one_quarantine(self) -> None:
        world = bootstrapped_world(STRICT_BOOTSTRAP_EVOLUTION)
        write = world.put(QUANTITY_KEY, inventory_with_quantity_parquet())

        world.deliver(write)
        world.deliver(write)

        statuses = [record.status for record in world.change_records(INVENTORY_REF)]
        assert statuses.count(ChangeStatus.QUARANTINED) == 1


class TestInjectedCrashes:
    def test_the_sweep_crashes_every_family_of_write_of_a_bootstrap_ingest(
        self,
    ) -> None:
        points = write_points_of_one_ingest(INGEST_SCENARIOS[0])

        families = {point.call.value.split(".")[0] for point in points}

        assert families == {"receipts", "catalog", "state", "sink"}

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_a_crash_fires_once_and_the_redelivery_settles(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        crashed = settled_ingest(scenario, point)

        assert crashed.fired == (point,)
        assert crashed.crashes == 1

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_event_ids_are_unchanged_by_a_crash(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        clean = settled_ingest(scenario)

        crashed = settled_ingest(scenario, point)

        assert crashed.published_ids == clean.published_ids

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_the_object_is_announced_under_one_id_after_a_crash(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        crashed = settled_ingest(scenario, point)

        assert len(crashed.announcement_ids) == 1

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_the_receipt_finalizes_after_a_crash(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        crashed = settled_ingest(scenario, point)

        assert (crashed.final_receipts, crashed.in_flight_receipts) == (1, 0)

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_the_catalog_converges_to_the_crash_free_catalog(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        clean = settled_ingest(scenario)

        crashed = settled_ingest(scenario, point)

        assert crashed.catalog == clean.catalog

    @pytest.mark.parametrize(("scenario", "point"), SWEEP_CASES, ids=SWEEP_IDS)
    def test_no_change_record_is_duplicated_by_a_crash(
        self, scenario: IngestScenario, point: CrashPoint
    ) -> None:
        clean = settled_ingest(scenario)

        crashed = settled_ingest(scenario, point)

        assert len(set(crashed.change_ids)) == len(clean.change_ids)
        assert len(crashed.change_ids) == len(clean.change_ids)


class TestStaleWriters:
    def test_a_rival_that_commits_the_same_schema_change_first_is_not_overwritten(
        self,
    ) -> None:
        pending = schema_race()
        versions_before = pending.world.table_version_count(INVENTORY_REF)

        pending.world.deliver_until_settled(pending.write)

        assert pending.world.catalog_snapshot().table(INVENTORY_NAME).schema == (
            INVENTORY_WITH_QUANTITY
        )
        assert pending.world.table_version_count(INVENTORY_REF) == versions_before + 1

    def test_a_rival_that_commits_the_same_schema_change_first_leaves_one_change(
        self,
    ) -> None:
        pending = schema_race()

        pending.world.deliver_until_settled(pending.write)

        records = pending.world.change_records(INVENTORY_REF)
        assert len({record.id for record in records}) == len(records) == 2
        assert len(published_of_type(pending.world, EventType.SCHEMA_CHANGED)) == 2

    def test_both_racing_objects_are_registered_and_finalized(self) -> None:
        pending = schema_race()

        pending.world.deliver_until_settled(pending.write)

        assert pending.world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("ap",),
            ("eu",),
            ("us",),
        )
        for key in (EU_KEY, AP_KEY):
            receipts = pending.world.receipts_for(key)
            assert (len(receipts.final), receipts.in_flight) == (1, ())

    def test_a_worker_whose_lease_expired_cannot_finish_over_its_successor(
        self,
    ) -> None:
        world, message = lease_takeover()

        world.deliver_until_settled(message)

        receipts = world.receipts_for(EU_KEY)
        assert (len(receipts.final), receipts.in_flight) == (1, ())
        assert len(world.partition_available_ids_for(EU_KEY)) == 1
        assert len(published_of_type(world, EventType.PARTITION_AVAILABLE)) == 2
