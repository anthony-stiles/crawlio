from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.ports.event_sink import EventSink

from ...contracts.event_sink_contract import (
    EventSinkContract,
    ids_of,
    stray_object_envelopes,
)
from .call_scenarios import (
    WriteScenario,
    calls_of_port,
    crash_of,
    named_after_call,
)

ENVELOPES = stray_object_envelopes(3)
SINK_NAME = "audit"


@dataclass(frozen=True, slots=True)
class SinkSetup:
    plan: CrashPlan
    inner: RecordingSink
    event_sink: EventSink


def set_up(*points: CrashPoint) -> SinkSetup:
    inner = RecordingSink(SINK_NAME)
    plan = CrashPlan(*points)

    return SinkSetup(plan, inner, FaultInjectingEventSink(inner, plan))


def envelopes_are_delivered(setup: SinkSetup) -> bool:
    return ids_of(setup.inner.published) == ids_of(ENVELOPES)


WRITES: list[WriteScenario[SinkSetup]] = [
    WriteScenario(
        PortCall.SINK_PUBLISH,
        lambda setup: setup.event_sink.publish(ENVELOPES),
        envelopes_are_delivered,
    ),
]


class TestFaultInjectingEventSinkContract(EventSinkContract):
    def setup_method(self) -> None:
        self.inner = RecordingSink()

    @pytest.fixture
    def event_sink(self) -> EventSink:
        return FaultInjectingEventSink(self.inner, CrashPlan())

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        return ids_of(self.inner.published)


class TestFaultInjectingEventSinkCoverage:
    def test_has_a_scenario_for_each_sink_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in WRITES)

        assert scenario_calls == sorted(calls_of_port("sink"))


class TestFaultInjectingEventSinkCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: WriteScenario[SinkSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[SinkSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[SinkSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[SinkSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_counts_each_call_once_under_its_own_name(
        self, scenario: WriteScenario[SinkSetup]
    ) -> None:
        setup = set_up()

        scenario.invoke(setup)

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: WriteScenario[SinkSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingEventSinkReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_sink_succeeds(
        self, scenario: WriteScenario[SinkSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[SinkSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)

    def test_a_write_replayed_after_a_lost_response_delivers_the_envelopes_twice(
        self,
    ) -> None:
        setup = set_up(CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.AFTER))
        crash_of(WRITES[0], setup)

        setup.event_sink.publish(ENVELOPES)

        assert ids_of(setup.inner.published) == ids_of(ENVELOPES) * 2


class TestFaultInjectingEventSinkPassThrough:
    def test_reports_the_name_of_the_sink_it_decorates(self) -> None:
        setup = set_up()

        assert setup.event_sink.name == SINK_NAME

    def test_reading_the_name_is_not_a_counted_call_nor_a_crash_opportunity(
        self,
    ) -> None:
        setup = set_up(*CrashPoint.around([PortCall.SINK_PUBLISH]))

        reported_name = setup.event_sink.name

        assert reported_name == SINK_NAME
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 0
        assert setup.plan.fired == ()

    def test_returns_the_publish_result_of_the_inner_sink_unchanged(self) -> None:
        inner = FailingSink.failing_all()
        event_sink = FaultInjectingEventSink(inner, CrashPlan())

        result = event_sink.publish(ENVELOPES)

        assert result.failed_ids == frozenset(ids_of(ENVELOPES))
        assert inner.published == ()
