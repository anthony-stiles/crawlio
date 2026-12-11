import re
from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPoint,
    CrashTiming,
    PortCall,
    SimulatedCrash,
)
from crawlio.domain.events import EventType
from crawlio.handlers.ingest import BatchResponse
from crawlio.handlers.reconcile import RunSummaryResponse

from ..runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BOOTSTRAP_EVOLUTION,
    INVENTORY,
    INVENTORY_REF,
    config_document,
    inventory_key,
    inventory_parquet,
)
from .e2e_notifications import Wrap
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY
from .e2e_world import DEFAULT_REDELIVERY_DELAY, CrawlioWorld

US_KEY = inventory_key("part-0.parquet", "us")
EU_KEY = inventory_key("part-0.parquet", "eu")
INVENTORY_NAME = f"{INVENTORY_REF.database}.{INVENTORY}"
STARTED_AT_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
NO_FAILURES = BatchResponse(batchItemFailures=[])


def summary_counts(summary: RunSummaryResponse) -> tuple[int, int]:
    return summary["succeeded"], summary["failed"]


def new_world() -> CrawlioWorld:
    return CrawlioWorld.memory(config_document(evolution=BOOTSTRAP_EVOLUTION))


def bootstrapped_world() -> CrawlioWorld:
    world = new_world()
    world.deliver(world.put(US_KEY, inventory_parquet()))

    return world


def published_types(world: CrawlioWorld) -> list[EventType]:
    return [envelope.type for envelope in world.published()]


class TestIngestDelivery:
    def test_a_bootstrap_ingest_creates_the_table_and_announces_the_partition(
        self,
    ) -> None:
        world = new_world()

        response = world.deliver(world.put(US_KEY, inventory_parquet()))

        assert response == NO_FAILURES
        assert published_types(world) == BOOTSTRAP_EVENT_TYPES
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)
        assert len(world.partition_available_ids_for(US_KEY)) == 1
        assert len(world.receipts_for(US_KEY).final) == 1

    @pytest.mark.parametrize("wrap", list(Wrap))
    def test_every_notification_wrap_registers_the_object(self, wrap: Wrap) -> None:
        world = new_world()

        response = world.deliver(world.put(US_KEY, inventory_parquet()), wrap=wrap)

        assert response == NO_FAILURES
        assert len(world.receipts_for(US_KEY).final) == 1

    def test_a_write_notifies_nothing_until_it_is_delivered(self) -> None:
        world = new_world()

        world.put(US_KEY, inventory_parquet())

        assert world.published() == ()
        assert world.receipts_for(US_KEY).final == ()

    def test_sequencers_strictly_increase_per_key(self) -> None:
        world = new_world()

        first = world.put(US_KEY, inventory_parquet())
        removal = world.delete(US_KEY)
        second = world.put(US_KEY, inventory_parquet(5))

        assert first.sequencer < removal.sequencer < second.sequencer
        assert removal.is_removal

    def test_a_crash_holds_the_claim_in_flight_until_the_redelivery_after_the_lease(
        self,
    ) -> None:
        point = CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE)
        crashing = new_world().with_crashes(point)
        message = crashing.message(crashing.put(US_KEY, inventory_parquet()))

        with pytest.raises(SimulatedCrash):
            crashing.deliver(message)
        in_flight_after_crash = len(crashing.receipts_for(US_KEY).in_flight)
        crashing.advance(DEFAULT_REDELIVERY_DELAY)
        settled = crashing.deliver_until_settled(message.redelivered)

        assert crashing.crash_plan is not None
        assert crashing.crash_plan.fired == (point,)
        assert in_flight_after_crash == 1
        assert (settled.crashes, settled.deliveries) == (0, 1)
        assert len(crashing.partition_available_ids_for(US_KEY)) == 1
        assert len(crashing.receipts_for(US_KEY).final) == 1

    def test_settling_redelivers_the_records_of_a_crashed_invocation(self) -> None:
        point = CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE)
        crashing = new_world().with_crashes(point)

        settled = crashing.deliver_until_settled(
            crashing.put(US_KEY, inventory_parquet())
        )

        assert (settled.crashes, settled.deliveries) == (1, 2)
        assert len(crashing.partition_available_ids_for(US_KEY)) == 1

    def test_settling_fails_loudly_when_the_batch_never_settles(self) -> None:
        points = [
            CrashPoint(PortCall.RECEIPTS_CLAIM, CrashTiming.BEFORE, n) for n in (1, 2)
        ]
        crashing = new_world().with_crashes(*points)
        write = crashing.put(US_KEY, inventory_parquet())

        with pytest.raises(AssertionError, match="unsettled after 2 deliveries"):
            crashing.deliver_until_settled(write, max_deliveries=2)

    def test_a_crashing_world_shares_its_stores_with_the_clean_world(self) -> None:
        world = new_world()
        crashing = world.with_crashes(
            CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE)
        )
        write = world.put(US_KEY, inventory_parquet())

        crashing.deliver_until_settled(write)

        assert len(world.receipts_for(US_KEY).final) == 1
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)


