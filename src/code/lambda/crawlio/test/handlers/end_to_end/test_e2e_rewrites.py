from dataclasses import replace

import pytest
from crawlio.domain.state import ReceiptStatus

from .e2e_orders_arrivals import (
    SUBJECT_KEY,
    Order,
    bootstrapped,
    versions_of_the_table,
)
from .e2e_orders_flavours import REPEATABLE_FLAVOURS, VERSIONED, Flavour
from .e2e_orders_observed import (
    DUPLICATE,
    IDLE,
    REGISTERED,
    RETRY,
    SUPERSEDED,
    IngestLog,
)
from .e2e_orders_overwrites import (
    old_generation_delivered_late,
    only_the_newest,
    overwritten_during_inspection,
    reads_to_inspect_in_full,
)
from .e2e_orders_params import (
    cases_of,
    every_flavour,
    every_flavour_and_change,
    every_flavour_and_order,
    every_flavour_and_rewrite,
)
from .e2e_orders_receipts import (
    only_receipt,
    receipt_of_generation,
    without_completion_time,
)
from .e2e_orders_rewrites import (
    ORIGINAL_BODY,
    Change,
    Rewrite,
    announcements,
    delivered_cleanly,
    rewrite_arrival,
    rewritten,
    rewritten_by_notification,
)
from .e2e_orders_staged import changed_after_staging

EVERY_REWRITE = frozenset(
    (flavour, rewrite) for flavour in REPEATABLE_FLAVOURS for rewrite in Rewrite
)
RECONCILE_CLAIMS_NOTHING = cases_of(Order.AT_ONCE_RECONCILE_OWNS)
RECONCILE_MISSES_THE_REWRITE = cases_of(
    Order.RECONCILE_FIRST, Order.AT_ONCE_RECONCILE_OWNS
)


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture) -> IngestLog:
    return IngestLog(caplog)


