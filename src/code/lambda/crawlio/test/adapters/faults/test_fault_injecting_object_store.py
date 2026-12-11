from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    FailurePoint,
    PortCall,
)
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.object_store import (
    InMemoryObjectStore,
    sha256_checksum_of,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.ports.byte_source import ObjectRemoved
from crawlio.ports.errors import TransientError
from crawlio.ports.object_store import ObjectStore

from ...contracts.object_store_contract import (
    CONTENT,
    INVENTORY,
    NOVEMBER_2026_KEY,
    OCTOBER_2026_KEY,
    WHOLE_BUCKET,
    ObjectStoreContract,
    listed_object_uris,
    listed_version,
)
from .call_scenarios import (
    CallScenario,
    calls_of_port,
    crash_of,
    drained,
    named_after_call,
)

START = datetime(2026, 3, 14, 9, 26, 53, tzinfo=UTC)
ONE_SECOND = timedelta(seconds=1)


@dataclass(frozen=True, slots=True)
class ObjectStoreSetup:
    plan: CrashPlan
    inner: InMemoryObjectStore
    object_store: ObjectStore
    version: ObjectVersion


def set_up(*points: CrashPoint | FailurePoint) -> ObjectStoreSetup:
    inner = InMemoryObjectStore()
    inner.put(OCTOBER_2026_KEY, CONTENT)
    plan = CrashPlan(*points)

    return ObjectStoreSetup(
        plan,
        inner,
        FaultInjectingObjectStore(inner, plan),
        listed_version(inner, OCTOBER_2026_KEY),
    )


SCENARIOS: list[CallScenario[ObjectStoreSetup]] = [
    CallScenario(
        PortCall.OBJECTS_OPEN,
        lambda setup: setup.object_store.open(setup.version),
    ),
    CallScenario(
        PortCall.OBJECTS_HEAD,
        lambda setup: setup.object_store.head(setup.version),
    ),
    CallScenario(
        PortCall.OBJECTS_LIST_PREFIXES,
        lambda setup: setup.object_store.list_prefixes(INVENTORY),
    ),
    CallScenario(
        PortCall.OBJECTS_LIST_OBJECTS,
        lambda setup: setup.object_store.list_objects(INVENTORY),
    ),
]
LISTING_CALLS = {PortCall.OBJECTS_LIST_PREFIXES, PortCall.OBJECTS_LIST_OBJECTS}
LISTINGS = [scenario for scenario in SCENARIOS if scenario.call in LISTING_CALLS]


class TestFaultInjectingObjectStoreContract(ObjectStoreContract):
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.stores: list[tuple[ObjectStore, InMemoryObjectStore]] = []

    def decorated(self, inner: InMemoryObjectStore) -> ObjectStore:
        object_store = FaultInjectingObjectStore(inner, CrashPlan())
        self.stores.append((object_store, inner))

        return object_store

    def inner_of(self, object_store: ObjectStore) -> InMemoryObjectStore:
        return next(
            inner for decorated, inner in self.stores if decorated is object_store
        )

    @pytest.fixture
    def object_store(self) -> ObjectStore:
        return self.decorated(InMemoryObjectStore(clock=self.clock))

    @pytest.fixture
    def versioned_object_store(self) -> ObjectStore:
        return self.decorated(InMemoryObjectStore(versioned=True, clock=self.clock))

    def let_a_second_pass(self) -> None:
        self.clock.advance(ONE_SECOND)

    def put_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        self.inner_of(object_store).put(key, data)

    def put_object_with_sha256(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        self.inner_of(object_store).put(key, data, checksum=sha256_checksum_of(data))

    def delete_object(self, object_store: ObjectStore, key: ObjectKey) -> None:
        self.inner_of(object_store).delete(key)

    def delete_object_version(
        self, object_store: ObjectStore, key: ObjectKey, version_id: str
    ) -> None:
        self.inner_of(object_store).delete_version(key, version_id)


class TestFaultInjectingObjectStoreRemovals:
    def test_head_of_a_removed_object_raises_the_removal_unchanged(self) -> None:
        setup = set_up()
        setup.inner.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            setup.object_store.head(setup.version)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == setup.version.generation
        assert setup.plan.calls_to(PortCall.OBJECTS_HEAD) == 1

    def test_a_removal_is_raised_before_a_crash_armed_after_the_call_can_fire(
        self,
    ) -> None:
        point = CrashPoint(PortCall.OBJECTS_HEAD, CrashTiming.AFTER)
        setup = set_up(point)
        setup.inner.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved):
            setup.object_store.head(setup.version)

        assert setup.plan.fired == ()
        assert setup.plan.pending == (point,)

    def test_a_source_opened_before_a_removal_raises_the_removal_unchanged(
        self,
    ) -> None:
        setup = set_up()
        source = setup.object_store.open(setup.version)
        setup.inner.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            source.read_range(0, 4)

        assert raised.value.expected_generation == setup.version.generation


class TestFaultInjectingObjectStoreCoverage:
    def test_has_a_scenario_for_each_object_store_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("objects"))

    def test_has_no_write_call(self) -> None:
        assert not any(call.is_write for call in calls_of_port("objects"))


class TestFaultInjectingObjectStoreCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[ObjectStoreSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_crashed_read_leaves_the_stored_objects_untouched(
        self, scenario: CallScenario[ObjectStoreSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))

        crash_of(scenario, setup)

        assert listed_object_uris(setup.inner, WHOLE_BUCKET) == [OCTOBER_2026_KEY.uri]

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_however_much_of_its_result_is_consumed(
        self, scenario: CallScenario[ObjectStoreSetup]
    ) -> None:
        setup = set_up()

        drained(scenario.invoke(setup))

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[ObjectStoreSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_point_on_one_call_leaves_the_other_calls_alone(
        self, scenario: CallScenario[ObjectStoreSetup]
    ) -> None:
        other_calls = [other for other in SCENARIOS if other.call != scenario.call]
        setup = set_up(*CrashPoint.around([scenario.call]))

        for other in other_calls:
            other.invoke(setup)

        assert setup.plan.fired == ()
        assert setup.plan.calls_to(scenario.call) == 0


class TestFaultInjectingObjectStoreFailures:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", LISTINGS, ids=named_after_call)
    def test_a_listing_failing_raises_from_the_call_before_any_iteration(
        self, scenario: CallScenario[ObjectStoreSetup], timing: CrashTiming
    ) -> None:
        error = TransientError("s3.ListObjectsV2", "SlowDown")
        point = FailurePoint(scenario.call, timing, error)
        setup = set_up(point)

        with pytest.raises(TransientError) as raised:
            scenario.invoke(setup)

        assert raised.value is error
        assert setup.plan.fired == (point,)
        assert setup.plan.calls_to(scenario.call) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_a_listing_replayed_after_a_failure_yields_every_object(
        self, timing: CrashTiming
    ) -> None:
        error = TransientError("s3.ListObjectsV2", "SlowDown")
        setup = set_up(FailurePoint(PortCall.OBJECTS_LIST_OBJECTS, timing, error))
        with pytest.raises(TransientError):
            setup.object_store.list_objects(INVENTORY)

        replayed = setup.object_store.list_objects(INVENTORY)

        assert [version.key.uri for version in replayed] == [OCTOBER_2026_KEY.uri]
        assert setup.plan.pending == ()


class TestFaultInjectingObjectStoreReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_store_succeeds(
        self, scenario: CallScenario[ObjectStoreSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_a_listing_replayed_after_a_crash_sees_objects_stored_in_between(
        self, timing: CrashTiming
    ) -> None:
        listing: CallScenario[ObjectStoreSetup] = CallScenario(
            PortCall.OBJECTS_LIST_OBJECTS,
            lambda setup: sorted(
                version.key.uri
                for version in setup.object_store.list_objects(INVENTORY)
            ),
        )
        setup = set_up(CrashPoint(listing.call, timing))
        crash_of(listing, setup)
        setup.inner.put(NOVEMBER_2026_KEY, CONTENT)

        replayed = listing.invoke(setup)

        assert replayed == [OCTOBER_2026_KEY.uri, NOVEMBER_2026_KEY.uri]
