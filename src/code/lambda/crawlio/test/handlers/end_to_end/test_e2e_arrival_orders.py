import pytest
from crawlio.domain.state import ReceiptStatus

from ..runtime_fixtures import inventory_key, inventory_parquet
from .e2e_notifications import SqsMessage
from .e2e_orders_arrivals import (
    BOOTSTRAP_KEY,
    SUBJECT_KEY,
    Order,
    arrive,
    bootstrapped,
    versions_of_the_table,
)
from .e2e_orders_flavours import SHA256, Flavour
from .e2e_orders_observed import (
    BUSY,
    DUPLICATE,
    REGISTERED,
    RETRY,
    IngestLog,
    ObservedWorld,
)
from .e2e_orders_params import cases_of, every_flavour, every_flavour_and_order
from .e2e_orders_receipts import only_receipt
from .e2e_pending import AWAITING_F2B_RECONCILE_REPLAY
from .e2e_world import CrawlioWorld

DROPPED_KEY = inventory_key("part-1.parquet", "us")
RECONCILE_NEVER_CLAIMS = cases_of(Order.AT_ONCE_RECONCILE_OWNS)
RECONCILE_ANNOUNCES_ETAG = RECONCILE_NEVER_CLAIMS | {
    (SHA256, Order.RECONCILE_FIRST),
    (SHA256, Order.AT_ONCE_NOTIFICATION_OWNS),
}
RECONCILE_LEAVES_NO_RECEIPT = cases_of(
    Order.RECONCILE_FIRST, Order.AT_ONCE_NOTIFICATION_OWNS, Order.AT_ONCE_RECONCILE_OWNS
)
RECONCILE_ANNOUNCES_ETAG_AFTER_REPLAY = RECONCILE_NEVER_CLAIMS | {
    (SHA256, Order.AT_ONCE_NOTIFICATION_OWNS),
}


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> IngestLog:
    return IngestLog(caplog)


def notified_only(flavour: Flavour, log: IngestLog) -> CrawlioWorld:
    observed = bootstrapped(flavour, log)
    world = observed.world
    observed.deliver(flavour.put(world, SUBJECT_KEY, inventory_parquet()))

    return world


def dropped_notification(
    flavour: Flavour, log: IngestLog
) -> tuple[CrawlioWorld, SqsMessage]:
    world = flavour.world()
    ObservedWorld(world, log).deliver(
        flavour.put(world, BOOTSTRAP_KEY, inventory_parquet())
    )
    message = world.message(flavour.put(world, DROPPED_KEY, inventory_parquet(4)))

    return world, message


class TestEveryArrivalOrder:
    @every_flavour_and_order(RECONCILE_NEVER_CLAIMS)
    def test_the_object_ends_with_exactly_one_final_receipt(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log)

        receipt = only_receipt(arrival.world, SUBJECT_KEY)

        assert receipt.status is ReceiptStatus.COMMITTED
        assert receipt.version.generation.startswith(flavour.generation_prefix)
        assert receipt.write_ordinal == 0
        assert arrival.world.receipts_for(SUBJECT_KEY).in_flight == ()

    @every_flavour_and_order(RECONCILE_ANNOUNCES_ETAG)
    def test_the_object_is_announced_under_one_distinct_id(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log)

        ids = arrival.world.partition_available_ids_for(SUBJECT_KEY)

        reference = notified_only(flavour, log)
        assert len(ids) == 1
        assert ids == reference.partition_available_ids_for(SUBJECT_KEY)

    @every_flavour_and_order(RECONCILE_LEAVES_NO_RECEIPT)
    def test_the_second_arrival_registers_nothing_and_writes_no_catalog_entry(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log)

        assert arrival.second.declined
        assert not arrival.second.registered
        assert arrival.second.spent.inspections == 0
        assert arrival.second.spent.catalog_writes == 0
        assert arrival.second.spent.published == 0

    @every_flavour_and_order(RECONCILE_NEVER_CLAIMS)
    def test_the_catalog_ends_identical_in_every_order(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log)

        reference = notified_only(flavour, log)

        assert arrival.world.catalog_snapshot() == reference.catalog_snapshot()
        assert versions_of_the_table(arrival.world) == versions_of_the_table(reference)


