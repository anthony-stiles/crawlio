from collections.abc import Mapping

import pytest
from _pytest.mark import ParameterSet
from crawlio.adapters.faults.crash_plan import CrashTiming, FailurePoint, PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.events import EventOrigin
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.errors import TransientError

from ..application.ingest_fixtures import VALUES
from .fault_matrix import REPLAYED_FROM_STAGED_ENVELOPES
from .overwrite import NEW_GENERATION, OLD_GENERATION, Change, Race

RECONCILE_WITHOUT_RECEIPT = (
    "Known limit: reconcile registers the new generation without a receipt, "
    "so a late notification re-registers it"
)
ARRIVAL_ORDERS = [
    pytest.param(False, id="old-then-new"),
    pytest.param(True, id="new-then-old"),
]
SINK_REJECTS_ONCE = FailurePoint(
    PortCall.SINK_PUBLISH,
    CrashTiming.BEFORE,
    TransientError("sink.publish", "SlowDown"),
)
CHANGES = {
    "etag-overwritten": (IntegrityMode.ETAG, Change.OVERWRITTEN),
    "etag-deleted": (IntegrityMode.ETAG, Change.DELETED),
    "sha256-overwritten": (IntegrityMode.SHA256, Change.OVERWRITTEN),
    "sha256-deleted": (IntegrityMode.SHA256, Change.DELETED),
}
OVERWRITES = {name: case for name, case in CHANGES.items() if "overwritten" in name}
NO_MARKS: Mapping[str, pytest.MarkDecorator] = {}


def staged_cases(
    marks: Mapping[str, pytest.MarkDecorator],
    changes: Mapping[str, tuple[IntegrityMode, Change]] = CHANGES,
) -> list[ParameterSet]:
    return [
        pytest.param(
            mode,
            change,
            id=name,
            marks=[marks[name]] if name in marks else [],
        )
        for name, (mode, change) in changes.items()
    ]


def superseded_in_flight() -> Race:
    race = Race()
    race.overwrite_during_first_inspection()

    assert race.deliver(race.first_arrival) == (IngestOutcome.SUPERSEDED,)
    race.require_overwrite_during_inspection()

    return race


def new_generation_registered_after_old_was_superseded() -> Race:
    race = superseded_in_flight()

    assert race.deliver(race.second_arrival) == (IngestOutcome.REGISTERED,)

    return race


def new_generation_committed_before_late_old_arrival() -> Race:
    race = Race()
    race.overwrite_before_any_read()

    assert race.deliver(race.second_arrival) == (IngestOutcome.REGISTERED,)

    return race


def reconciled_after_old_was_superseded() -> Race:
    race = superseded_in_flight()

    assert race.apply_plan(race.reconcile_plan()) == (RepairOutcome.REGISTERED,)

    return race


def staged_then_changed(mode: IntegrityMode, change: Change) -> Race:
    race = Race(mode, [SINK_REJECTS_ONCE])
    race.fail_publish_after_staging()
    race.change_object(change)

    return race


def redelivered_after_change(mode: IntegrityMode, change: Change) -> Race:
    race = staged_then_changed(mode, change)
    race.deliver(race.first_arrival)

    return race


class TestFixtureAssumptions:
    def test_a_parquet_footer_takes_two_range_reads(self) -> None:
        race = Race()

        outcomes = race.deliver(race.first_arrival)

        assert outcomes == (IngestOutcome.REGISTERED,)
        assert race.store.range_reads[race.first] == 2

    def test_the_failed_publish_is_a_pinned_staged_replay_point(self) -> None:
        pinned = REPLAYED_FROM_STAGED_ENVELOPES["register-new-partition"]

        assert str(SINK_REJECTS_ONCE.point) in pinned


