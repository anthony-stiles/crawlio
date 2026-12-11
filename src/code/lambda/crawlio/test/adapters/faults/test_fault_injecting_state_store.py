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
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeStatus, PartitionStatus, StateError
from crawlio.ports.errors import TransientError
from crawlio.ports.state_store import StateStore

from ...contracts.state_store_contract import (
    INVENTORY,
    MOMENT,
    NOVEMBER,
    OCTOBER,
    OTHER_PROVENANCE,
    PROVENANCE,
    SAMPLE_OBJECT,
    SCHEMA,
    SCHEMA_WITH_QUANTITY,
    RememberedSchema,
    StateStoreContract,
    change_record,
    change_stamped,
    minutes_after,
    registered_partition,
    run_record,
)
from .call_scenarios import (
    CallScenario,
    WriteScenario,
    calls_of_port,
    crash_of,
    drained,
    named_after_call,
)

STORED_CHANGE_ID = "change-1"
NEW_CHANGE_ID = "change-2"
STORED_RUN_ID = (
    "arn:aws:states:us-east-1:123456789012:execution:example-reconcile:stored"
)
NEW_RUN_ID = "arn:aws:states:us-east-1:123456789012:execution:example-reconcile:new"


@dataclass(frozen=True, slots=True)
class StateSetup:
    plan: CrashPlan
    inner: InMemoryStateStore
    state_store: StateStore


def set_up(*points: CrashPoint | FailurePoint) -> StateSetup:
    inner = InMemoryStateStore()
    inner.record_change(change_record(STORED_CHANGE_ID))
    inner.save_partition(registered_partition(OCTOBER))
    inner.record_run(run_record(STORED_RUN_ID))
    plan = CrashPlan(*points)

    return StateSetup(plan, inner, FaultInjectingStateStore(inner, plan))


READS: list[CallScenario[StateSetup]] = [
    CallScenario(
        PortCall.STATE_REMEMBERED_SCHEMA,
        lambda setup: setup.state_store.remembered_schema(
            INVENTORY, SCHEMA.fingerprint()
        ),
    ),
    CallScenario(
        PortCall.STATE_FIND_CHANGE,
        lambda setup: setup.state_store.find_change(INVENTORY, STORED_CHANGE_ID),
    ),
    CallScenario(
        PortCall.STATE_CHANGES, lambda setup: setup.state_store.changes(INVENTORY)
    ),
    CallScenario(
        PortCall.STATE_FIND_PARTITION,
        lambda setup: setup.state_store.find_partition(INVENTORY, OCTOBER),
    ),
    CallScenario(
        PortCall.STATE_PARTITIONS_WITH_STATUS,
        lambda setup: setup.state_store.partitions_with_status(
            INVENTORY, PartitionStatus.REGISTERED
        ),
    ),
    CallScenario(
        PortCall.STATE_FIND_RUN,
        lambda setup: setup.state_store.find_run(STORED_RUN_ID),
    ),
]
WRITES: list[WriteScenario[StateSetup]] = [
    WriteScenario(
        PortCall.STATE_REMEMBER_SCHEMA,
        lambda setup: setup.state_store.remember_schema(
            INVENTORY, SCHEMA_WITH_QUANTITY, SAMPLE_OBJECT, MOMENT
        ),
        lambda setup: (
            setup.inner.remembered_schema(INVENTORY, SCHEMA_WITH_QUANTITY.fingerprint())
            is not None
        ),
    ),
    WriteScenario(
        PortCall.STATE_RECORD_CHANGE,
        lambda setup: setup.state_store.record_change(change_record(NEW_CHANGE_ID)),
        lambda setup: setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is not None,
    ),
    WriteScenario(
        PortCall.STATE_ADD_CHANGE,
        lambda setup: setup.state_store.add_change(change_record(NEW_CHANGE_ID)),
        lambda setup: setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is not None,
    ),
    WriteScenario(
        PortCall.STATE_SAVE_PARTITION,
        lambda setup: setup.state_store.save_partition(registered_partition(NOVEMBER)),
        lambda setup: setup.inner.find_partition(INVENTORY, NOVEMBER) is not None,
    ),
    WriteScenario(
        PortCall.STATE_RECORD_RUN,
        lambda setup: setup.state_store.record_run(run_record(NEW_RUN_ID)),
        lambda setup: setup.inner.find_run(NEW_RUN_ID) is not None,
    ),
]
SCENARIOS: list[CallScenario[StateSetup]] = [*READS, *WRITES]