class TestOverwriteDuringInspection:
    @every_flavour()
    def test_the_aborted_inspection_is_superseded_and_emits_nothing(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        overwrite = overwritten_during_inspection(flavour, log)

        aborted = overwrite.aborted

        assert aborted.outcomes == {SUPERSEDED: 1}
        assert aborted.failed_ids == ()
        assert aborted.spent.inspections == 1
        assert aborted.spent.inspections < reads_to_inspect_in_full(flavour, log)
        assert overwrite.reads_before_the_overwrite == 1
        assert aborted.spent.catalog_writes == 0
        assert aborted.spent.published == 0
        older = receipt_of_generation(
            overwrite.world, overwrite.key, overwrite.older_generation
        )
        assert older.status is ReceiptStatus.SUPERSEDED

    @every_flavour()
    def test_the_catalog_ends_equal_to_processing_only_the_newest_generation(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        overwrite = overwritten_during_inspection(flavour, log)

        overwrite.observed.deliver(overwrite.newest)

        newest_only = only_the_newest(flavour, log).world
        assert overwrite.world.catalog_snapshot() == newest_only.catalog_snapshot()
        assert versions_of_the_table(overwrite.world) == versions_of_the_table(
            newest_only
        )
        assert announcements(overwrite.world) == announcements(newest_only)

    @every_flavour()
    def test_a_redelivered_old_generation_is_a_duplicate_with_no_catalog_write(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        overwrite = overwritten_during_inspection(flavour, log)
        overwrite.observed.deliver(overwrite.newest)

        redelivered = overwrite.observed.deliver(overwrite.older.redelivered)

        assert redelivered.outcomes == {DUPLICATE: 1}
        assert redelivered.failed_ids == ()
        assert redelivered.spent.catalog_writes == 0
        assert redelivered.spent.published == 0

    @every_flavour()
    def test_an_old_generation_delivered_late_is_superseded_with_no_catalog_write(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        late = old_generation_delivered_late(flavour, log)

        delivery = late.delivery

        assert delivery.outcomes == {SUPERSEDED: 1}
        assert delivery.failed_ids == ()
        assert delivery.spent.catalog_writes == 0
        assert delivery.spent.published == 0
        assert late.world.catalog_snapshot() == late.catalog_before


class TestStagedReplayAfterAnObjectChange:
    @every_flavour_and_change()
    def test_the_catalog_commit_landed_before_the_object_changed(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)

        refused = staged.refused

        clean = delivered_cleanly(flavour, log).world
        assert refused.outcomes == {RETRY: 1}
        assert refused.failed_ids == (staged.message.message_id,)
        assert refused.spent.published == 0
        assert staged.world.catalog_snapshot() == clean.catalog_snapshot()

    @every_flavour_and_change()
    def test_the_staged_envelopes_are_replayed_unchanged(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)

        staged.observed.deliver(staged.message.redelivered)

        clean = delivered_cleanly(flavour, log).world
        assert announcements(staged.world) == announcements(clean)

    @every_flavour_and_change()
    def test_the_receipt_is_finalized_with_the_staged_intended_receipt(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)

        staged.observed.deliver(staged.message.redelivered)

        receipt = receipt_of_generation(staged.world, staged.key, staged.generation)
        clean = delivered_cleanly(flavour, log).world
        intended = receipt_of_generation(clean, staged.key, staged.generation)
        assert receipt.status is ReceiptStatus.COMMITTED
        assert without_completion_time(receipt) == without_completion_time(intended)
        assert staged.world.receipts_for(staged.key).in_flight == ()

    @every_flavour_and_change()
    def test_the_replay_reads_no_object_and_writes_no_catalog_entry(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)

        replay = staged.observed.deliver(staged.message.redelivered)

        assert replay.outcomes == {REGISTERED: 1}
        assert replay.failed_ids == ()
        assert replay.spent.s3_reads == 0
        assert replay.spent.catalog_writes == 0

    @every_flavour_and_change()
    def test_the_change_is_then_processed_as_after_a_clean_ingest(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)
        staged.observed.deliver(staged.message.redelivered)

        staged.observed.deliver(staged.change)

        clean = delivered_cleanly(flavour, log)
        clean.deliver(change.apply(flavour, clean.world, staged.key))
        assert staged.world.catalog_snapshot() == clean.world.catalog_snapshot()
        assert announcements(staged.world) == announcements(clean.world)

    @every_flavour_and_change()
    def test_a_change_notified_before_the_replay_leaves_the_staged_replay_intact(
        self, flavour: Flavour, change: Change, log: IngestLog
    ) -> None:
        staged = changed_after_staging(flavour, log, change)
        staged.observed.deliver(staged.change)

        replay = staged.observed.deliver(staged.message.redelivered)

        clean = delivered_cleanly(flavour, log).world
        receipt = receipt_of_generation(staged.world, staged.key, staged.generation)
        assert replay.outcomes == {REGISTERED: 1}
        assert replay.spent.s3_reads == 0
        assert replay.spent.catalog_writes == 0
        assert receipt.status is ReceiptStatus.COMMITTED
        assert set(announcements(clean)) <= set(announcements(staged.world))


class TestRewriteOfARepeatedGeneration:
    @every_flavour_and_rewrite()
    def test_the_rewrite_is_inspected_again_and_announced_under_a_new_id(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten(flavour, log, rewrite)

        delivery = scenario.observed.deliver(scenario.restored)

        published = scenario.world.partition_available_publications_for(scenario.key)
        assert delivery.outcomes == {REGISTERED: 1}
        assert delivery.spent.inspections > 0
        assert len(published) == len(scenario.ids_before) + 1
        assert published[:-1] == scenario.ids_before
        assert published[-1] not in scenario.ids_before

    @every_flavour_and_rewrite()
    def test_the_rewrite_reopens_the_receipt_with_the_next_write_ordinal(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten_by_notification(flavour, log, rewrite)

        receipts = scenario.world.receipts_for(scenario.key)

        reopened = receipt_of_generation(
            scenario.world, scenario.key, scenario.generation
        )
        assert reopened.status is ReceiptStatus.COMMITTED
        assert reopened.write_ordinal == 1
        assert len(receipts.final) == len(scenario.ids_before)
        assert receipts.in_flight == ()

    @every_flavour_and_rewrite()
    def test_a_redelivery_of_the_earlier_write_is_a_duplicate_with_no_work(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten_by_notification(flavour, log, rewrite)

        stale = scenario.observed.deliver(scenario.original.redelivered)

        assert stale.outcomes == {DUPLICATE: 1}
        assert stale.failed_ids == ()
        assert stale.spent == IDLE

    @every_flavour_and_rewrite()
    def test_a_redelivery_of_the_rewrite_is_a_duplicate_with_no_work(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten_by_notification(flavour, log, rewrite)

        repeated = scenario.observed.deliver(scenario.restored.redelivered)

        assert repeated.outcomes == {DUPLICATE: 1}
        assert repeated.failed_ids == ()
        assert repeated.spent == IDLE

    @every_flavour_and_rewrite()
    def test_a_reconcile_after_the_notified_rewrite_announces_nothing_more(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten_by_notification(flavour, log, rewrite)
        ids_after_notification = scenario.world.partition_available_publications_for(
            scenario.key
        )

        reconciled = scenario.observed.reconcile()

        reopened = receipt_of_generation(
            scenario.world, scenario.key, scenario.generation
        )
        assert not reconciled.registered
        assert reconciled.spent.catalog_writes == 0
        assert reconciled.spent.published == 0
        assert (
            scenario.world.partition_available_publications_for(scenario.key)
            == ids_after_notification
        )
        assert reopened.write_ordinal == 1

    @every_flavour_and_rewrite(EVERY_REWRITE)
    def test_a_reconcile_alone_reopens_the_rewritten_object(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten(flavour, log, rewrite)

        reconciled = scenario.observed.reconcile()

        published = scenario.world.partition_available_publications_for(scenario.key)
        reopened = receipt_of_generation(
            scenario.world, scenario.key, scenario.generation
        )
        assert reconciled.registered
        assert reopened.status is ReceiptStatus.COMMITTED
        assert reopened.write_ordinal == 1
        assert len(published) == len(scenario.ids_before) + 1
        assert published[:-1] == scenario.ids_before
        assert published[-1] not in scenario.ids_before

    @every_flavour_and_rewrite(EVERY_REWRITE)
    def test_a_notification_after_the_reconciled_rewrite_is_a_duplicate_under_the_same_id(
        self, flavour: Flavour, rewrite: Rewrite, log: IngestLog
    ) -> None:
        scenario = rewritten(flavour, log, rewrite)
        scenario.observed.reconcile()

        late = scenario.observed.deliver(scenario.restored)

        notified = rewritten_by_notification(flavour, log, rewrite)
        assert late.outcomes == {DUPLICATE: 1}
        assert late.spent.catalog_writes == 0
        assert late.spent.published == 0
        assert scenario.world.partition_available_publications_for(
            scenario.key
        ) == notified.world.partition_available_publications_for(notified.key)

    @every_flavour()
    def test_a_rewrite_within_one_second_is_caught_only_by_the_notification(
        self, flavour: Flavour, log: IngestLog
    ) -> None:
        scenario = rewritten(flavour, log, Rewrite.BACK_AND_FORTH, within_a_second=True)

        reconciled = scenario.observed.reconcile()
        untouched = receipt_of_generation(
            scenario.world, scenario.key, scenario.generation
        )
        notified = scenario.observed.deliver(scenario.restored)

        reopened = receipt_of_generation(
            scenario.world, scenario.key, scenario.generation
        )
        assert not reconciled.registered
        assert untouched.write_ordinal == 0
        assert notified.outcomes == {REGISTERED: 1}
        assert reopened.write_ordinal == 1


class TestRewriteInEveryArrivalOrder:
    @every_flavour_and_order(RECONCILE_CLAIMS_NOTHING)
    def test_each_generation_ends_with_one_final_receipt_and_the_rewrite_with_one_new_id(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = rewrite_arrival(flavour, order, log)

        receipts = arrival.world.receipts_for(arrival.key)

        published = arrival.world.partition_available_publications_for(arrival.key)
        reference = rewritten_by_notification(flavour, log, Rewrite.BACK_AND_FORTH)
        assert [receipt.status for receipt in receipts.final] == [
            ReceiptStatus.COMMITTED,
            ReceiptStatus.COMMITTED,
        ]
        assert sorted(receipt.write_ordinal for receipt in receipts.final) == [0, 1]
        assert receipts.in_flight == ()
        assert len(published) == len(set(published)) == 3
        assert published == reference.world.partition_available_publications_for(
            reference.key
        )

    @every_flavour_and_order(RECONCILE_MISSES_THE_REWRITE)
    def test_the_second_arrival_registers_nothing_and_writes_no_catalog_entry(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = rewrite_arrival(flavour, order, log)

        assert arrival.second.declined
        assert not arrival.second.registered
        assert arrival.second.spent.inspections == 0
        assert arrival.second.spent.catalog_writes == 0
        assert arrival.second.spent.published == 0

    @every_flavour_and_order(RECONCILE_CLAIMS_NOTHING)
    def test_the_catalog_ends_identical_in_every_order(
        self, flavour: Flavour, order: Order, log: IngestLog
    ) -> None:
        arrival = rewrite_arrival(flavour, order, log)

        reference = rewritten_by_notification(flavour, log, Rewrite.BACK_AND_FORTH)

        assert arrival.world.catalog_snapshot() == reference.world.catalog_snapshot()


class TestRewriteOfAVersionedObject:
    def test_a_greater_sequencer_for_the_same_version_stays_a_duplicate(
        self, log: IngestLog
    ) -> None:
        observed = bootstrapped(VERSIONED, log)
        world = observed.world
        write = VERSIONED.put(world, SUBJECT_KEY, ORIGINAL_BODY)
        observed.deliver(write)
        ids_before = world.partition_available_publications_for(SUBJECT_KEY)
        renotified = world.message(replace(write, sequencer="FFFFFFFFFFFFFFFF"))

        delivery = observed.deliver(renotified)

        receipt = only_receipt(world, SUBJECT_KEY)
        assert delivery.outcomes == {DUPLICATE: 1}
        assert delivery.spent == IDLE
        assert receipt.version.generation.startswith(VERSIONED.generation_prefix)
        assert receipt.write_ordinal == 0
        assert world.partition_available_publications_for(SUBJECT_KEY) == ids_before
