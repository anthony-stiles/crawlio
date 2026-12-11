from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.ports.archive import Archive, ArchivedObjectNotFound

from ...contracts.archive_contract import (
    ARCHIVE_LOCATION,
    FIRST_PAYLOAD,
    FLAT_NAME,
    FLAT_URI,
    SECOND_PAYLOAD,
    SNAPSHOT_NAME,
    SNAPSHOT_URI,
    ArchiveContract,
)
from .call_scenarios import (
    CallScenario,
    WriteScenario,
    calls_of_port,
    crash_of,
    named_after_call,
)


@dataclass(frozen=True, slots=True)
class ArchiveSetup:
    plan: CrashPlan
    inner: InMemoryArchive
    archive: Archive


def set_up(*points: CrashPoint) -> ArchiveSetup:
    inner = InMemoryArchive(ARCHIVE_LOCATION)
    inner.put(SNAPSHOT_NAME, SECOND_PAYLOAD)
    plan = CrashPlan(*points)

    return ArchiveSetup(plan, inner, FaultInjectingArchive(inner, plan))


def flat_payload_is_archived(setup: ArchiveSetup) -> bool:
    try:
        return setup.inner.get(FLAT_URI) == FIRST_PAYLOAD
    except ArchivedObjectNotFound:
        return False


READS: list[CallScenario[ArchiveSetup]] = [
    CallScenario(PortCall.ARCHIVE_GET, lambda setup: setup.archive.get(SNAPSHOT_URI)),
]
WRITES: list[WriteScenario[ArchiveSetup]] = [
    WriteScenario(
        PortCall.ARCHIVE_PUT,
        lambda setup: setup.archive.put(FLAT_NAME, FIRST_PAYLOAD),
        flat_payload_is_archived,
    ),
]
SCENARIOS: list[CallScenario[ArchiveSetup]] = [*READS, *WRITES]


class TestFaultInjectingArchiveContract(ArchiveContract):
    @pytest.fixture
    def archive(self) -> Archive:
        return FaultInjectingArchive(InMemoryArchive(ARCHIVE_LOCATION), CrashPlan())


class TestFaultInjectingArchiveCoverage:
    def test_has_a_scenario_for_each_archive_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("archive"))


class TestFaultInjectingArchiveCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[ArchiveSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[ArchiveSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[ArchiveSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[ArchiveSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_under_its_own_name(
        self, scenario: CallScenario[ArchiveSetup]
    ) -> None:
        setup = set_up()

        scenario.invoke(setup)

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[ArchiveSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingArchiveReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_archive_succeeds(
        self, scenario: CallScenario[ArchiveSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[ArchiveSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)


class TestFaultInjectingArchiveResults:
    def test_a_get_returns_the_payload_the_inner_archive_holds(self) -> None:
        setup = set_up()

        payload = setup.archive.get(SNAPSHOT_URI)

        assert payload == SECOND_PAYLOAD

    def test_a_put_returns_the_uri_the_inner_archive_assigned(self) -> None:
        setup = set_up()

        uri = setup.archive.put(FLAT_NAME, FIRST_PAYLOAD)

        assert uri == FLAT_URI