class TestSecondArrival:
    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_a_notification_after_a_reconcile_is_a_duplicate(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, Order.RECONCILE_FIRST, log)

        notification = arrival.second_delivery

        assert notification.outcomes == {DUPLICATE: 1}
        assert notification.failed_ids == ()

    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_a_notification_inside_a_reconcile_claim_is_busy_then_a_duplicate(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, Order.AT_ONCE_RECONCILE_OWNS, log)
        notification = arrival.second_delivery
        retried = ObservedWorld(arrival.world, log).deliver(arrival.message.redelivered)

        assert notification.outcomes == {BUSY: 1}
        assert notification.failed_ids == (arrival.message.message_id,)
        assert retried.outcomes == {DUPLICATE: 1}
        assert retried.spent.catalog_writes == 0
        assert retried.spent.published == 0


class TestStagedReplayAfterASinkFailure:
    @every_flavour_and_order(RECONCILE_NEVER_CLAIMS)
    def test_the_receipt_is_finalized_once_the_staged_events_are_accepted(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log, first_path_sink_fails=True)

        receipt = only_receipt(arrival.world, SUBJECT_KEY)

        assert receipt.status is ReceiptStatus.COMMITTED
        assert receipt.version.generation.startswith(flavour.generation_prefix)
        assert receipt.write_ordinal == 0
        assert arrival.world.receipts_for(SUBJECT_KEY).in_flight == ()

    @every_flavour_and_order(RECONCILE_ANNOUNCES_ETAG_AFTER_REPLAY)
    def test_the_object_is_announced_under_one_distinct_id_after_the_replay(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log, first_path_sink_fails=True)

        ids = arrival.world.partition_available_ids_for(SUBJECT_KEY)

        reference = notified_only(flavour, log)
        assert len(ids) == 1
        assert ids == reference.partition_available_ids_for(SUBJECT_KEY)

    @every_flavour_and_order(RECONCILE_NEVER_CLAIMS)
    def test_the_catalog_ends_identical_after_the_replay(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = arrive(flavour, order, log, first_path_sink_fails=True)

        reference = notified_only(flavour, log)

        assert arrival.world.catalog_snapshot() == reference.catalog_snapshot()

    @every_flavour()
    def test_a_redelivered_notification_replays_without_reading_the_object(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        arrival = arrive(
            flavour, Order.NOTIFICATION_FIRST, log, first_path_sink_fails=True
        )

        first = arrival.first_delivery
        replayed = arrival.replayed

        assert first.outcomes == {RETRY: 1}
        assert first.failed_ids == (arrival.message.message_id,)
        assert replayed is not None
        assert replayed.outcomes == {REGISTERED: 1}
        assert replayed.spent.s3_reads == 0
        assert replayed.spent.catalog_writes == 0

    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_a_notification_after_a_failed_reconcile_replays_without_inspecting(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        arrival = arrive(
            flavour, Order.RECONCILE_FIRST, log, first_path_sink_fails=True
        )

        notification = arrival.second_delivery

        assert notification.outcomes == {REGISTERED: 1}
        assert notification.spent.inspections == 0
        assert notification.spent.catalog_writes == 0


class TestReconcileOfACatalogedPartition:
    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_reconcile_gives_a_dropped_notification_a_receipt_and_one_announcement(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        world, _message = dropped_notification(flavour, log)

        ObservedWorld(world, log).reconcile()

        receipt = only_receipt(world, DROPPED_KEY)
        assert receipt.status is ReceiptStatus.COMMITTED
        assert receipt.version.generation.startswith(flavour.generation_prefix)
        assert len(world.partition_available_ids_for(DROPPED_KEY)) == 1

    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_the_recovered_object_has_the_id_its_notification_would_have_given_it(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        recovered, _message = dropped_notification(flavour, log)
        notified, message = dropped_notification(flavour, log)

        ObservedWorld(recovered, log).reconcile()
        ObservedWorld(notified, log).deliver(message)

        assert recovered.partition_available_ids_for(DROPPED_KEY) == (
            notified.partition_available_ids_for(DROPPED_KEY)
        )
        assert len(recovered.partition_available_ids_for(DROPPED_KEY)) == 1

    @AWAITING_F2B_RECONCILE_REPLAY
    @every_flavour()
    def test_the_late_notification_of_a_recovered_object_is_a_duplicate(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        world, message = dropped_notification(flavour, log)
        observed = ObservedWorld(world, log)
        observed.reconcile()

        late = observed.deliver(message)

        assert late.outcomes == {DUPLICATE: 1}
        assert late.spent.catalog_writes == 0
        assert late.spent.published == 0
