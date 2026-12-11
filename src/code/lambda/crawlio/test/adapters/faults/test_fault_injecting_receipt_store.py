from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    FailurePoint,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.domain.events import Envelope
from crawlio.domain.identity import WriteEvidence
from crawlio.domain.state import Claim, ClaimStatus, Receipt, ReceiptStatus
from crawlio.ports.errors import TransientError
from crawlio.ports.receipt_store import ReceiptFenced, ReceiptStore

from ...contracts.receipt_store_contract import (
    DELIVERIES_OF_ONE_WRITE,
    EACH_DELIVERY_OF_ONE_WRITE,
    INVENTORY,
    LEASE,
    NEWER_EVIDENCE,
    NEWER_LAST_MODIFIED,
    NEWER_PAIR,
    NEWEST_EVIDENCE,
    NEWEST_PAIR,
    OLDER_SEQUENCER,
    OTHER_KEY_VERSION,
    RATES,
    STAGED_ENVELOPES,
    START,
    STORED_SEQUENCER,
    VERSION,
    ReceiptStoreContract,
    acquired_claim,
    claim_after_rewrite,
    complete_as_a_stale_redelivery,
    complete_rewritable,
    evidence_of,
    final_receipt_of,
    layout_violation_envelope,
    let_lease_expire,
    listed_versions,
    quarantine,
    receipt_with_evidence,
    rewritable_receipt,
    version_numbered,
)
from .call_scenarios import (
    CallScenario,
    WriteScenario,
    calls_of_port,
    crash_of,
    drained,
    named_after_call,
)

STAGED_LIMIT = len(STAGED_ENVELOPES)
NEW_VERSION = version_numbered(7)
REWRITABLE_VERSION = version_numbered(8)
QUARANTINED_VERSION = OTHER_KEY_VERSION
REWRITE_REPLAYS_AFTER_A_FAULT = [
    pytest.param(CrashTiming.BEFORE, True, id="before-it-ran-so-the-replay-rewrites"),
    pytest.param(
        CrashTiming.AFTER, False, id="after-it-ran-so-the-replay-finds-nothing"
    ),
]
COMPLETION_REPLAYS_AFTER_A_FAULT = [
    pytest.param(CrashTiming.BEFORE, False, id="before-it-ran-so-the-replay-completes"),
    pytest.param(
        CrashTiming.AFTER, True, id="after-it-ran-so-the-replay-meets-the-fence"
    ),
]


@dataclass(frozen=True, slots=True)
class ReceiptSetup:
    plan: CrashPlan
    clock: ManualClock
    inner: InMemoryReceiptStore
    receipt_store: ReceiptStore
    held_claim: Claim


def set_up(*points: CrashPoint | FailurePoint) -> ReceiptSetup:
    clock = ManualClock(START)
    inner = InMemoryReceiptStore(clock)
    held_claim = acquired_claim(inner, VERSION)
    quarantine(inner, QUARANTINED_VERSION)
    complete_rewritable(inner, REWRITABLE_VERSION, ReceiptStatus.IGNORED)
    plan = CrashPlan(*points)

    return ReceiptSetup(
        plan, clock, inner, FaultInjectingReceiptStore(inner, plan), held_claim
    )


def new_version_is_leased(setup: ReceiptSetup) -> bool:
    return setup.inner.claim(NEW_VERSION, LEASE).status is ClaimStatus.BUSY


def staged_envelopes_wait_for_the_next_claim(setup: ReceiptSetup) -> bool:
    let_lease_expire(setup.clock)

    return acquired_claim(setup.inner, VERSION).pending == STAGED_ENVELOPES


def held_version_is_committed(setup: ReceiptSetup) -> bool:
    committed = listed_versions(setup.inner, INVENTORY, ReceiptStatus.COMMITTED)

    return committed == [VERSION]


def held_lease_is_released(setup: ReceiptSetup) -> bool:
    return setup.inner.claim(VERSION, LEASE).status is ClaimStatus.ACQUIRED


def quarantined_version_is_reopened(setup: ReceiptSetup) -> bool:
    return listed_versions(setup.inner, INVENTORY, ReceiptStatus.QUARANTINED) == []


def rewritable_version_is_in_flight(setup: ReceiptSetup) -> bool:
    reported = setup.inner.receipts_for_object(REWRITABLE_VERSION.key)

    return reported.in_flight == (REWRITABLE_VERSION,)