class TestOverwrittenMidInspection:
    def test_the_overwritten_generation_is_superseded_with_no_effects(self) -> None:
        race = Race()
        race.overwrite_during_first_inspection()
        before = race.effects()

        outcomes = race.deliver(race.first_arrival)

        assert outcomes == (IngestOutcome.SUPERSEDED,)
        race.require_overwrite_during_inspection()
        assert race.effects() == before
        assert race.listing(race.first) == []

    def test_the_superseded_generation_gets_a_superseded_receipt(self) -> None:
        race = superseded_in_flight()

        assert race.final_statuses() == {race.first: ReceiptStatus.SUPERSEDED}

    def test_the_new_generation_registers_on_its_own_notification(self) -> None:
        race = new_generation_registered_after_old_was_superseded()

        race.assert_matches_processing_only_the_new_generation()

    def test_each_generation_ends_with_exactly_one_final_receipt(self) -> None:
        race = new_generation_registered_after_old_was_superseded()

        assert race.final_statuses() == {
            race.first: ReceiptStatus.SUPERSEDED,
            race.second: ReceiptStatus.COMMITTED,
        }

    def test_every_later_arrival_is_a_duplicate_without_effects(self) -> None:
        race = new_generation_registered_after_old_was_superseded()

        outcomes = race.deliver_without_effects(race.second_arrival, race.first_arrival)

        assert outcomes == (IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE)
        race.assert_matches_processing_only_the_new_generation()


class TestSupersededRedelivery:
    @pytest.mark.parametrize(
        "new_generation_registered", [False, True], ids=["before", "after"]
    )
    def test_redelivering_the_superseded_generation_is_a_duplicate_without_effects(
        self, new_generation_registered: bool
    ) -> None:
        race = superseded_in_flight()
        if new_generation_registered:
            race.deliver(race.second_arrival)

        outcomes = race.deliver_without_effects(race.first_arrival)

        assert outcomes == (IngestOutcome.DUPLICATE,)
        assert race.store.opened.count(race.first) == 1
        assert race.listing(race.first) == []

    def test_redelivering_the_new_generation_is_a_duplicate_without_effects(
        self,
    ) -> None:
        race = new_generation_registered_after_old_was_superseded()

        outcomes = race.deliver_without_effects(race.second_arrival)

        assert outcomes == (IngestOutcome.DUPLICATE,)


class TestReconcileRecoversTheDroppedNotification:
    def test_reconcile_registers_the_new_generation_as_a_reconcile_run(self) -> None:
        race = superseded_in_flight()

        plan = race.reconcile_plan()
        outcomes = race.apply_plan(plan)

        assert [(item.action, item.values, item.apply) for item in plan] == [
            (ReconcileAction.REGISTER, VALUES, True)
        ]
        assert outcomes == (RepairOutcome.REGISTERED,)
        race.assert_reconciled_matches_processing_only_the_new_generation()
        assert {envelope.origin for envelope in race.published()} == {
            EventOrigin.RECONCILE
        }

    def test_the_superseded_generation_stays_superseded_after_reconcile(self) -> None:
        race = reconciled_after_old_was_superseded()

        assert race.final_statuses()[race.first] is ReceiptStatus.SUPERSEDED

    def test_a_late_notification_after_reconcile_leaves_one_announcement(self) -> None:
        race = reconciled_after_old_was_superseded()

        race.deliver(race.second_arrival)

        race.assert_reconciled_matches_processing_only_the_new_generation()

    @pytest.mark.xfail(strict=True, reason=RECONCILE_WITHOUT_RECEIPT)
    def test_reconcile_commits_the_new_generation_with_a_committed_receipt(
        self,
    ) -> None:
        race = reconciled_after_old_was_superseded()

        assert race.final_statuses().get(race.second) is ReceiptStatus.COMMITTED

    @pytest.mark.xfail(strict=True, reason=RECONCILE_WITHOUT_RECEIPT)
    def test_a_late_notification_after_reconcile_is_a_duplicate(self) -> None:
        race = reconciled_after_old_was_superseded()

        outcomes = race.deliver(race.second_arrival)

        assert outcomes == (IngestOutcome.DUPLICATE,)

    @pytest.mark.xfail(strict=True, reason=RECONCILE_WITHOUT_RECEIPT)
    def test_a_late_notification_after_reconcile_has_no_effects(self) -> None:
        race = reconciled_after_old_was_superseded()

        race.deliver_without_effects(race.second_arrival)