class TestObservation:
    def test_catalog_snapshots_of_two_worlds_are_equal_whatever_the_arrival_order(
        self,
    ) -> None:
        forward, backward = new_world(), new_world()
        forward_writes = [
            forward.put(key, inventory_parquet()) for key in (US_KEY, EU_KEY)
        ]
        backward_writes = [
            backward.put(key, inventory_parquet()) for key in (US_KEY, EU_KEY)
        ]

        for write in forward_writes:
            forward.deliver(write)
        for write in reversed(backward_writes):
            backward.deliver(write)

        assert forward.catalog_snapshot() == backward.catalog_snapshot()

    def test_catalog_snapshots_differ_when_a_partition_differs(self) -> None:
        one_partition = bootstrapped_world()
        two_partitions = bootstrapped_world()
        two_partitions.deliver(two_partitions.put(EU_KEY, inventory_parquet()))

        assert one_partition.catalog_snapshot() != two_partitions.catalog_snapshot()
        assert two_partitions.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )

    def test_table_versions_count_the_schema_commits_of_the_table(self) -> None:
        world = new_world()
        assert world.table_version_count(INVENTORY_REF) == 0

        world.deliver(world.put(US_KEY, inventory_parquet()))
        versions_after_bootstrap = world.table_version_count(INVENTORY_REF)
        world.deliver(world.put(EU_KEY, inventory_parquet()))

        assert versions_after_bootstrap >= 1
        assert world.table_version_count(INVENTORY_REF) == versions_after_bootstrap

    def test_counters_see_an_ingest_and_can_be_reset_per_phase(self) -> None:
        world = new_world()

        world.deliver(world.put(US_KEY, inventory_parquet()))

        assert world.catalog_writes() > 0
        assert world.s3_reads() > 0
        assert world.byte_range_reads() > 0
        world.reset_counters()
        assert (world.catalog_writes(), world.s3_reads(), world.calls()) == (0, 0, ())

    def test_published_envelopes_and_ids_are_read_per_object(self) -> None:
        world = bootstrapped_world()

        assert world.partition_available_ids_for(EU_KEY) == ()
        assert [e.type for e in world.published()] == BOOTSTRAP_EVENT_TYPES

    def test_change_records_are_read_from_the_state_store(self) -> None:
        world = bootstrapped_world()

        assert len(world.change_records(INVENTORY_REF)) == 1


class TestPortCallHooks:
    def test_a_hook_runs_once_inside_the_first_paths_claim(self) -> None:
        world = bootstrapped_world()
        message = world.message(world.put(EU_KEY, inventory_parquet()))
        in_flight_during_claim: list[int] = []
        nested_responses: list[object] = []

        def second_path() -> None:
            in_flight_during_claim.append(len(world.receipts_for(EU_KEY).in_flight))
            nested_responses.append(world.deliver(message))

        world.when(PortCall.RECEIPTS_CLAIM, second_path, timing=CrashTiming.AFTER)
        first_path = world.deliver(message)

        assert in_flight_during_claim == [1]
        assert len(nested_responses) == 1
        assert first_path == NO_FAILURES
        assert len(world.receipts_for(EU_KEY).final) == 1
        assert world.receipts_for(EU_KEY).in_flight == ()

    def test_a_hook_does_not_fire_again_on_later_calls(self) -> None:
        world = bootstrapped_world()
        fired: list[str] = []
        world.when(PortCall.RECEIPTS_CLAIM, lambda: fired.append("claim"))

        world.deliver(world.put(EU_KEY, inventory_parquet()))
        world.deliver(
            world.put(inventory_key("part-1.parquet", "eu"), inventory_parquet())
        )

        assert fired == ["claim"]


