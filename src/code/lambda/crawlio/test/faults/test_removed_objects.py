from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint, PortCall
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.contract import IntegrityMode
from crawlio.domain.object_events import ObjectEventKind
from crawlio.domain.state import ReceiptStatus

from ..application.application_fixtures import INVENTORY_SCHEMA
from ..application.ingest_fixtures import CONTRACT
from .convergence import Convergence, final_receipts
from .fault_matrix import INVENTORY_FIRST, FlowEvent
from .replay_harness import (
    CREATED,
    FLOW_BY_NAME,
    Arrangement,
    HookedPlan,
    IngestWorker,
    arrange,
    event_of,
    is_terminal,
    positioned_points,
    scenario_of,
    settled_lake,
)

OBJECT_REMOVED = IngestOutcome.OBJECT_REMOVED
REMOVED_RECEIPT = ReceiptStatus.REMOVED
FLOW = FLOW_BY_NAME["register-new-partition"]
FIRST_READ = FLOW.trace.index(PortCall.OBJECTS_OPEN)
BEFORE_THE_READ = [
    point for position, point in positioned_points(FLOW.trace) if position <= FIRST_READ
]
AFTER_THE_READ = [
    point for position, point in positioned_points(FLOW.trace) if position > FIRST_READ
]
CLAIMED_THEN_CONCLUDED = [
    PortCall.RECEIPTS_CLAIM,
    PortCall.OBJECTS_OPEN,
    PortCall.RECEIPTS_COMPLETE,
]
SHA256_CONTRACT = replace(CONTRACT, integrity=IntegrityMode.SHA256)


@dataclass(slots=True)
class Deletion:
    arrangement: Arrangement
    fired: int = 0

    def __call__(self) -> None:
        self.arrangement.lake.objects.delete(self.arrangement.events[0].key)
        self.fired += 1


def deleted_up_front() -> Arrangement:
    arrangement = arrange(FLOW)
    Deletion(arrangement)()

    return arrangement


def deliver_again(
    arrangement: Arrangement,
) -> tuple[tuple[IngestOutcome, ...], list[PortCall]]:
    plan = HookedPlan()
    outcomes = IngestWorker.over(arrangement.lake, arrangement.contract, plan).handle(
        arrangement.events
    )

    return outcomes, plan.trace


def concluded_after_the_claim() -> Arrangement:
    arrangement = deleted_up_front()
    outcomes, trace = deliver_again(arrangement)
    assert outcomes == (OBJECT_REMOVED,)
    assert trace == CLAIMED_THEN_CONCLUDED

    return arrangement


class TestRemovedAfterTheClaim:
    def test_a_deleted_object_is_concluded_with_a_removed_receipt(self) -> None:
        arrangement = concluded_after_the_claim()

        assert arrangement.final_status_of(0) is REMOVED_RECEIPT
        assert not arrangement.emitted()

    @pytest.mark.parametrize("point", BEFORE_THE_READ, ids=str)
    def test_a_deletion_before_the_bytes_are_read_is_concluded_the_same_way(
        self, point: CrashPoint
    ) -> None:
        reference = concluded_after_the_claim()
        actual = arrange(FLOW)
        deletion = Deletion(actual)
        plan = HookedPlan().at(point, deletion)

        outcomes = IngestWorker.over(actual.lake, actual.contract, plan).handle(
            actual.events
        )

        assert deletion.fired == 1
        assert outcomes == (OBJECT_REMOVED,)
        assert plan.trace == CLAIMED_THEN_CONCLUDED
        assert actual.final_status_of(0) is REMOVED_RECEIPT
        Convergence(reference.lake, actual.lake).verify(actual.inputs())

    def test_a_redelivery_is_a_duplicate_that_changes_nothing(self) -> None:
        reference = concluded_after_the_claim()
        actual = concluded_after_the_claim()

        outcomes, trace = deliver_again(actual)

        assert outcomes == (IngestOutcome.DUPLICATE,)
        assert trace == [PortCall.RECEIPTS_CLAIM, PortCall.OBJECTS_HEAD]
        assert actual.final_status_of(0) is REMOVED_RECEIPT
        Convergence(reference.lake, actual.lake).verify(actual.inputs())


class TestDeletedAfterTheBytesWereRead:
    @pytest.mark.parametrize("point", AFTER_THE_READ, ids=str)
    def test_the_registration_is_unaffected(self, point: CrashPoint) -> None:
        reference = scenario_of(FLOW).reference()
        actual = arrange(FLOW)
        deletion = Deletion(actual)
        plan = HookedPlan().at(point, deletion)

        outcomes = IngestWorker.over(actual.lake, actual.contract, plan).handle(
            actual.events
        )

        assert deletion.fired == 1
        assert outcomes == (IngestOutcome.REGISTERED,)
        assert actual.final_status_of(0) is ReceiptStatus.COMMITTED
        Convergence(reference.lake, actual.lake).verify(actual.inputs())


class TestRemovedBeforeTheClaim:
    @staticmethod
    def arrive() -> Arrangement:
        lake, _ = settled_lake(SHA256_CONTRACT, INVENTORY_SCHEMA)
        stale = event_of(lake, SHA256_CONTRACT, FlowEvent(CREATED, INVENTORY_FIRST))
        event_of(
            lake, SHA256_CONTRACT, FlowEvent(ObjectEventKind.REMOVED, INVENTORY_FIRST)
        )

        return Arrangement(
            lake, SHA256_CONTRACT, (stale,), (), len(lake.sink.published)
        )

    @pytest.mark.parametrize("deliveries", [1, 2], ids=["first", "redelivered"])
    def test_nothing_is_recorded_for_an_object_that_was_gone_at_identification(
        self, deliveries: int
    ) -> None:
        pristine, _ = settled_lake(SHA256_CONTRACT, INVENTORY_SCHEMA)
        arrangement = self.arrive()

        for _ in range(deliveries):
            outcomes, trace = deliver_again(arrangement)

            assert outcomes == (OBJECT_REMOVED,)
            assert is_terminal(outcomes)
            assert trace == [PortCall.OBJECTS_HEAD]
        assert arrangement.final_status_of(0) is None
        assert not arrangement.emitted()
        Convergence(pristine, arrangement.lake).verify(arrangement.inputs())


class TestRemovedAfterRegistration:
    def test_a_redelivered_arrival_of_a_registered_object_is_a_duplicate(self) -> None:
        reference, _ = settled_lake(CONTRACT, INVENTORY_SCHEMA, (INVENTORY_FIRST,))
        lake, settled_events = settled_lake(
            CONTRACT, INVENTORY_SCHEMA, (INVENTORY_FIRST,)
        )
        arrangement = Arrangement(
            lake,
            CONTRACT,
            settled_events,
            tuple(event.version for event in settled_events if event.version),
            len(lake.sink.published),
        )
        Deletion(arrangement)()

        outcomes, trace = deliver_again(arrangement)

        assert outcomes == (IngestOutcome.DUPLICATE,)
        assert trace == [PortCall.RECEIPTS_CLAIM, PortCall.OBJECTS_HEAD]
        assert arrangement.final_status_of(0) is ReceiptStatus.COMMITTED
        assert set(final_receipts(lake, (CONTRACT,))) == set(arrangement.versions)
        Convergence(reference, lake).verify(arrangement.inputs())