class TestFaultInjectingStateStoreContract(StateStoreContract):
    def setup_method(self) -> None:
        self.inner = InMemoryStateStore()

    @pytest.fixture
    def state_store(self) -> StateStore:
        return FaultInjectingStateStore(self.inner, CrashPlan())

    def remembered_schema_record(
        self, state_store: StateStore, ref: TableRef, fingerprint: str
    ) -> RememberedSchema | None:
        remembered = self.inner.remembered_schema_record(ref, fingerprint)
        if remembered is None:
            return None

        return RememberedSchema(remembered.schema, remembered.first_seen, remembered.at)


class TestFaultInjectingStateStoreCoverage:
    def test_has_a_scenario_for_each_state_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("state"))


class TestFaultInjectingStateStoreCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[StateSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[StateSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[StateSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[StateSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_however_much_of_its_result_is_consumed(
        self, scenario: CallScenario[StateSetup]
    ) -> None:
        setup = set_up()

        drained(scenario.invoke(setup))

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[StateSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingStateStoreFailures:
    def test_a_write_failing_after_surfaces_the_error_and_has_taken_effect(
        self,
    ) -> None:
        error = TransientError("glue.UpdateTable", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_RECORD_CHANGE, CrashTiming.AFTER, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.record_change(change_record(NEW_CHANGE_ID))

        assert raised.value is error
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is not None

    def test_a_write_failing_before_surfaces_the_error_and_leaves_no_effect(
        self,
    ) -> None:
        error = TransientError("glue.UpdateTable", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_RECORD_CHANGE, CrashTiming.BEFORE, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.record_change(change_record(NEW_CHANGE_ID))

        assert raised.value is error
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is None

    def test_an_add_failing_after_surfaces_the_error_and_has_taken_effect(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_ADD_CHANGE, CrashTiming.AFTER, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.add_change(change_record(NEW_CHANGE_ID))

        assert raised.value is error
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is not None

    def test_an_add_failing_before_surfaces_the_error_and_leaves_no_effect(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_ADD_CHANGE, CrashTiming.BEFORE, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.add_change(change_record(NEW_CHANGE_ID))

        assert raised.value is error
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is None


class TestFaultInjectingStateStoreRefusedRecord:
    def test_surfaces_the_refusal_of_the_inner_store_and_counts_the_call(self) -> None:
        setup = set_up()
        stored = setup.inner.find_change(INVENTORY, STORED_CHANGE_ID)

        with pytest.raises(StateError):
            setup.state_store.record_change(
                change_record(STORED_CHANGE_ID, created_at=minutes_after(5))
            )

        assert setup.plan.calls_to(PortCall.STATE_RECORD_CHANGE) == 1
        assert setup.inner.find_change(INVENTORY, STORED_CHANGE_ID) == stored

    def test_leaves_the_stored_provenance_and_base_stamp_unchanged(self) -> None:
        setup = set_up()
        stored = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        setup.inner.record_change(stored)

        with pytest.raises(StateError):
            setup.state_store.record_change(
                change_stamped(
                    OTHER_PROVENANCE,
                    "change-1",
                    "base-fingerprint-2",
                    ChangeStatus.APPLIED,
                    minutes_after(5),
                    NEW_CHANGE_ID,
                )
            )

        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == stored


class TestFaultInjectingStateStoreAddChange:
    def test_stores_the_provenance_and_base_stamp_of_the_added_change(self) -> None:
        setup = set_up()
        change = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )

        setup.state_store.add_change(change)

        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_an_add_of_a_stored_id_keeps_the_stored_provenance_and_base_stamp(
        self,
    ) -> None:
        setup = set_up()
        stored = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        setup.inner.record_change(stored)

        was_added = setup.state_store.add_change(
            change_stamped(
                OTHER_PROVENANCE,
                "change-1",
                "base-fingerprint-2",
                change_id=NEW_CHANGE_ID,
            )
        )

        assert was_added is False
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == stored

    def test_an_add_replayed_after_failing_before_stores_the_provenance_and_base_stamp(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_ADD_CHANGE, CrashTiming.BEFORE, error)
        )
        change = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        with pytest.raises(TransientError):
            setup.state_store.add_change(change)

        was_added = setup.state_store.add_change(change)

        assert was_added is True
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_an_add_replayed_after_crashing_after_keeps_the_provenance_and_base_stamp(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_ADD_CHANGE, CrashTiming.AFTER))
        change = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        with pytest.raises(SimulatedCrash):
            setup.state_store.add_change(change)

        was_added = setup.state_store.add_change(change)

        assert was_added is False
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_returns_true_when_the_inner_store_added_the_change(self) -> None:
        setup = set_up()

        was_added = setup.state_store.add_change(change_record(NEW_CHANGE_ID))

        assert was_added is True

    def test_returns_false_when_the_inner_store_already_had_the_change(self) -> None:
        setup = set_up()

        was_added = setup.state_store.add_change(change_record(STORED_CHANGE_ID))

        assert was_added is False

    def test_adding_the_same_change_twice_returns_true_then_false(self) -> None:
        setup = set_up()
        change = change_record(NEW_CHANGE_ID)

        results = [setup.state_store.add_change(change) for _ in range(2)]

        assert results == [True, False]

    def test_an_add_replayed_after_failing_before_reports_the_change_was_added(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_ADD_CHANGE, CrashTiming.BEFORE, error)
        )
        change = change_record(NEW_CHANGE_ID)
        with pytest.raises(TransientError):
            setup.state_store.add_change(change)

        was_added = setup.state_store.add_change(change)

        assert was_added is True
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_an_add_replayed_after_crashing_after_reports_the_change_was_already_added(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_ADD_CHANGE, CrashTiming.AFTER))
        change = change_record(NEW_CHANGE_ID)
        with pytest.raises(SimulatedCrash):
            setup.state_store.add_change(change)

        was_added = setup.state_store.add_change(change)

        assert was_added is False


class TestFaultInjectingStateStoreStampedRecord:
    def test_a_record_replayed_after_crashing_before_stores_the_provenance_and_base_stamp(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_RECORD_CHANGE, CrashTiming.BEFORE))
        change = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        with pytest.raises(SimulatedCrash):
            setup.state_store.record_change(change)
        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) is None

        setup.state_store.record_change(change)

        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_a_record_crashing_after_has_stored_the_provenance_and_base_stamp(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_RECORD_CHANGE, CrashTiming.AFTER))
        change = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )

        with pytest.raises(SimulatedCrash):
            setup.state_store.record_change(change)

        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == change

    def test_a_status_change_replayed_after_crashing_after_keeps_the_provenance_and_base_stamp(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_RECORD_CHANGE, CrashTiming.AFTER))
        applying = change_stamped(
            PROVENANCE, "change-0", "base-fingerprint-1", change_id=NEW_CHANGE_ID
        )
        applied = applying.with_status(ChangeStatus.APPLIED)
        with pytest.raises(SimulatedCrash):
            setup.state_store.record_change(applying)

        setup.state_store.record_change(applied)

        assert setup.inner.find_change(INVENTORY, NEW_CHANGE_ID) == applied
        assert list(setup.inner.changes(INVENTORY, ChangeStatus.APPLIED)) == [applied]
        assert list(setup.inner.changes(INVENTORY, ChangeStatus.APPLYING)) == []