class TestLateNotificationForTheOldGeneration:
    def test_a_late_old_arrival_is_superseded_without_effects(self) -> None:
        race = new_generation_committed_before_late_old_arrival()

        outcomes = race.deliver_without_effects(race.first_arrival)

        assert outcomes == (IngestOutcome.SUPERSEDED,)
        race.require_old_generation_unreadable()
        race.assert_matches_processing_only_the_new_generation()

    def test_a_late_old_arrival_ends_with_a_superseded_receipt(self) -> None:
        race = new_generation_committed_before_late_old_arrival()

        race.deliver(race.first_arrival)

        assert race.final_statuses() == {
            race.first: ReceiptStatus.SUPERSEDED,
            race.second: ReceiptStatus.COMMITTED,
        }

    def test_redelivering_the_late_old_arrival_is_a_duplicate_without_effects(
        self,
    ) -> None:
        race = new_generation_committed_before_late_old_arrival()
        race.deliver(race.first_arrival)

        outcomes = race.deliver_without_effects(race.first_arrival)

        assert outcomes == (IngestOutcome.DUPLICATE,)
        race.require_old_generation_unreadable()


class TestBothArrivalsInOneBatch:
    @pytest.mark.parametrize("new_arrives_first", ARRIVAL_ORDERS)
    def test_the_old_generation_is_superseded_and_the_new_one_registers(
        self, new_arrives_first: bool
    ) -> None:
        race = Race()
        race.overwrite_during_first_inspection()
        batch = race.batch(new_arrives_first)

        outcomes = dict(zip(batch, race.deliver(*batch), strict=True))

        assert outcomes == {
            race.first_arrival: IngestOutcome.SUPERSEDED,
            race.second_arrival: IngestOutcome.REGISTERED,
        }
        race.require_overwrite_during_inspection()
        race.assert_matches_processing_only_the_new_generation()

    @pytest.mark.parametrize("new_arrives_first", ARRIVAL_ORDERS)
    def test_each_generation_ends_with_exactly_one_final_receipt(
        self, new_arrives_first: bool
    ) -> None:
        race = Race()
        race.overwrite_during_first_inspection()

        race.deliver(*race.batch(new_arrives_first))

        assert race.final_statuses() == {
            race.first: ReceiptStatus.SUPERSEDED,
            race.second: ReceiptStatus.COMMITTED,
        }

    @pytest.mark.parametrize("new_arrives_first", ARRIVAL_ORDERS)
    def test_redelivering_the_batch_is_all_duplicates_without_effects(
        self, new_arrives_first: bool
    ) -> None:
        race = Race()
        race.overwrite_during_first_inspection()
        batch = race.batch(new_arrives_first)
        race.deliver(*batch)

        outcomes = race.deliver_without_effects(*batch)

        assert outcomes == (IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE)
        race.require_overwrite_during_inspection()
        race.assert_matches_processing_only_the_new_generation()


class TestStagedReplayAfterAnObjectChange:
    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS))
    def test_the_failed_publish_leaves_the_old_generation_committed_and_staged(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = staged_then_changed(mode, change)

        race.assert_catalog_matches_processing_only(OLD_GENERATION)
        assert race.published() == ()
        assert race.final_statuses() == {}

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS))
    def test_the_staged_envelopes_are_replayed_unchanged_with_the_same_ids(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        assert race.published() == race.staged

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS))
    def test_the_old_generation_ends_with_one_committed_receipt_not_superseded_or_removed(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        assert race.final_statuses() == {race.first: ReceiptStatus.COMMITTED}

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS))
    def test_the_replayed_receipt_carries_the_intended_fields(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        race.assert_receipt_matches_processing_the_old_generation_directly()

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS))
    def test_the_catalog_still_matches_processing_the_old_generation(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        race.assert_catalog_matches_processing_only(OLD_GENERATION)

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS, OVERWRITES))
    def test_the_new_generation_converges_through_its_own_notification(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        race.deliver(race.second_arrival)

        race.assert_catalog_matches_processing_only(NEW_GENERATION)
        assert race.listing(race.second) != []

    @pytest.mark.parametrize(("mode", "change"), staged_cases(NO_MARKS, OVERWRITES))
    def test_both_generations_end_with_a_committed_receipt(
        self, mode: IntegrityMode, change: Change
    ) -> None:
        race = redelivered_after_change(mode, change)

        race.deliver(race.second_arrival)

        assert race.final_statuses() == {
            race.first: ReceiptStatus.COMMITTED,
            race.second: ReceiptStatus.COMMITTED,
        }
