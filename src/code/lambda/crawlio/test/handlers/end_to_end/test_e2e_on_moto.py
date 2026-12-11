from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from crawlio.domain.identity import ObjectKey
from crawlio.domain.state import ReceiptStatus
from crawlio.handlers.aws_runtime import AwsClients
from crawlio.handlers.ingest import BatchResponse
from moto import mock_aws

from ...adapters.aws.conftest import RealAwsCallBlocked
from ..aws_fixtures import OBJECTS_TABLE, new_session
from ..runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BOOTSTRAP_EVOLUTION,
    INVENTORY,
    INVENTORY_REF,
    config_document,
    event_bus_sink,
    inventory_key,
    inventory_parquet,
    inventory_with_quantity_parquet,
)
from ..sqs_fixtures import s3_test_event_notification
from .e2e_moto_world import MotoWorld
from .e2e_notifications import SqsMessage, Wrap
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY
from .e2e_reconcile_driver import TableRun

US_KEY = inventory_key("part-0.parquet", "us")
EU_KEY = inventory_key("part-0.parquet", "eu")
APAC_KEY = inventory_key("part-0.parquet", "apac")
DIRECT_KEY = EU_KEY
SNS_KEY = APAC_KEY
EVENTBRIDGE_KEY = inventory_key("part-1.parquet", "us")
MIXED_BATCH_KEYS = [DIRECT_KEY, SNS_KEY, EVENTBRIDGE_KEY]
MALFORMED_BODY = "{this is not a notification"
NO_FAILURES = BatchResponse(batchItemFailures=[])
INGEST_COUNT = 5
ALTERNATING_REGIONS = ("eu", "us")


@dataclass(frozen=True, slots=True)
class MixedBatchRun:
    response: BatchResponse
    malformed_message_id: str


def wrapped_message(world: MotoWorld, key: ObjectKey, wrap: Wrap) -> SqsMessage:
    return world.message(world.put(key, inventory_parquet()), wrap)


def one_more_key(number: int) -> ObjectKey:
    region = ALTERNATING_REGIONS[number % len(ALTERNATING_REGIONS)]

    return inventory_key(f"part-{number}.parquet", region)


def ingest_one_more_object(world: MotoWorld, number: int) -> BatchResponse:
    key = one_more_key(number)

    return world.ingest(world.put(key, inventory_parquet(number)))


@pytest.fixture
def world() -> Iterator[MotoWorld]:
    document = config_document(sinks=[event_bus_sink()], evolution=BOOTSTRAP_EVOLUTION)
    with mock_aws():
        yield MotoWorld.create(document)


@pytest.fixture
def bootstrapped(world: MotoWorld) -> MotoWorld:
    world.ingest(world.put(US_KEY, inventory_parquet()))

    return world


class TestAwsGuard:
    def test_blocks_a_call_to_aws_made_outside_moto(self) -> None:
        clients = AwsClients.from_session(new_session())

        with pytest.raises(RealAwsCallBlocked):
            clients.s3.list_buckets()


class TestBootstrapIngestOnMoto:
    def test_acknowledges_the_notification(self, world: MotoWorld) -> None:
        response = world.ingest(world.put(US_KEY, inventory_parquet()))

        assert response == NO_FAILURES

    def test_creates_the_glue_table_from_the_parquet_schema(
        self, bootstrapped: MotoWorld
    ) -> None:
        assert bootstrapped.glue_column_types(INVENTORY) == {
            "id": "bigint",
            "name": "string",
        }

    def test_registers_the_partition_of_the_object_in_glue(
        self, bootstrapped: MotoWorld
    ) -> None:
        assert bootstrapped.glue_partition_values(INVENTORY) == [("us",)]

    def test_finalizes_one_receipt_for_the_object(
        self, bootstrapped: MotoWorld
    ) -> None:
        receipts = bootstrapped.receipts_for(US_KEY)

        assert len(receipts.final) == 1
        assert receipts.in_flight == ()

    def test_records_the_schema_commit_as_one_change(
        self, bootstrapped: MotoWorld
    ) -> None:
        assert len(bootstrapped.change_records(INVENTORY_REF)) == 1

    def test_delivers_the_announcements_to_the_moto_event_bus(
        self, bootstrapped: MotoWorld
    ) -> None:
        published = bootstrapped.published()

        assert [envelope.type for envelope in published] == BOOTSTRAP_EVENT_TYPES
        assert bootstrapped.bus_envelope_ids() == sorted(
            envelope.id for envelope in published
        )

    def test_announces_the_object_with_one_id(self, bootstrapped: MotoWorld) -> None:
        assert len(bootstrapped.partition_available_ids_for(US_KEY)) == 1


