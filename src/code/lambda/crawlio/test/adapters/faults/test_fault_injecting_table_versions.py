from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.faults.table_versions import FaultInjectingTableVersions
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.table_versions import InMemoryTableVersions
from crawlio.domain.identity import TableRef
from crawlio.ports.table_versions import TableVersions

from ...contracts.table_versions_contract import (
    INVENTORY,
    TableVersionsContract,
    listed_version_ids,
)
from .call_scenarios import (
    CallScenario,
    WriteScenario,
    calls_of_port,
    crash_of,
    drained,
    named_after_call,
)

START = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
SNAPSHOT = '{"classification": "parquet"}'


@dataclass(frozen=True, slots=True)
class VersionsSetup:
    plan: CrashPlan
    inner: InMemoryTableVersions
    table_versions: TableVersions
    version_id: str


def set_up(*points: CrashPoint) -> VersionsSetup:
    inner = InMemoryTableVersions(ManualClock(START))
    version_id = inner.add(INVENTORY, SNAPSHOT).version_id
    plan = CrashPlan(*points)

    return VersionsSetup(
        plan, inner, FaultInjectingTableVersions(inner, plan), version_id
    )


def version_is_deleted(setup: VersionsSetup) -> bool:
    return setup.version_id not in listed_version_ids(setup.inner)


READS: list[CallScenario[VersionsSetup]] = [
    CallScenario(
        PortCall.TABLE_VERSIONS_LIST_VERSIONS,
        lambda setup: setup.table_versions.list_versions(INVENTORY),
    ),
]
WRITES: list[WriteScenario[VersionsSetup]] = [
    WriteScenario(
        PortCall.TABLE_VERSIONS_DELETE_VERSIONS,
        lambda setup: setup.table_versions.delete_versions(
            INVENTORY, [setup.version_id]
        ),
        version_is_deleted,
    ),
]
SCENARIOS: list[CallScenario[VersionsSetup]] = [*READS, *WRITES]


class TestFaultInjectingTableVersionsContract(TableVersionsContract):
    def setup_method(self) -> None:
        self.inner = InMemoryTableVersions(ManualClock(START))

    @pytest.fixture
    def table_versions(self) -> TableVersions:
        return FaultInjectingTableVersions(self.inner, CrashPlan())

    def add_version(self, table_versions: TableVersions, ref: TableRef) -> str:
        return self.inner.add(ref, SNAPSHOT).version_id


class TestFaultInjectingTableVersionsCoverage:
    def test_has_a_scenario_for_each_table_versions_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("table_versions"))


class TestFaultInjectingTableVersionsCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[VersionsSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[VersionsSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[VersionsSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[VersionsSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_however_much_of_its_result_is_consumed(
        self, scenario: CallScenario[VersionsSetup]
    ) -> None:
        setup = set_up()

        drained(scenario.invoke(setup))

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[VersionsSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingTableVersionsReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_decorator_succeeds(
        self, scenario: CallScenario[VersionsSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[VersionsSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)


class TestFaultInjectingTableVersionsListing:
    def test_a_listing_yields_the_versions_of_the_decorated_store(self) -> None:
        setup = set_up()

        listed = listed_version_ids(setup.table_versions)

        assert listed == {setup.version_id}

    def test_a_listing_counts_as_one_call_however_many_versions_it_yields(
        self,
    ) -> None:
        setup = set_up()
        setup.inner.add(INVENTORY, SNAPSHOT)

        listed_version_ids(setup.table_versions)

        assert setup.plan.calls_to(PortCall.TABLE_VERSIONS_LIST_VERSIONS) == 1
