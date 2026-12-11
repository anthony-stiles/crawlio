from collections.abc import Callable
from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.domain.catalog import CatalogError, CatalogTable, PartitionValues
from crawlio.domain.identity import TableRef
from crawlio.ports.catalog import Catalog, CatalogConflict

from ...contracts.catalog_contract import (
    FIRST_CHANGE_ID,
    INVENTORY,
    NOVEMBER,
    OCTOBER,
    RATES,
    SCHEMA_WITH_QUANTITY,
    CatalogContract,
    PartitionDescriptor,
    create_inventory,
    existing_table,
    listed_partitions,
    new_table,
    partition,
)
from .call_scenarios import (
    CallScenario,
    WriteScenario,
    calls_of_port,
    crash_of,
    drained,
    named_after_call,
)


@dataclass(frozen=True, slots=True)
class CatalogSetup:
    plan: CrashPlan
    inner: InMemoryCatalog
    catalog: Catalog
    table: CatalogTable


def set_up(*points: CrashPoint) -> CatalogSetup:
    inner = InMemoryCatalog()
    table = create_inventory(inner)
    inner.create_partitions(table, [partition(OCTOBER)])
    plan = CrashPlan(*points)

    return CatalogSetup(plan, inner, FaultInjectingCatalog(inner, plan), table)


def table_was_revised(setup: CatalogSetup) -> bool:
    return existing_table(setup.inner).version_id != setup.table.version_id


def table_is_stamped(ref: TableRef) -> Callable[[CatalogSetup], bool]:
    def is_stamped(setup: CatalogSetup) -> bool:
        table = setup.inner.get_table(ref)

        return table is not None and table.change_id == FIRST_CHANGE_ID

    return is_stamped


READS: list[CallScenario[CatalogSetup]] = [
    CallScenario(
        PortCall.CATALOG_GET_TABLE, lambda setup: setup.catalog.get_table(INVENTORY)
    ),
    CallScenario(
        PortCall.CATALOG_GET_PARTITIONS,
        lambda setup: setup.catalog.get_partitions(setup.table, [OCTOBER]),
    ),
    CallScenario(
        PortCall.CATALOG_LIST_PARTITIONS,
        lambda setup: setup.catalog.list_partitions(setup.table),
    ),
]
WRITES: list[WriteScenario[CatalogSetup]] = [
    WriteScenario(
        PortCall.CATALOG_CREATE_TABLE,
        lambda setup: setup.catalog.create_table(new_table(RATES)),
        lambda setup: setup.inner.get_table(RATES) is not None,
    ),
    WriteScenario(
        PortCall.CATALOG_UPDATE_SCHEMA,
        lambda setup: setup.catalog.update_schema(setup.table, SCHEMA_WITH_QUANTITY),
        table_was_revised,
    ),
    WriteScenario(
        PortCall.CATALOG_RESTORE,
        lambda setup: setup.catalog.restore(setup.table, setup.table.snapshot),
        table_was_revised,
    ),
    WriteScenario(
        PortCall.CATALOG_CREATE_PARTITIONS,
        lambda setup: setup.catalog.create_partitions(
            setup.table, [partition(NOVEMBER)]
        ),
        lambda setup: (
            partition(NOVEMBER) in listed_partitions(setup.inner, setup.table)
        ),
    ),
    WriteScenario(
        PortCall.CATALOG_DELETE_PARTITIONS,
        lambda setup: setup.catalog.delete_partitions(setup.table, [OCTOBER]),
        lambda setup: (
            partition(OCTOBER) not in listed_partitions(setup.inner, setup.table)
        ),
    ),
]
SCENARIOS: list[CallScenario[CatalogSetup]] = [*READS, *WRITES]
STAMPED_WRITES: list[WriteScenario[CatalogSetup]] = [
    WriteScenario(
        PortCall.CATALOG_CREATE_TABLE,
        lambda setup: setup.catalog.create_table(
            new_table(RATES), change_id=FIRST_CHANGE_ID
        ),
        table_is_stamped(RATES),
    ),
    WriteScenario(
        PortCall.CATALOG_UPDATE_SCHEMA,
        lambda setup: setup.catalog.update_schema(
            setup.table, SCHEMA_WITH_QUANTITY, change_id=FIRST_CHANGE_ID
        ),
        table_is_stamped(INVENTORY),
    ),
    WriteScenario(
        PortCall.CATALOG_RESTORE,
        lambda setup: setup.catalog.restore(
            setup.table, setup.table.snapshot, change_id=FIRST_CHANGE_ID
        ),
        table_is_stamped(INVENTORY),
    ),
]
BLANK_CHANGE_ID = " "
REFUSED_STAMPED_WRITES: list[CallScenario[CatalogSetup]] = [
    CallScenario(
        PortCall.CATALOG_CREATE_TABLE,
        lambda setup: setup.catalog.create_table(
            new_table(RATES), change_id=BLANK_CHANGE_ID
        ),
    ),
    CallScenario(
        PortCall.CATALOG_UPDATE_SCHEMA,
        lambda setup: setup.catalog.update_schema(
            setup.table, SCHEMA_WITH_QUANTITY, change_id=BLANK_CHANGE_ID
        ),
    ),
    CallScenario(
        PortCall.CATALOG_RESTORE,
        lambda setup: setup.catalog.restore(
            setup.table, setup.table.snapshot, change_id=BLANK_CHANGE_ID
        ),
    ),
]
FENCES = {
    PortCall.CATALOG_CREATE_TABLE: CatalogConflict,
    PortCall.CATALOG_UPDATE_SCHEMA: CatalogConflict,
    PortCall.CATALOG_RESTORE: CatalogConflict,
}
REPEATABLE_SCENARIOS = [
    scenario for scenario in SCENARIOS if scenario.call not in FENCES
]
FENCED_SCENARIOS = [scenario for scenario in SCENARIOS if scenario.call in FENCES]