class TestMixedBatchOnMoto:
    @pytest.fixture
    def batch(self, bootstrapped: MotoWorld) -> MixedBatchRun:
        malformed = bootstrapped.raw_message(MALFORMED_BODY)
        messages = [
            wrapped_message(bootstrapped, DIRECT_KEY, Wrap.DIRECT),
            wrapped_message(bootstrapped, SNS_KEY, Wrap.SNS),
            wrapped_message(bootstrapped, EVENTBRIDGE_KEY, Wrap.EVENTBRIDGE),
            bootstrapped.raw_message(s3_test_event_notification()),
            malformed,
        ]

        return MixedBatchRun(bootstrapped.deliver(*messages), malformed.message_id)

    def test_fails_only_the_malformed_record(self, batch: MixedBatchRun) -> None:
        failed_ids = [
            item["itemIdentifier"] for item in batch.response["batchItemFailures"]
        ]

        assert failed_ids == [batch.malformed_message_id]

    def test_registers_the_partition_of_every_wrapped_object_in_glue(
        self, batch: MixedBatchRun, bootstrapped: MotoWorld
    ) -> None:
        assert bootstrapped.glue_partition_values(INVENTORY) == [
            ("apac",),
            ("eu",),
            ("us",),
        ]

    def test_finalizes_one_receipt_for_each_wrapped_object(
        self, batch: MixedBatchRun, bootstrapped: MotoWorld
    ) -> None:
        final_receipts = [
            len(bootstrapped.receipts_for(key).final) for key in MIXED_BATCH_KEYS
        ]

        assert final_receipts == [1, 1, 1]

    def test_announces_each_wrapped_object_with_one_id(
        self, batch: MixedBatchRun, bootstrapped: MotoWorld
    ) -> None:
        announcements = [
            len(bootstrapped.partition_available_ids_for(key))
            for key in MIXED_BATCH_KEYS
        ]

        assert announcements == [1, 1, 1]

    def test_leaves_no_receipt_for_the_test_event_or_the_malformed_record(
        self, batch: MixedBatchRun, bootstrapped: MotoWorld
    ) -> None:
        receipt_count = bootstrapped.lake.item_count(OBJECTS_TABLE)

        assert receipt_count == 1 + len(MIXED_BATCH_KEYS)


class TestReconcileRunOnMoto:
    @pytest.fixture
    def table_run(self, bootstrapped: MotoWorld) -> TableRun:
        bootstrapped.put(EU_KEY, inventory_parquet())

        return bootstrapped.reconcile().for_table(INVENTORY)

    def test_plans_and_applies_every_item_then_summarizes_the_run(
        self, table_run: TableRun
    ) -> None:
        assert table_run.plan["itemCount"] == len(table_run.items) > 0
        assert table_run.failures == ()
        assert table_run.summary["status"] == "succeeded"
        assert table_run.summary["succeeded"] == len(table_run.items)

    def test_registers_the_partition_of_a_dropped_notification_in_glue(
        self, table_run: TableRun, bootstrapped: MotoWorld
    ) -> None:
        assert bootstrapped.glue_partition_values(INVENTORY) == [("eu",), ("us",)]

    def test_writes_the_run_record_under_the_execution_arn(
        self, table_run: TableRun, bootstrapped: MotoWorld
    ) -> None:
        record = bootstrapped.run_record(table_run.execution_arn)

        assert record is not None
        assert record.table == INVENTORY_REF
        assert record.run_id == table_run.execution_arn

    def test_stores_the_run_summary_item_in_the_state_table(
        self, table_run: TableRun, bootstrapped: MotoWorld
    ) -> None:
        item = bootstrapped.run_item(table_run.execution_arn)

        assert item is not None

    def test_archives_the_plan_and_the_result_manifest_in_s3(
        self, table_run: TableRun, bootstrapped: MotoWorld
    ) -> None:
        archived = bootstrapped.archived_keys()

        assert table_run.plan["key"] in archived
        assert any(key.endswith("/manifest.json") for key in archived)

    @AWAITING_F2B_RECONCILE_REPLAY
    def test_leaves_a_final_receipt_for_a_recovered_object(
        self, table_run: TableRun, bootstrapped: MotoWorld
    ) -> None:
        assert len(bootstrapped.receipts_for(EU_KEY).final) == 1


class TestTableVersionsOnMoto:
    def test_ingests_without_a_schema_change_create_no_table_version(
        self, bootstrapped: MotoWorld
    ) -> None:
        versions_after_bootstrap = bootstrapped.glue_table_version_count(INVENTORY)

        responses = [
            ingest_one_more_object(bootstrapped, number)
            for number in range(1, INGEST_COUNT + 1)
        ]

        final_statuses = [
            [receipt.status for receipt in bootstrapped.receipts_for(key).final]
            for key in map(one_more_key, range(1, INGEST_COUNT + 1))
        ]
        assert responses == [NO_FAILURES] * INGEST_COUNT
        assert final_statuses == [[ReceiptStatus.COMMITTED]] * INGEST_COUNT
        assert bootstrapped.lake.item_count(OBJECTS_TABLE) == 1 + INGEST_COUNT
        assert versions_after_bootstrap >= 1
        assert (
            bootstrapped.glue_table_version_count(INVENTORY) == versions_after_bootstrap
        )

    def test_a_schema_change_creates_exactly_one_new_table_version(
        self, bootstrapped: MotoWorld
    ) -> None:
        versions_after_bootstrap = bootstrapped.glue_table_version_count(INVENTORY)
        key = inventory_key("part-quantity.parquet", "us")

        bootstrapped.ingest(bootstrapped.put(key, inventory_with_quantity_parquet()))

        assert (
            bootstrapped.glue_table_version_count(INVENTORY)
            == versions_after_bootstrap + 1
        )