def is_fenced_when_completing(
    receipt_store: ReceiptStore, claim: Claim, receipt: Receipt
) -> bool:
    try:
        receipt_store.complete(claim, receipt)
    except ReceiptFenced:
        return True

    return False


READS: list[CallScenario[ReceiptSetup]] = [
    CallScenario(
        PortCall.RECEIPTS_RECEIPTS_FOR_TABLE,
        lambda setup: setup.receipt_store.receipts_for_table(
            INVENTORY, ReceiptStatus.QUARANTINED
        ),
    ),
    CallScenario(
        PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT,
        lambda setup: setup.receipt_store.receipts_for_object(VERSION.key),
    ),
    CallScenario(
        PortCall.RECEIPTS_REOPENED_FOR_TABLE,
        lambda setup: setup.receipt_store.reopened_for_table(INVENTORY),
    ),
]
WRITES: list[WriteScenario[ReceiptSetup]] = [
    WriteScenario(
        PortCall.RECEIPTS_CLAIM,
        lambda setup: setup.receipt_store.claim(NEW_VERSION, LEASE),
        new_version_is_leased,
    ),
    WriteScenario(
        PortCall.RECEIPTS_STAGE,
        lambda setup: setup.receipt_store.stage(setup.held_claim, STAGED_ENVELOPES),
        staged_envelopes_wait_for_the_next_claim,
    ),
    WriteScenario(
        PortCall.RECEIPTS_COMPLETE,
        lambda setup: setup.receipt_store.complete(
            setup.held_claim,
            Receipt(VERSION, ReceiptStatus.COMMITTED, table=INVENTORY),
        ),
        held_version_is_committed,
    ),
    WriteScenario(
        PortCall.RECEIPTS_RELEASE,
        lambda setup: setup.receipt_store.release(setup.held_claim),
        held_lease_is_released,
    ),
    WriteScenario(
        PortCall.RECEIPTS_REOPEN,
        lambda setup: setup.receipt_store.reopen(QUARANTINED_VERSION),
        quarantined_version_is_reopened,
    ),
    WriteScenario(
        PortCall.RECEIPTS_REOPEN_REWRITTEN,
        lambda setup: setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        ),
        rewritable_version_is_in_flight,
    ),
]
SCENARIOS: list[CallScenario[ReceiptSetup]] = [*READS, *WRITES]
FENCES = {
    PortCall.RECEIPTS_COMPLETE: ReceiptFenced,
    PortCall.RECEIPTS_RELEASE: ReceiptFenced,
}
REPEATABLE_SCENARIOS = [
    scenario for scenario in SCENARIOS if scenario.call not in FENCES
]
FENCED_SCENARIOS = [scenario for scenario in SCENARIOS if scenario.call in FENCES]


class TestFaultInjectingReceiptStoreContract(ReceiptStoreContract):
    @pytest.fixture
    def receipt_store(self, clock: ManualClock) -> ReceiptStore:
        inner = InMemoryReceiptStore(clock, max_staged_envelopes=STAGED_LIMIT)

        return FaultInjectingReceiptStore(inner, CrashPlan())

    def envelopes_too_large_to_stage(self) -> tuple[Envelope, ...]:
        return tuple(
            layout_violation_envelope(number) for number in range(STAGED_LIMIT + 1)
        )


class TestFaultInjectingReceiptStoreCoverage:
    def test_has_a_scenario_for_each_receipt_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("receipts"))


class TestFaultInjectingReceiptStoreCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[ReceiptSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[ReceiptSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[ReceiptSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[ReceiptSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_however_much_of_its_result_is_consumed(
        self, scenario: CallScenario[ReceiptSetup]
    ) -> None:
        setup = set_up()

        drained(scenario.invoke(setup))

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", REPEATABLE_SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[ReceiptSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingReceiptStoreObjectReads:
    def test_reports_the_receipts_of_an_object_as_the_inner_store_does(self) -> None:
        setup = set_up()

        reported = setup.receipt_store.receipts_for_object(VERSION.key)

        assert reported == setup.inner.receipts_for_object(VERSION.key)
        assert reported.in_flight == (VERSION,)

    def test_a_read_failing_before_surfaces_the_error(self) -> None:
        error = TransientError("dynamodb.Query", "ThrottlingException")
        setup = set_up(
            FailurePoint(
                PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT, CrashTiming.BEFORE, error
            )
        )

        with pytest.raises(TransientError) as raised:
            setup.receipt_store.receipts_for_object(VERSION.key)

        assert raised.value is error


class TestFaultInjectingReceiptStoreReopenedReads:
    def test_reports_the_generations_reopened_for_a_table_as_the_inner_store_does(
        self,
    ) -> None:
        setup = set_up()
        setup.inner.reopen(QUARANTINED_VERSION)

        reopened = setup.receipt_store.reopened_for_table(INVENTORY)

        assert reopened == setup.inner.reopened_for_table(INVENTORY)
        assert reopened == (QUARANTINED_VERSION,)

    def test_asks_the_inner_store_about_the_table_it_was_given(self) -> None:
        setup = set_up()
        setup.inner.reopen(QUARANTINED_VERSION)

        reopened = setup.receipt_store.reopened_for_table(RATES)

        assert reopened == ()

    def test_a_read_failing_before_surfaces_the_error(self) -> None:
        error = TransientError("dynamodb.Query", "ThrottlingException")
        setup = set_up(
            FailurePoint(
                PortCall.RECEIPTS_REOPENED_FOR_TABLE, CrashTiming.BEFORE, error
            )
        )

        with pytest.raises(TransientError) as raised:
            setup.receipt_store.reopened_for_table(INVENTORY)

        assert raised.value is error

    def test_a_read_failing_after_surfaces_the_error_and_changes_nothing(self) -> None:
        error = TransientError("dynamodb.Query", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.RECEIPTS_REOPENED_FOR_TABLE, CrashTiming.AFTER, error)
        )
        setup.inner.reopen(QUARANTINED_VERSION)
        before = setup.inner.receipts_for_object(QUARANTINED_VERSION.key)

        with pytest.raises(TransientError) as raised:
            setup.receipt_store.reopened_for_table(INVENTORY)

        assert raised.value is error
        assert setup.inner.receipts_for_object(QUARANTINED_VERSION.key) == before
        assert setup.inner.reopened_for_table(INVENTORY) == (QUARANTINED_VERSION,)

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_a_read_crashing_changes_nothing(self, timing: CrashTiming) -> None:
        point = CrashPoint(PortCall.RECEIPTS_REOPENED_FOR_TABLE, timing)
        setup = set_up(point)
        setup.inner.reopen(QUARANTINED_VERSION)
        before = setup.inner.receipts_for_object(QUARANTINED_VERSION.key)

        with pytest.raises(SimulatedCrash) as crashed:
            setup.receipt_store.reopened_for_table(INVENTORY)

        assert crashed.value.point == point
        assert setup.inner.receipts_for_object(QUARANTINED_VERSION.key) == before
        assert setup.inner.reopened_for_table(INVENTORY) == (QUARANTINED_VERSION,)

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_a_read_replayed_after_crashing_reports_the_reopened_generations(
        self, timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_REOPENED_FOR_TABLE, timing))
        setup.inner.reopen(QUARANTINED_VERSION)
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.reopened_for_table(INVENTORY)

        replayed = setup.receipt_store.reopened_for_table(INVENTORY)

        assert replayed == (QUARANTINED_VERSION,)
        assert setup.plan.calls_to(PortCall.RECEIPTS_REOPENED_FOR_TABLE) == 2


class TestFaultInjectingReceiptStoreRewrites:
    def test_reports_whether_the_inner_store_rewrote_the_generation(self) -> None:
        setup = set_up()

        rewritten = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        )

        assert rewritten is True
        assert setup.inner.claim(REWRITABLE_VERSION, LEASE).write_ordinal == 1

    def test_asks_the_inner_store_about_the_evidence_it_was_given(self) -> None:
        setup = set_up()

        rewritten = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, WriteEvidence(OLDER_SEQUENCER)
        )

        assert rewritten is False
        assert setup.inner.claim(REWRITABLE_VERSION, LEASE).status is (
            ClaimStatus.FINALIZED
        )

    def test_asks_the_inner_store_about_the_version_it_was_given(self) -> None:
        setup = set_up()

        rewritten = setup.receipt_store.reopen_rewritten(NEW_VERSION, NEWER_EVIDENCE)

        assert rewritten is False
        assert setup.inner.claim(REWRITABLE_VERSION, LEASE).status is (
            ClaimStatus.FINALIZED
        )

    @pytest.mark.parametrize(
        ("timing", "replay_rewrites"), REWRITE_REPLAYS_AFTER_A_FAULT
    )
    def test_a_rewrite_replayed_after_crashing_rewrites_exactly_once(
        self, timing: CrashTiming, replay_rewrites: bool
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_REOPEN_REWRITTEN, timing))
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, NEWER_EVIDENCE)

        replayed = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        )

        assert replayed is replay_rewrites
        assert setup.inner.claim(REWRITABLE_VERSION, LEASE).write_ordinal == 1
        assert setup.plan.calls_to(PortCall.RECEIPTS_REOPEN_REWRITTEN) == 2

    @pytest.mark.parametrize(
        ("timing", "replay_rewrites"), REWRITE_REPLAYS_AFTER_A_FAULT
    )
    def test_a_rewrite_replayed_after_failing_rewrites_exactly_once(
        self, timing: CrashTiming, replay_rewrites: bool
    ) -> None:
        error = TransientError("dynamodb.UpdateItem", "ThrottlingException")
        setup = set_up(FailurePoint(PortCall.RECEIPTS_REOPEN_REWRITTEN, timing, error))
        with pytest.raises(TransientError) as raised:
            setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, NEWER_EVIDENCE)

        replayed = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        )

        assert raised.value is error
        assert replayed is replay_rewrites
        assert setup.inner.claim(REWRITABLE_VERSION, LEASE).write_ordinal == 1

    @pytest.mark.parametrize(
        ("timing", "retry_rewrites"), REWRITE_REPLAYS_AFTER_A_FAULT
    )
    def test_a_rewrite_replayed_after_crashing_and_a_stale_completion_rewrites_at_most_once(
        self, timing: CrashTiming, retry_rewrites: bool
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_REOPEN_REWRITTEN, timing))
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, NEWER_EVIDENCE)
        retried = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        )
        complete_as_a_stale_redelivery(setup.receipt_store, REWRITABLE_VERSION)

        replayed = setup.receipt_store.reopen_rewritten(
            REWRITABLE_VERSION, NEWER_EVIDENCE
        )

        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert retried is retry_rewrites
        assert replayed is False
        assert final.write_ordinal == 1
        assert evidence_of(final) == NEWER_PAIR

    @pytest.mark.parametrize(
        ("timing", "replay_is_fenced"), COMPLETION_REPLAYS_AFTER_A_FAULT
    )
    def test_a_stale_completion_replayed_after_crashing_records_the_newest_evidence_once(
        self, timing: CrashTiming, replay_is_fenced: bool
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_COMPLETE, timing))
        holder = claim_after_rewrite(setup.inner, REWRITABLE_VERSION)
        stale = rewritable_receipt(REWRITABLE_VERSION)
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.complete(holder, stale)

        fenced = is_fenced_when_completing(setup.receipt_store, holder, stale)

        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert fenced is replay_is_fenced
        assert evidence_of(final) == NEWER_PAIR
        assert final.write_ordinal == 1
        assert setup.inner.reopen_rewritten(REWRITABLE_VERSION, NEWER_EVIDENCE) is False
        assert setup.plan.calls_to(PortCall.RECEIPTS_COMPLETE) == 2

    @pytest.mark.parametrize(
        ("timing", "retry_rewrites"), REWRITE_REPLAYS_AFTER_A_FAULT
    )
    @pytest.mark.parametrize("rewritten_by", EACH_DELIVERY_OF_ONE_WRITE)
    def test_a_rewrite_replayed_after_crashing_is_not_repeated_by_any_delivery_of_the_same_write(
        self, timing: CrashTiming, retry_rewrites: bool, rewritten_by: WriteEvidence
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_REOPEN_REWRITTEN, timing))
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, rewritten_by)
        retried = setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, rewritten_by)
        complete_as_a_stale_redelivery(setup.receipt_store, REWRITABLE_VERSION)

        replayed = [
            setup.receipt_store.reopen_rewritten(REWRITABLE_VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]

        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert retried is retry_rewrites
        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert final.write_ordinal == 1
        assert evidence_of(final) == (
            rewritten_by.sequencer,
            rewritten_by.last_modified,
        )

    @pytest.mark.parametrize(
        ("timing", "replay_is_fenced"), COMPLETION_REPLAYS_AFTER_A_FAULT
    )
    @pytest.mark.parametrize("rewritten_by", EACH_DELIVERY_OF_ONE_WRITE)
    def test_a_stale_completion_replayed_after_crashing_keeps_the_evidence_of_any_delivery_of_the_rewriting_write(
        self, timing: CrashTiming, replay_is_fenced: bool, rewritten_by: WriteEvidence
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_COMPLETE, timing))
        holder = claim_after_rewrite(setup.inner, REWRITABLE_VERSION, rewritten_by)
        stale = rewritable_receipt(REWRITABLE_VERSION)
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.complete(holder, stale)

        fenced = is_fenced_when_completing(setup.receipt_store, holder, stale)

        replayed = [
            setup.inner.reopen_rewritten(REWRITABLE_VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]
        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert fenced is replay_is_fenced
        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert final.write_ordinal == 1
        assert evidence_of(final) == (
            rewritten_by.sequencer,
            rewritten_by.last_modified,
        )

    @pytest.mark.parametrize(
        ("timing", "replay_is_fenced"), COMPLETION_REPLAYS_AFTER_A_FAULT
    )
    def test_a_completion_with_newer_evidence_replayed_after_crashing_records_it_once(
        self, timing: CrashTiming, replay_is_fenced: bool
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_COMPLETE, timing))
        holder = claim_after_rewrite(setup.inner, REWRITABLE_VERSION)
        newer = receipt_with_evidence(*NEWEST_PAIR, version=REWRITABLE_VERSION)
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.complete(holder, newer)

        fenced = is_fenced_when_completing(setup.receipt_store, holder, newer)

        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert fenced is replay_is_fenced
        assert evidence_of(final) == NEWEST_PAIR
        assert final.write_ordinal == 1
        assert (
            setup.inner.reopen_rewritten(REWRITABLE_VERSION, NEWEST_EVIDENCE) is False
        )

    @pytest.mark.parametrize(
        ("timing", "replay_is_fenced"), COMPLETION_REPLAYS_AFTER_A_FAULT
    )
    def test_a_completion_with_the_first_sequencer_replayed_after_crashing_never_gives_a_last_modified_only_rewrite_a_sequencer(
        self, timing: CrashTiming, replay_is_fenced: bool
    ) -> None:
        setup = set_up(CrashPoint(PortCall.RECEIPTS_COMPLETE, timing))
        holder = claim_after_rewrite(
            setup.inner,
            REWRITABLE_VERSION,
            WriteEvidence(last_modified=NEWER_LAST_MODIFIED),
        )
        completed = receipt_with_evidence(
            STORED_SEQUENCER, NEWER_LAST_MODIFIED, version=REWRITABLE_VERSION
        )
        with pytest.raises(SimulatedCrash):
            setup.receipt_store.complete(holder, completed)

        fenced = is_fenced_when_completing(setup.receipt_store, holder, completed)

        replayed = [
            setup.inner.reopen_rewritten(REWRITABLE_VERSION, delivery)
            for delivery in DELIVERIES_OF_ONE_WRITE
        ]
        final = final_receipt_of(setup.inner.claim(REWRITABLE_VERSION, LEASE))
        assert fenced is replay_is_fenced
        assert replayed == [False] * len(DELIVERIES_OF_ONE_WRITE)
        assert final.write_ordinal == 1
        assert evidence_of(final) == (None, NEWER_LAST_MODIFIED)