class TestFaultInjectingStateStoreRecordRun:
    def test_a_run_failing_after_surfaces_the_error_and_has_been_recorded(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_RECORD_RUN, CrashTiming.AFTER, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.record_run(run_record(NEW_RUN_ID))

        assert raised.value is error
        assert setup.inner.find_run(NEW_RUN_ID) == run_record(NEW_RUN_ID)

    def test_a_run_failing_before_surfaces_the_error_and_leaves_it_unrecorded(
        self,
    ) -> None:
        error = TransientError("dynamodb.PutItem", "ThrottlingException")
        setup = set_up(
            FailurePoint(PortCall.STATE_RECORD_RUN, CrashTiming.BEFORE, error)
        )

        with pytest.raises(TransientError) as raised:
            setup.state_store.record_run(run_record(NEW_RUN_ID))

        assert raised.value is error
        assert setup.inner.find_run(NEW_RUN_ID) is None

    def test_a_run_recorded_again_after_crashing_after_is_found_unchanged(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.STATE_RECORD_RUN, CrashTiming.AFTER))
        run = run_record(NEW_RUN_ID)
        with pytest.raises(SimulatedCrash):
            setup.state_store.record_run(run)

        setup.state_store.record_run(run)

        assert setup.inner.find_run(NEW_RUN_ID) == run


class TestFaultInjectingStateStoreFindRun:
    def test_returns_the_run_the_inner_store_holds(self) -> None:
        setup = set_up()

        found = setup.state_store.find_run(STORED_RUN_ID)

        assert found == run_record(STORED_RUN_ID)
        assert found == setup.inner.find_run(STORED_RUN_ID)

    def test_returns_none_when_the_inner_store_holds_no_such_run(self) -> None:
        setup = set_up()

        found = setup.state_store.find_run(NEW_RUN_ID)

        assert found is None


class TestFaultInjectingStateStoreReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_store_succeeds(
        self, scenario: CallScenario[StateSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[StateSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)