class TestReconcileDriver:
    def test_runs_list_plan_apply_and_summarize_for_each_table(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        run = world.reconcile(scope="all")

        [listed] = run.listed
        table_run = run.for_table(INVENTORY)
        assert (listed["database"], listed["table"]) == ("example_db", INVENTORY)
        assert table_run.plan["itemCount"] == len(table_run.items) > 0
        assert world.calls_to(PortCall.ARCHIVE_PUT) == 1
        assert summary_counts(table_run.summary) == (len(table_run.items), 0)
        assert table_run.summary["outcomes"] == dict(table_run.outcomes)

    def test_hands_the_state_machine_payload_to_summarize_run(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        table_run = world.reconcile(scope="all").for_table(INVENTORY)

        assert STARTED_AT_PATTERN.match(table_run.started_at)
        assert table_run.summary["executionArn"] == table_run.execution_arn
        assert table_run.summary["status"] == "succeeded"

    def test_gives_every_table_execution_a_stable_distinct_arn(self) -> None:
        world = bootstrapped_world()

        first = world.reconcile(scope="all")
        second = world.reconcile(scope="all")

        assert first.execution_arns == (
            "arn:aws:states:us-east-1:123456789012:execution:reconcile-table:run-1",
        )
        assert second.execution_arns != first.execution_arns

    def test_a_crashed_item_is_a_failed_item_and_the_map_fails(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())
        crashing = world.with_crashes(
            CrashPoint(PortCall.CATALOG_CREATE_PARTITIONS, CrashTiming.BEFORE)
        )

        table_run = crashing.reconcile(scope="all").for_table(INVENTORY)

        [failed] = table_run.failures
        assert failed.error == "Lambda.Unknown"
        assert table_run.summary["status"] == "mapFailed"

    def test_an_applied_run_registers_the_partition_of_a_dropped_notification(
        self,
    ) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        world.reconcile(scope="all")

        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (
            ("eu",),
            ("us",),
        )

    def test_dry_run_flows_through_the_driver(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        run = world.reconcile(apply=False, scope="all")

        assert {item.response["dryRun"] for item in run.items if item.response} == {
            True
        }
        assert world.catalog_snapshot().partition_values(INVENTORY_NAME) == (("us",),)

    def test_summarize_run_writes_the_run_record_under_the_execution_arn(self) -> None:
        world = bootstrapped_world()

        table_run = world.reconcile(scope="all").for_table(INVENTORY)

        record = world.run_record(table_run.execution_arn)
        assert record is not None
        assert record.table == INVENTORY_REF
        assert record.run_id == table_run.execution_arn

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_reconcile_leaves_a_final_receipt_for_a_recovered_object(self) -> None:
        world = bootstrapped_world()
        world.put(EU_KEY, inventory_parquet())

        world.reconcile(scope="all")

        assert len(world.receipts_for(EU_KEY).final) == 1


class TestCli:
    def test_runs_one_command_against_the_stores_of_the_world(self) -> None:
        world = bootstrapped_world()

        exit_code, stdout, _stderr = world.cli("explain", world.config_uri, US_KEY.uri)

        assert exit_code == 0
        assert f"table: {INVENTORY_NAME}" in stdout.splitlines()

    def test_needs_a_document_to_write_the_config_object(self) -> None:
        world = CrawlioWorld.memory(config_document())
        parsed_only = world.with_config(world.config)

        with pytest.raises(ValueError, match="parsed config"):
            _ = parsed_only.config_uri


class TestClock:
    def test_advances_the_time_the_stores_see(self) -> None:
        world = new_world()
        first = world.put(US_KEY, inventory_parquet())
        world.advance(timedelta(minutes=5))
        second = world.put(US_KEY, inventory_parquet())

        assert first.version is not None and second.version is not None
        assert second.version.last_modified is not None
        assert first.version.last_modified is not None
        assert second.version.last_modified - first.version.last_modified == timedelta(
            minutes=5
        )