class TestFaultInjectingReceiptStoreFailures:
    def test_a_write_failing_after_surfaces_the_error_and_has_taken_effect(
        self,
    ) -> None:
        error = TransientError("glue.UpdateTable", "ThrottlingException")
        setup = set_up(FailurePoint(PortCall.RECEIPTS_CLAIM, CrashTiming.AFTER, error))

        with pytest.raises(TransientError) as raised:
            setup.receipt_store.claim(NEW_VERSION, LEASE)

        assert raised.value is error
        assert new_version_is_leased(setup)

    def test_a_write_failing_before_surfaces_the_error_and_leaves_no_effect(
        self,
    ) -> None:
        error = TransientError("glue.UpdateTable", "ThrottlingException")
        setup = set_up(FailurePoint(PortCall.RECEIPTS_CLAIM, CrashTiming.BEFORE, error))

        with pytest.raises(TransientError) as raised:
            setup.receipt_store.claim(NEW_VERSION, LEASE)

        assert raised.value is error
        assert not new_version_is_leased(setup)


class TestFaultInjectingReceiptStoreReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", REPEATABLE_SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_store_succeeds(
        self, scenario: CallScenario[ReceiptSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[ReceiptSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", FENCED_SCENARIOS, ids=named_after_call)
    def test_a_write_replayed_after_a_lost_response_meets_the_receipt_fence(
        self, scenario: CallScenario[ReceiptSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))
        crash_of(scenario, setup)

        with pytest.raises(FENCES[scenario.call]):
            scenario.invoke(setup)