class TestFaultInjectingCatalogContract(CatalogContract):
    def setup_method(self) -> None:
        self.inner = InMemoryCatalog()

    @pytest.fixture
    def catalog(self) -> Catalog:
        return FaultInjectingCatalog(self.inner, CrashPlan())

    def stored_partition_descriptor(
        self, catalog: Catalog, ref: TableRef, values: PartitionValues
    ) -> PartitionDescriptor:
        stored = self.inner.partition_descriptor(ref, values)

        return PartitionDescriptor(
            stored.schema, stored.storage_format, stored.location
        )

    def arrange_partition_write_failure(
        self, catalog: Catalog, values: PartitionValues
    ) -> None:
        self.inner.fail_next_partition_write(values)


class TestFaultInjectingCatalogCoverage:
    def test_has_a_scenario_for_each_catalog_call_exactly_once(self) -> None:
        scenario_calls = sorted(scenario.call for scenario in SCENARIOS)

        assert scenario_calls == sorted(calls_of_port("catalog"))


class TestFaultInjectingCatalogCrashes:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_crashes_at_the_armed_point(
        self, scenario: CallScenario[CatalogSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_takes_effect_only_when_it_runs(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_before_leaves_no_effect(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_crashing_after_has_taken_effect(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=named_after_call)
    def test_counts_each_call_once_however_much_of_its_result_is_consumed(
        self, scenario: CallScenario[CatalogSetup]
    ) -> None:
        setup = set_up()

        drained(scenario.invoke(setup))

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", REPEATABLE_SCENARIOS, ids=named_after_call)
    def test_crashes_on_the_nth_call_only(
        self, scenario: CallScenario[CatalogSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing, occurrence=2)
        setup = set_up(point)
        scenario.invoke(setup)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)


class TestFaultInjectingCatalogReplay:
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", REPEATABLE_SCENARIOS, ids=named_after_call)
    def test_a_crashed_call_replayed_through_the_same_catalog_succeeds(
        self, scenario: CallScenario[CatalogSetup], timing: CrashTiming
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, timing))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert setup.plan.pending == ()

    @pytest.mark.parametrize("scenario", WRITES, ids=named_after_call)
    def test_a_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", FENCED_SCENARIOS, ids=named_after_call)
    def test_a_write_replayed_after_a_lost_response_meets_the_catalog_fence(
        self, scenario: CallScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))
        crash_of(scenario, setup)

        with pytest.raises(FENCES[scenario.call]):
            scenario.invoke(setup)


class TestFaultInjectingCatalogStampedWrites:
    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_passes_the_change_id_through_to_the_wrapped_catalog(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        untouched = set_up()
        performed = set_up()

        scenario.invoke(performed)

        assert not scenario.effect_is_visible(untouched)
        assert scenario.effect_is_visible(performed)

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_crashes_a_stamped_write_at_the_armed_point(
        self, scenario: WriteScenario[CatalogSetup], timing: CrashTiming
    ) -> None:
        point = CrashPoint(scenario.call, timing)
        setup = set_up(point)

        crash = crash_of(scenario, setup)

        assert crash.point == point
        assert setup.plan.fired == (point,)

    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_a_stamped_write_crashing_before_leaves_no_stamp(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))

        crash_of(scenario, setup)

        assert not scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_a_stamped_write_crashing_after_has_left_its_stamp(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))

        crash_of(scenario, setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_counts_a_stamped_write_once(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up()

        scenario.invoke(setup)

        assert setup.plan.calls_to(scenario.call) == 1
        assert sum(setup.plan.calls_to(call) for call in PortCall) == 1

    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_a_stamped_write_replayed_after_a_lost_response_meets_the_fence(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.AFTER))
        crash_of(scenario, setup)

        with pytest.raises(FENCES[scenario.call]):
            scenario.invoke(setup)

    @pytest.mark.parametrize("scenario", STAMPED_WRITES, ids=named_after_call)
    def test_a_stamped_write_replayed_after_crashing_before_it_ran_takes_effect(
        self, scenario: WriteScenario[CatalogSetup]
    ) -> None:
        setup = set_up(CrashPoint(scenario.call, CrashTiming.BEFORE))
        crash_of(scenario, setup)

        scenario.invoke(setup)

        assert scenario.effect_is_visible(setup)

    @pytest.mark.parametrize("scenario", REFUSED_STAMPED_WRITES, ids=named_after_call)
    def test_a_refused_stamped_write_is_not_taken_for_a_completed_one(
        self, scenario: CallScenario[CatalogSetup]
    ) -> None:
        point = CrashPoint(scenario.call, CrashTiming.AFTER)
        setup = set_up(point)

        with pytest.raises(CatalogError):
            scenario.invoke(setup)

        assert setup.plan.fired == ()
        assert setup.plan.pending == (point,)
