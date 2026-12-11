import re
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from threading import Barrier

import pytest
from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.crash_plan import (
    WRITE_CALLS,
    CrashPlan,
    CrashPoint,
    CrashPointError,
    CrashTiming,
    FailurePoint,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.ports.byte_source import ObjectRemoved
from crawlio.ports.errors import OperatorActionRequired, TransientError

from ...contracts.archive_contract import ARCHIVE_LOCATION, FIRST_PAYLOAD, FLAT_NAME
from ...contracts.event_sink_contract import stray_object_envelopes

RESULT = "result"
SWALLOWED = "swallowed"
FAILED_OPERATION = "glue.UpdateTable"
FAILED_ERROR_CODE = "ThrottlingException"
ERROR_TYPES: list[type[Exception]] = [TransientError, OperatorActionRequired]
UNRELATED_ERRORS: list[Exception] = [
    ObjectRemoved("example-key", "generation-1"),
    ValueError("unrelated"),
    CrashPointError("unrelated"),
]
CATALOG_READ_CALL_VALUES = {
    "catalog.get_table",
    "catalog.get_partitions",
    "catalog.list_partitions",
}
CATALOG_WRITE_CALL_VALUES = {
    "catalog.create_table",
    "catalog.update_schema",
    "catalog.restore",
    "catalog.create_partitions",
    "catalog.delete_partitions",
}
STATE_READ_CALL_VALUES = {
    "state.remembered_schema",
    "state.find_change",
    "state.changes",
    "state.find_partition",
    "state.partitions_with_status",
    "state.find_run",
}
STATE_WRITE_CALL_VALUES = {
    "state.remember_schema",
    "state.record_change",
    "state.add_change",
    "state.save_partition",
    "state.record_run",
}
RECEIPT_READ_CALL_VALUES = {
    "receipts.receipts_for_table",
    "receipts.receipts_for_object",
    "receipts.reopened_for_table",
}
RECEIPT_WRITE_CALL_VALUES = {
    "receipts.claim",
    "receipts.stage",
    "receipts.complete",
    "receipts.release",
    "receipts.reopen",
    "receipts.reopen_rewritten",
}
SINK_WRITE_CALL_VALUES = {"sink.publish"}
ARCHIVE_READ_CALL_VALUES = {"archive.get"}
ARCHIVE_WRITE_CALL_VALUES = {"archive.put"}
TABLE_VERSIONS_READ_CALL_VALUES = {"table_versions.list_versions"}
TABLE_VERSIONS_WRITE_CALL_VALUES = {"table_versions.delete_versions"}
OBJECT_READ_CALL_VALUES = {
    "objects.open",
    "objects.head",
    "objects.list_prefixes",
    "objects.list_objects",
}
READ_CALL_VALUES = (
    CATALOG_READ_CALL_VALUES
    | STATE_READ_CALL_VALUES
    | RECEIPT_READ_CALL_VALUES
    | ARCHIVE_READ_CALL_VALUES
    | TABLE_VERSIONS_READ_CALL_VALUES
    | OBJECT_READ_CALL_VALUES
)
WRITE_CALL_VALUES = (
    CATALOG_WRITE_CALL_VALUES
    | STATE_WRITE_CALL_VALUES
    | RECEIPT_WRITE_CALL_VALUES
    | SINK_WRITE_CALL_VALUES
    | ARCHIVE_WRITE_CALL_VALUES
    | TABLE_VERSIONS_WRITE_CALL_VALUES
)
EVERY_CALL_VALUE = READ_CALL_VALUES | WRITE_CALL_VALUES
UPDATE = PortCall.CATALOG_UPDATE_SCHEMA
RECORD = PortCall.STATE_RECORD_CHANGE
PUBLISH = PortCall.SINK_PUBLISH
OCCURRENCES = [1, 2, 3]
CONCURRENT_CALLERS = 8
CONCURRENT_ROUNDS = 200
OCCURRENCES_OF_CONCURRENT_CALLERS = range(1, CONCURRENT_CALLERS + 1)
SWITCH_INTERVAL = 1e-6
MEETING_TIMEOUT_SECONDS = 5


class OperationFailed(Exception):
    pass


class CountingOperation:
    def __init__(self) -> None:
        self.invocations = 0

    def __call__(self) -> str:
        self.invocations += 1

        return RESULT


def failing_operation() -> str:
    raise OperationFailed


def named_after_type(error_type: type[Exception]) -> str:
    return error_type.__name__


def named_after_instance(error: Exception) -> str:
    return type(error).__name__


def error_of(error_type: type[Exception]) -> Exception:
    return error_type(FAILED_OPERATION, FAILED_ERROR_CODE)


def throttled() -> TransientError:
    return TransientError(FAILED_OPERATION, FAILED_ERROR_CODE)


def crash_point_of_occurrence(occurrence: object) -> CrashPoint:
    construct: Callable[..., CrashPoint] = CrashPoint

    return construct(UPDATE, CrashTiming.BEFORE, occurrence)


def failure_point_of_occurrence(occurrence: object) -> FailurePoint:
    construct: Callable[..., FailurePoint] = FailurePoint

    return construct(UPDATE, CrashTiming.BEFORE, throttled(), occurrence)


def every_occurrence(timing: CrashTiming) -> list[CrashPoint]:
    return [
        CrashPoint(UPDATE, timing, occurrence)
        for occurrence in OCCURRENCES_OF_CONCURRENT_CALLERS
    ]


def every_failing_occurrence(timing: CrashTiming) -> list[FailurePoint]:
    return [
        FailurePoint(UPDATE, timing, throttled(), occurrence)
        for occurrence in OCCURRENCES_OF_CONCURRENT_CALLERS
    ]


def alternating_crashes_and_failures(
    timing: CrashTiming,
) -> list[CrashPoint | FailurePoint]:
    return [
        FailurePoint(UPDATE, timing, throttled(), occurrence)
        if occurrence % 2
        else CrashPoint(UPDATE, timing, occurrence)
        for occurrence in OCCURRENCES_OF_CONCURRENT_CALLERS
    ]


def concurrent_crashes(executor: Executor, plan: CrashPlan) -> list[SimulatedCrash]:
    start = Barrier(CONCURRENT_CALLERS)

    def run_once_noting_the_crash() -> SimulatedCrash | None:
        start.wait()
        try:
            plan.run(UPDATE, CountingOperation())
        except SimulatedCrash as crash:
            return crash

        return None

    futures = [
        executor.submit(run_once_noting_the_crash) for _ in range(CONCURRENT_CALLERS)
    ]

    return [crash for future in futures if (crash := future.result()) is not None]


def concurrent_raised(
    executor: Executor, plan: CrashPlan
) -> list[SimulatedCrash | TransientError]:
    start = Barrier(CONCURRENT_CALLERS)

    def run_once_noting_what_was_raised() -> SimulatedCrash | TransientError | None:
        start.wait()
        try:
            plan.run(UPDATE, CountingOperation())
        except (SimulatedCrash, TransientError) as raised:
            return raised

        return None

    futures = [
        executor.submit(run_once_noting_what_was_raised)
        for _ in range(CONCURRENT_CALLERS)
    ]

    return [raised for future in futures if (raised := future.result()) is not None]


def failure_at(point: FailurePoint) -> Exception:
    plan = CrashPlan(point)
    for _ in range(point.occurrence - 1):
        plan.run(point.call, CountingOperation())

    with pytest.raises(type(point.error)) as raised:
        plan.run(point.call, CountingOperation())

    return raised.value


def crash_at(point: CrashPoint) -> SimulatedCrash:
    plan = CrashPlan(point)
    for _ in range(point.occurrence - 1):
        plan.run(point.call, CountingOperation())

    with pytest.raises(SimulatedCrash) as crashed:
        plan.run(point.call, CountingOperation())

    return crashed.value


def run_swallowing_exceptions(plan: CrashPlan, call: PortCall) -> str:
    try:
        return plan.run(call, CountingOperation())
    except Exception:
        return SWALLOWED


class TestPortCall:
    def test_names_exactly_the_methods_of_every_port(self) -> None:
        assert {call.value for call in PortCall} == EVERY_CALL_VALUE

    @pytest.mark.parametrize("value", sorted(EVERY_CALL_VALUE))
    def test_is_named_after_its_port_and_method_in_upper_snake_case(
        self, value: str
    ) -> None:
        assert PortCall(value).name == value.replace(".", "_").upper()

    def test_is_a_string_holding_its_value(self) -> None:
        assert UPDATE == "catalog.update_schema"
        assert str(UPDATE) == "catalog.update_schema"

    def test_is_looked_up_by_value(self) -> None:
        assert PortCall("sink.publish") is PUBLISH

    def test_writes_are_exactly_the_calls_that_mutate(self) -> None:
        writes = {call.value for call in PortCall if call.is_write}

        assert writes == WRITE_CALL_VALUES

    def test_reads_are_exactly_the_calls_that_do_not_mutate(self) -> None:
        reads = {call.value for call in PortCall if not call.is_write}

        assert reads == READ_CALL_VALUES

    def test_reading_the_receipts_of_an_object_is_not_a_write(self) -> None:
        call = PortCall.RECEIPTS_RECEIPTS_FOR_OBJECT

        assert call.value == "receipts.receipts_for_object"
        assert call not in WRITE_CALLS

    def test_reading_the_generations_reopened_for_a_table_is_not_a_write(self) -> None:
        call = PortCall.RECEIPTS_REOPENED_FOR_TABLE

        assert call.value == "receipts.reopened_for_table"
        assert call not in WRITE_CALLS


class TestCrashTiming:
    def test_is_either_before_or_after_the_call(self) -> None:
        assert {timing.value for timing in CrashTiming} == {"before", "after"}

    def test_is_a_string_holding_its_value(self) -> None:
        assert str(CrashTiming.BEFORE) == "before"
        assert str(CrashTiming.AFTER) == "after"


class TestCrashPoint:
    def test_defaults_to_the_first_occurrence(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER)

        assert point.occurrence == 1

    def test_keeps_its_call_timing_and_occurrence(self) -> None:
        point = CrashPoint(RECORD, CrashTiming.BEFORE, 4)

        assert (point.call, point.timing, point.occurrence) == (
            RECORD,
            CrashTiming.BEFORE,
            4,
        )

    @pytest.mark.parametrize("occurrence", [0, -1, -10])
    def test_rejects_an_occurrence_below_one(self, occurrence: int) -> None:
        with pytest.raises(ValueError):
            CrashPoint(UPDATE, CrashTiming.BEFORE, occurrence)

    def test_reports_an_occurrence_below_one_as_a_crash_point_error(self) -> None:
        with pytest.raises(CrashPointError):
            CrashPoint(UPDATE, CrashTiming.BEFORE, 0)

    @pytest.mark.parametrize(
        "occurrence", [1.5, 2.0, True, False, "1", None, 1 + 0j], ids=repr
    )
    def test_rejects_an_occurrence_that_is_not_a_plain_integer(
        self, occurrence: object
    ) -> None:
        with pytest.raises(CrashPointError):
            crash_point_of_occurrence(occurrence)

    @pytest.mark.parametrize("occurrence", [1, 2, 100])
    def test_accepts_any_occurrence_from_one(self, occurrence: int) -> None:
        point = CrashPoint(UPDATE, CrashTiming.BEFORE, occurrence)

        assert point.occurrence == occurrence

    @pytest.mark.parametrize(
        ("point", "expected"),
        [
            (CrashPoint(UPDATE, CrashTiming.AFTER), "after catalog.update_schema #1"),
            (
                CrashPoint(RECORD, CrashTiming.BEFORE, 3),
                "before state.record_change #3",
            ),
            (CrashPoint(PUBLISH, CrashTiming.AFTER, 12), "after sink.publish #12"),
        ],
    )
    def test_reads_as_timing_call_and_occurrence(
        self, point: CrashPoint, expected: str
    ) -> None:
        assert str(point) == expected

    def test_points_with_the_same_fields_are_equal(self) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER, 2)
        second = CrashPoint(UPDATE, CrashTiming.AFTER, 2)

        assert first == second
        assert len({first, second}) == 1

    @pytest.mark.parametrize(
        "other",
        [
            CrashPoint(RECORD, CrashTiming.AFTER, 2),
            CrashPoint(UPDATE, CrashTiming.BEFORE, 2),
            CrashPoint(UPDATE, CrashTiming.AFTER, 3),
        ],
        ids=str,
    )
    def test_points_differing_in_any_field_are_distinct(
        self, other: CrashPoint
    ) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER, 2)

        assert point != other
        assert len({point, other}) == 2


class TestCrashPointAround:
    def test_gives_before_then_after_for_each_call_in_the_given_order(self) -> None:
        points = CrashPoint.around([PUBLISH, UPDATE])

        assert points == (
            CrashPoint(PUBLISH, CrashTiming.BEFORE),
            CrashPoint(PUBLISH, CrashTiming.AFTER),
            CrashPoint(UPDATE, CrashTiming.BEFORE),
            CrashPoint(UPDATE, CrashTiming.AFTER),
        )

    def test_targets_the_first_occurrence_of_each_call(self) -> None:
        points = CrashPoint.around(PortCall)

        assert {point.occurrence for point in points} == {1}

    def test_covers_both_timings_of_every_call_it_is_given(self) -> None:
        points = CrashPoint.around(PortCall)

        assert len(points) == 2 * len(PortCall)
        assert {(point.call, point.timing) for point in points} == {
            (call, timing) for call in PortCall for timing in CrashTiming
        }

    def test_accepts_any_iterable_of_calls(self) -> None:
        points = CrashPoint.around(call for call in (RECORD, UPDATE))

        assert [point.call for point in points] == [RECORD, RECORD, UPDATE, UPDATE]

    def test_gives_no_points_for_no_calls(self) -> None:
        assert CrashPoint.around([]) == ()


class TestFailurePoint:
    def test_defaults_to_the_first_occurrence(self) -> None:
        point = FailurePoint(UPDATE, CrashTiming.AFTER, throttled())

        assert point.occurrence == 1

    def test_keeps_its_call_timing_error_and_occurrence(self) -> None:
        error = throttled()

        point = FailurePoint(RECORD, CrashTiming.BEFORE, error, 4)

        assert (point.call, point.timing, point.occurrence) == (
            RECORD,
            CrashTiming.BEFORE,
            4,
        )
        assert point.error is error

    @pytest.mark.parametrize("occurrence", [0, -1, -10])
    def test_rejects_an_occurrence_below_one(self, occurrence: int) -> None:
        with pytest.raises(CrashPointError):
            FailurePoint(UPDATE, CrashTiming.BEFORE, throttled(), occurrence)

    @pytest.mark.parametrize(
        "occurrence", [1.5, 2.0, True, False, "1", None, 1 + 0j], ids=repr
    )
    def test_rejects_an_occurrence_that_is_not_a_plain_integer(
        self, occurrence: object
    ) -> None:
        with pytest.raises(CrashPointError):
            failure_point_of_occurrence(occurrence)

    @pytest.mark.parametrize("occurrence", [1, 2, 100])
    def test_accepts_any_occurrence_from_one(self, occurrence: int) -> None:
        point = FailurePoint(UPDATE, CrashTiming.BEFORE, throttled(), occurrence)

        assert point.occurrence == occurrence

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_arms_the_crash_point_at_its_call_timing_and_occurrence(
        self, timing: CrashTiming, occurrence: int
    ) -> None:
        failure = FailurePoint(RECORD, timing, throttled(), occurrence)

        assert failure.point == CrashPoint(RECORD, timing, occurrence)

    @pytest.mark.parametrize(
        ("point", "expected"),
        [
            (
                FailurePoint(UPDATE, CrashTiming.AFTER, throttled()),
                "after catalog.update_schema #1 raises TransientError",
            ),
            (
                FailurePoint(
                    RECORD,
                    CrashTiming.BEFORE,
                    OperatorActionRequired(FAILED_OPERATION, "AccessDenied"),
                    3,
                ),
                "before state.record_change #3 raises OperatorActionRequired",
            ),
            (
                FailurePoint(PUBLISH, CrashTiming.AFTER, throttled(), 12),
                "after sink.publish #12 raises TransientError",
            ),
        ],
    )
    def test_reads_as_timing_call_occurrence_and_the_type_of_its_error(
        self, point: FailurePoint, expected: str
    ) -> None:
        assert str(point) == expected


class TestSimulatedCrash:
    def test_is_a_base_exception_that_is_not_an_exception(self) -> None:
        assert issubclass(SimulatedCrash, BaseException)
        assert not issubclass(SimulatedCrash, Exception)

    def test_carries_the_point_that_fired(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER)

        assert crash_at(point).point == point

    @pytest.mark.parametrize(
        ("point", "expected"),
        [
            (
                CrashPoint(UPDATE, CrashTiming.AFTER),
                "simulated crash after catalog.update_schema #1",
            ),
            (
                CrashPoint(RECORD, CrashTiming.BEFORE, 2),
                "simulated crash before state.record_change #2",
            ),
        ],
    )
    def test_describes_the_point_that_fired(
        self, point: CrashPoint, expected: str
    ) -> None:
        assert str(crash_at(point)) == expected

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_is_not_absorbed_by_a_handler_of_exceptions(
        self, timing: CrashTiming
    ) -> None:
        plan = CrashPlan(CrashPoint(UPDATE, timing))

        with pytest.raises(SimulatedCrash):
            run_swallowing_exceptions(plan, UPDATE)


class TestCrashPlanRun:
    def test_returns_the_result_of_the_operation_when_nothing_is_armed(self) -> None:
        operation = CountingOperation()

        result = CrashPlan().run(UPDATE, operation)

        assert result == RESULT
        assert operation.invocations == 1

    def test_returns_the_result_of_a_call_that_has_no_armed_point(self) -> None:
        plan = CrashPlan(CrashPoint(UPDATE, CrashTiming.BEFORE))

        assert plan.run(RECORD, CountingOperation()) == RESULT

    def test_a_crash_before_the_call_never_invokes_the_operation(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.BEFORE)
        operation = CountingOperation()

        with pytest.raises(SimulatedCrash) as crashed:
            CrashPlan(point).run(UPDATE, operation)

        assert crashed.value.point == point
        assert operation.invocations == 0

    def test_a_crash_after_the_call_invokes_the_operation_first(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER)
        operation = CountingOperation()

        with pytest.raises(SimulatedCrash) as crashed:
            CrashPlan(point).run(UPDATE, operation)

        assert crashed.value.point == point
        assert operation.invocations == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_fires_on_the_nth_call_only(
        self, timing: CrashTiming, occurrence: int
    ) -> None:
        point = CrashPoint(UPDATE, timing, occurrence)
        plan = CrashPlan(point)
        earlier_results = [
            plan.run(UPDATE, CountingOperation()) for _ in range(occurrence - 1)
        ]

        with pytest.raises(SimulatedCrash) as crashed:
            plan.run(UPDATE, CountingOperation())

        assert earlier_results == [RESULT] * (occurrence - 1)
        assert crashed.value.point == point

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_fires_once_and_lets_later_calls_through(
        self, timing: CrashTiming, occurrence: int
    ) -> None:
        plan = CrashPlan(CrashPoint(UPDATE, timing, occurrence))
        for _ in range(occurrence - 1):
            plan.run(UPDATE, CountingOperation())
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, CountingOperation())

        later_results = [plan.run(UPDATE, CountingOperation()) for _ in range(3)]

        assert later_results == [RESULT] * 3

    def test_a_call_replayed_after_a_crash_before_it_runs_is_invoked(self) -> None:
        plan = CrashPlan(CrashPoint(UPDATE, CrashTiming.BEFORE))
        operation = CountingOperation()
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, operation)

        plan.run(UPDATE, operation)

        assert operation.invocations == 1

    def test_counts_the_occurrences_of_each_call_separately(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.BEFORE, 2)
        plan = CrashPlan(point)
        plan.run(RECORD, CountingOperation())
        plan.run(RECORD, CountingOperation())
        plan.run(UPDATE, CountingOperation())

        with pytest.raises(SimulatedCrash) as crashed:
            plan.run(UPDATE, CountingOperation())

        assert crashed.value.point == point

    def test_fires_two_points_on_the_same_call_at_different_occurrences(self) -> None:
        first = CrashPoint(UPDATE, CrashTiming.BEFORE, 1)
        second = CrashPoint(UPDATE, CrashTiming.AFTER, 2)
        plan = CrashPlan(first, second)
        operation = CountingOperation()

        with pytest.raises(SimulatedCrash) as first_crash:
            plan.run(UPDATE, operation)
        invocations_after_first = operation.invocations
        with pytest.raises(SimulatedCrash) as second_crash:
            plan.run(UPDATE, operation)

        assert first_crash.value.point == first
        assert invocations_after_first == 0
        assert second_crash.value.point == second
        assert operation.invocations == 1
        assert plan.run(UPDATE, operation) == RESULT

    def test_fires_points_on_different_calls_independently(self) -> None:
        update_point = CrashPoint(UPDATE, CrashTiming.AFTER)
        record_point = CrashPoint(RECORD, CrashTiming.BEFORE)
        plan = CrashPlan(update_point, record_point)

        with pytest.raises(SimulatedCrash) as record_crash:
            plan.run(RECORD, CountingOperation())
        with pytest.raises(SimulatedCrash) as update_crash:
            plan.run(UPDATE, CountingOperation())

        assert record_crash.value.point == record_point
        assert update_crash.value.point == update_point

    def test_lets_the_error_of_the_operation_through_unchanged(self) -> None:
        plan = CrashPlan()

        with pytest.raises(OperationFailed):
            plan.run(UPDATE, failing_operation)

    def test_an_after_point_does_not_fire_when_the_operation_fails(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER)
        plan = CrashPlan(point)

        with pytest.raises(OperationFailed):
            plan.run(UPDATE, failing_operation)

        assert plan.fired == ()
        assert plan.pending == (point,)


class TestCrashPlanRunFailure:
    @pytest.mark.parametrize("error_type", ERROR_TYPES, ids=named_after_type)
    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_raises_the_very_error_it_was_armed_with(
        self, error_type: type[Exception], timing: CrashTiming, occurrence: int
    ) -> None:
        error = error_of(error_type)

        raised = failure_at(FailurePoint(UPDATE, timing, error, occurrence))

        assert raised is error

    def test_a_failure_before_the_call_never_invokes_the_operation(self) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.BEFORE, throttled()))
        operation = CountingOperation()

        with pytest.raises(TransientError):
            plan.run(UPDATE, operation)

        assert operation.invocations == 0

    def test_a_failure_after_the_call_invokes_the_operation_first(self) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.AFTER, throttled()))
        operation = CountingOperation()

        with pytest.raises(TransientError):
            plan.run(UPDATE, operation)

        assert operation.invocations == 1

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_is_absorbed_by_a_handler_of_exceptions_unlike_a_crash(
        self, timing: CrashTiming
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, timing, throttled()))

        assert run_swallowing_exceptions(plan, UPDATE) == SWALLOWED

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_returns_the_result_of_a_call_that_has_no_armed_failure(
        self, timing: CrashTiming
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, timing, throttled()))

        assert plan.run(RECORD, CountingOperation()) == RESULT

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_fires_on_the_nth_call_only(
        self, timing: CrashTiming, occurrence: int
    ) -> None:
        error = throttled()
        plan = CrashPlan(FailurePoint(UPDATE, timing, error, occurrence))
        earlier_results = [
            plan.run(UPDATE, CountingOperation()) for _ in range(occurrence - 1)
        ]

        with pytest.raises(TransientError) as raised:
            plan.run(UPDATE, CountingOperation())

        assert earlier_results == [RESULT] * (occurrence - 1)
        assert raised.value is error

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("occurrence", OCCURRENCES)
    def test_fires_once_and_lets_later_calls_through(
        self, timing: CrashTiming, occurrence: int
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, timing, throttled(), occurrence))
        for _ in range(occurrence - 1):
            plan.run(UPDATE, CountingOperation())
        with pytest.raises(TransientError):
            plan.run(UPDATE, CountingOperation())

        later_results = [plan.run(UPDATE, CountingOperation()) for _ in range(3)]

        assert later_results == [RESULT] * 3

    def test_a_call_replayed_after_a_failure_before_it_runs_is_invoked_once(
        self,
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.BEFORE, throttled()))
        operation = CountingOperation()
        with pytest.raises(TransientError):
            plan.run(UPDATE, operation)

        plan.run(UPDATE, operation)

        assert operation.invocations == 1

    def test_a_call_replayed_after_a_failure_after_it_ran_is_invoked_again(
        self,
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.AFTER, throttled()))
        operation = CountingOperation()
        with pytest.raises(TransientError):
            plan.run(UPDATE, operation)

        plan.run(UPDATE, operation)

        assert operation.invocations == 2

    def test_an_after_failure_does_not_fire_when_the_operation_fails(self) -> None:
        point = FailurePoint(UPDATE, CrashTiming.AFTER, throttled())
        plan = CrashPlan(point)

        with pytest.raises(OperationFailed):
            plan.run(UPDATE, failing_operation)

        assert plan.fired == ()
        assert plan.pending == (point,)

    def test_fires_a_crash_and_then_a_failure_on_different_occurrences_of_one_call(
        self,
    ) -> None:
        crash = CrashPoint(UPDATE, CrashTiming.BEFORE, 1)
        error = throttled()
        failure = FailurePoint(UPDATE, CrashTiming.AFTER, error, 2)
        plan = CrashPlan(crash, failure)
        operation = CountingOperation()

        with pytest.raises(SimulatedCrash) as crashed:
            plan.run(UPDATE, operation)
        invocations_after_crash = operation.invocations
        with pytest.raises(TransientError) as failed:
            plan.run(UPDATE, operation)

        assert crashed.value.point == crash
        assert invocations_after_crash == 0
        assert failed.value is error
        assert operation.invocations == 1
        assert plan.run(UPDATE, operation) == RESULT

    def test_fires_a_failure_and_then_a_crash_on_different_occurrences_of_one_call(
        self,
    ) -> None:
        error = throttled()
        failure = FailurePoint(UPDATE, CrashTiming.BEFORE, error, 1)
        crash = CrashPoint(UPDATE, CrashTiming.AFTER, 2)
        plan = CrashPlan(failure, crash)
        operation = CountingOperation()

        with pytest.raises(TransientError) as failed:
            plan.run(UPDATE, operation)
        invocations_after_failure = operation.invocations
        with pytest.raises(SimulatedCrash) as crashed:
            plan.run(UPDATE, operation)

        assert failed.value is error
        assert invocations_after_failure == 0
        assert crashed.value.point == crash
        assert operation.invocations == 1
        assert plan.run(UPDATE, operation) == RESULT

    def test_fires_failures_on_different_calls_independently(self) -> None:
        update_error = throttled()
        record_error = OperatorActionRequired(FAILED_OPERATION, "AccessDenied")
        plan = CrashPlan(
            FailurePoint(UPDATE, CrashTiming.AFTER, update_error),
            FailurePoint(RECORD, CrashTiming.BEFORE, record_error),
        )

        with pytest.raises(OperatorActionRequired) as record_failure:
            plan.run(RECORD, CountingOperation())
        with pytest.raises(TransientError) as update_failure:
            plan.run(UPDATE, CountingOperation())

        assert record_failure.value is record_error
        assert update_failure.value is update_error

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_fires_the_same_error_instance_armed_at_two_occurrences_both_times(
        self, timing: CrashTiming
    ) -> None:
        error = throttled()
        plan = CrashPlan(
            FailurePoint(UPDATE, timing, error, 1),
            FailurePoint(UPDATE, timing, error, 2),
        )

        with pytest.raises(TransientError) as first:
            plan.run(UPDATE, CountingOperation())
        with pytest.raises(TransientError) as second:
            plan.run(UPDATE, CountingOperation())

        assert first.value is error
        assert second.value is error
        assert plan.pending == ()
        assert len(plan.fired) == 2

    @pytest.mark.parametrize("timing", CrashTiming)
    @pytest.mark.parametrize("error", UNRELATED_ERRORS, ids=named_after_instance)
    def test_surfaces_an_error_of_any_type_unchanged(
        self, timing: CrashTiming, error: Exception
    ) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, timing, error))

        with pytest.raises(type(error)) as raised:
            plan.run(UPDATE, CountingOperation())

        assert raised.value is error
        assert raised.type is type(error)

    def test_a_crash_before_the_call_leaves_an_after_failure_on_it_unreachable(
        self,
    ) -> None:
        failure = FailurePoint(UPDATE, CrashTiming.AFTER, throttled())
        plan = CrashPlan(CrashPoint(UPDATE, CrashTiming.BEFORE), failure)
        operation = CountingOperation()
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, operation)

        plan.run(UPDATE, operation)

        assert operation.invocations == 1
        assert plan.pending == (failure,)

    def test_a_failure_before_the_call_leaves_an_after_crash_on_it_unreachable(
        self,
    ) -> None:
        crash = CrashPoint(UPDATE, CrashTiming.AFTER)
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.BEFORE, throttled()), crash)
        operation = CountingOperation()
        with pytest.raises(TransientError):
            plan.run(UPDATE, operation)

        plan.run(UPDATE, operation)

        assert operation.invocations == 1
        assert plan.pending == (crash,)


class TestCrashPlanBookkeepingWithFailures:
    def test_keeps_crash_and_failure_points_pending_in_the_order_they_were_given(
        self,
    ) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER)
        second = FailurePoint(RECORD, CrashTiming.BEFORE, throttled())
        third = CrashPoint(PUBLISH, CrashTiming.AFTER)

        plan = CrashPlan(first, second, third)

        assert plan.fired == ()
        assert plan.pending == (first, second, third)

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_a_fired_failure_moves_from_pending_to_fired(
        self, timing: CrashTiming
    ) -> None:
        point = FailurePoint(UPDATE, timing, throttled())
        plan = CrashPlan(point)
        with pytest.raises(TransientError):
            plan.run(UPDATE, CountingOperation())

        assert plan.fired == (point,)
        assert plan.pending == ()

    def test_lists_fired_crashes_and_failures_in_firing_order(self) -> None:
        update_crash = CrashPoint(UPDATE, CrashTiming.AFTER)
        record_failure = FailurePoint(RECORD, CrashTiming.BEFORE, throttled())
        publish_failure = FailurePoint(PUBLISH, CrashTiming.AFTER, throttled())
        plan = CrashPlan(update_crash, record_failure, publish_failure)
        with pytest.raises(TransientError):
            plan.run(PUBLISH, CountingOperation())
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, CountingOperation())
        with pytest.raises(TransientError):
            plan.run(RECORD, CountingOperation())

        assert plan.fired == (publish_failure, update_crash, record_failure)
        assert plan.pending == ()

    def test_keeps_unfired_points_pending_in_arming_order_after_a_failure_fires(
        self,
    ) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER)
        second = FailurePoint(RECORD, CrashTiming.BEFORE, throttled())
        third = FailurePoint(PUBLISH, CrashTiming.AFTER, throttled())
        plan = CrashPlan(first, second, third)

        with pytest.raises(TransientError):
            plan.run(RECORD, CountingOperation())

        assert plan.fired == (second,)
        assert plan.pending == (first, third)

    def test_keeps_pending_points_in_arming_order_after_some_fire_out_of_order(
        self,
    ) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER)
        second = FailurePoint(RECORD, CrashTiming.BEFORE, throttled())
        third = FailurePoint(PUBLISH, CrashTiming.AFTER, throttled())
        fourth = CrashPoint(PortCall.ARCHIVE_PUT, CrashTiming.BEFORE)
        plan = CrashPlan(first, second, third, fourth)
        with pytest.raises(TransientError):
            plan.run(PUBLISH, CountingOperation())
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, CountingOperation())

        assert plan.fired == (third, first)
        assert plan.pending == (second, fourth)

    def test_a_failure_waiting_for_a_later_occurrence_stays_pending(self) -> None:
        point = FailurePoint(UPDATE, CrashTiming.BEFORE, throttled(), 3)
        plan = CrashPlan(point)

        plan.run(UPDATE, CountingOperation())

        assert plan.fired == ()
        assert plan.pending == (point,)

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_counts_a_call_that_failed(self, timing: CrashTiming) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, timing, throttled()))
        with pytest.raises(TransientError):
            plan.run(UPDATE, CountingOperation())

        assert plan.calls_to(UPDATE) == 1

    def test_counts_the_calls_made_after_a_failure_fired(self) -> None:
        plan = CrashPlan(FailurePoint(UPDATE, CrashTiming.BEFORE, throttled()))
        with pytest.raises(TransientError):
            plan.run(UPDATE, CountingOperation())

        plan.run(UPDATE, CountingOperation())
        plan.run(UPDATE, CountingOperation())

        assert plan.calls_to(UPDATE) == 3


class TestCrashPlanBookkeeping:
    def test_has_fired_nothing_and_keeps_every_point_pending_at_first(self) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER)
        second = CrashPoint(RECORD, CrashTiming.BEFORE, 2)

        plan = CrashPlan(first, second)

        assert plan.fired == ()
        assert plan.pending == (first, second)

    def test_a_plan_without_points_arms_nothing(self) -> None:
        plan = CrashPlan()

        results = [plan.run(call, CountingOperation()) for call in PortCall]

        assert results == [RESULT] * len(PortCall)
        assert plan.fired == ()
        assert plan.pending == ()

    def test_lists_fired_points_in_firing_order(self) -> None:
        update_point = CrashPoint(UPDATE, CrashTiming.AFTER)
        record_point = CrashPoint(RECORD, CrashTiming.BEFORE)
        plan = CrashPlan(update_point, record_point)
        with pytest.raises(SimulatedCrash):
            plan.run(RECORD, CountingOperation())
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, CountingOperation())

        assert plan.fired == (record_point, update_point)
        assert plan.pending == ()

    def test_keeps_unfired_points_pending_in_the_order_they_were_given(self) -> None:
        first = CrashPoint(UPDATE, CrashTiming.AFTER)
        second = CrashPoint(RECORD, CrashTiming.BEFORE)
        third = CrashPoint(PUBLISH, CrashTiming.AFTER)
        plan = CrashPlan(first, second, third)

        with pytest.raises(SimulatedCrash):
            plan.run(RECORD, CountingOperation())

        assert plan.fired == (second,)
        assert plan.pending == (first, third)

    def test_a_point_waiting_for_a_later_occurrence_stays_pending(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.BEFORE, 3)
        plan = CrashPlan(point)

        plan.run(UPDATE, CountingOperation())

        assert plan.fired == ()
        assert plan.pending == (point,)

    def test_has_counted_no_calls_at_first(self) -> None:
        plan = CrashPlan()

        assert [plan.calls_to(call) for call in PortCall] == [0] * len(PortCall)

    def test_counts_every_call_that_ran(self) -> None:
        plan = CrashPlan()

        for _ in range(3):
            plan.run(UPDATE, CountingOperation())

        assert plan.calls_to(UPDATE) == 3

    def test_counts_each_call_separately(self) -> None:
        plan = CrashPlan()
        plan.run(UPDATE, CountingOperation())
        plan.run(UPDATE, CountingOperation())

        plan.run(RECORD, CountingOperation())

        assert plan.calls_to(UPDATE) == 2
        assert plan.calls_to(RECORD) == 1
        assert plan.calls_to(PUBLISH) == 0

    @pytest.mark.parametrize("timing", CrashTiming)
    def test_counts_a_call_that_crashed(self, timing: CrashTiming) -> None:
        plan = CrashPlan(CrashPoint(UPDATE, timing))
        with pytest.raises(SimulatedCrash):
            plan.run(UPDATE, CountingOperation())

        assert plan.calls_to(UPDATE) == 1

    def test_counts_a_call_whose_operation_failed(self) -> None:
        plan = CrashPlan()
        with pytest.raises(OperationFailed):
            plan.run(UPDATE, failing_operation)

        assert plan.calls_to(UPDATE) == 1


class TestCrashPlanDuplicatePoints:
    def test_rejects_the_same_point_given_twice_naming_it(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER, 2)

        with pytest.raises(CrashPointError, match=re.escape(str(point))):
            CrashPlan(point, point)

    def test_rejects_an_equal_point_among_others(self) -> None:
        point = CrashPoint(UPDATE, CrashTiming.AFTER)
        other = CrashPoint(RECORD, CrashTiming.BEFORE)

        with pytest.raises(CrashPointError, match=re.escape(str(point))):
            CrashPlan(point, other, CrashPoint(UPDATE, CrashTiming.AFTER))

    def test_accepts_points_on_one_call_differing_in_occurrence(self) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.BEFORE, 1),
            CrashPoint(UPDATE, CrashTiming.BEFORE, 2),
        )

        assert CrashPlan(*points).pending == points

    def test_accepts_points_on_one_call_differing_in_timing(self) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.BEFORE),
            CrashPoint(UPDATE, CrashTiming.AFTER),
        )

        assert CrashPlan(*points).pending == points

    def test_accepts_points_on_different_calls(self) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.AFTER),
            CrashPoint(RECORD, CrashTiming.AFTER),
        )

        assert CrashPlan(*points).pending == points


class TestCrashPlanDuplicatePointsAcrossKinds:
    def test_rejects_the_same_failure_point_given_twice(self) -> None:
        point = FailurePoint(UPDATE, CrashTiming.AFTER, throttled(), 2)

        with pytest.raises(CrashPointError):
            CrashPlan(point, point)

    def test_rejects_two_failures_at_one_call_timing_and_occurrence(self) -> None:
        first = FailurePoint(UPDATE, CrashTiming.AFTER, throttled(), 2)
        second = FailurePoint(
            UPDATE, CrashTiming.AFTER, OperatorActionRequired(FAILED_OPERATION, "X"), 2
        )

        with pytest.raises(CrashPointError):
            CrashPlan(first, second)

    def test_rejects_a_failure_given_after_a_crash_at_the_same_call_timing_and_occurrence(
        self,
    ) -> None:
        crash = CrashPoint(UPDATE, CrashTiming.AFTER, 2)
        failure = FailurePoint(UPDATE, CrashTiming.AFTER, throttled(), 2)

        with pytest.raises(CrashPointError):
            CrashPlan(crash, failure)

    def test_rejects_a_crash_given_after_a_failure_at_the_same_call_timing_and_occurrence(
        self,
    ) -> None:
        failure = FailurePoint(UPDATE, CrashTiming.BEFORE, throttled())
        crash = CrashPoint(UPDATE, CrashTiming.BEFORE)

        with pytest.raises(CrashPointError):
            CrashPlan(failure, crash)

    def test_rejects_the_clash_when_other_points_come_between(self) -> None:
        crash = CrashPoint(UPDATE, CrashTiming.AFTER)
        other = CrashPoint(RECORD, CrashTiming.BEFORE)
        failure = FailurePoint(UPDATE, CrashTiming.AFTER, throttled())

        with pytest.raises(CrashPointError):
            CrashPlan(crash, other, failure)

    def test_accepts_a_crash_and_a_failure_on_one_call_differing_in_occurrence(
        self,
    ) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.BEFORE, 1),
            FailurePoint(UPDATE, CrashTiming.BEFORE, throttled(), 2),
        )

        assert CrashPlan(*points).pending == points

    def test_accepts_a_crash_and_a_failure_on_one_call_differing_in_timing(
        self,
    ) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.BEFORE),
            FailurePoint(UPDATE, CrashTiming.AFTER, throttled()),
        )

        assert CrashPlan(*points).pending == points

    def test_accepts_a_crash_and_a_failure_on_different_calls(self) -> None:
        points = (
            CrashPoint(UPDATE, CrashTiming.AFTER),
            FailurePoint(RECORD, CrashTiming.AFTER, throttled()),
        )

        assert CrashPlan(*points).pending == points


class TestCrashPlanUnderConcurrentCalls:
    @pytest.fixture(autouse=True)
    def frequent_thread_switches(self) -> Iterator[None]:
        original_interval = sys.getswitchinterval()
        sys.setswitchinterval(SWITCH_INTERVAL)
        yield
        sys.setswitchinterval(original_interval)

    @pytest.fixture
    def executor(self) -> Iterator[Executor]:
        with ThreadPoolExecutor(max_workers=CONCURRENT_CALLERS) as executor:
            yield executor

    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_gives_every_concurrent_call_its_own_occurrence(
        self, executor: Executor, timing: CrashTiming
    ) -> None:
        for _ in range(CONCURRENT_ROUNDS):
            plan = CrashPlan(*every_occurrence(timing))

            crashes = concurrent_crashes(executor, plan)

            assert sorted(crash.point.occurrence for crash in crashes) == list(
                OCCURRENCES_OF_CONCURRENT_CALLERS
            )
            assert plan.calls_to(UPDATE) == CONCURRENT_CALLERS

    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_fires_every_armed_point_exactly_once(
        self, executor: Executor, timing: CrashTiming
    ) -> None:
        for _ in range(CONCURRENT_ROUNDS):
            points = every_occurrence(timing)
            plan = CrashPlan(*points)

            concurrent_crashes(executor, plan)

            assert sorted(plan.fired, key=lambda point: point.occurrence) == points
            assert plan.pending == ()

    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_gives_every_concurrent_call_its_own_failure(
        self, executor: Executor, timing: CrashTiming
    ) -> None:
        for _ in range(CONCURRENT_ROUNDS):
            points = every_failing_occurrence(timing)
            plan = CrashPlan(*points)

            raised = concurrent_raised(executor, plan)

            assert len(raised) == CONCURRENT_CALLERS
            assert set(raised) == {point.error for point in points}
            assert plan.calls_to(UPDATE) == CONCURRENT_CALLERS

    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_fires_every_armed_failure_exactly_once(
        self, executor: Executor, timing: CrashTiming
    ) -> None:
        for _ in range(CONCURRENT_ROUNDS):
            points = every_failing_occurrence(timing)
            plan = CrashPlan(*points)

            concurrent_raised(executor, plan)

            assert sorted(plan.fired, key=lambda point: point.occurrence) == points
            assert plan.pending == ()

    @pytest.mark.parametrize("timing", list(CrashTiming))
    def test_fires_every_armed_crash_and_failure_exactly_once_when_mixed(
        self, executor: Executor, timing: CrashTiming
    ) -> None:
        for _ in range(CONCURRENT_ROUNDS):
            points = alternating_crashes_and_failures(timing)
            plan = CrashPlan(*points)

            raised = concurrent_raised(executor, plan)

            assert len(raised) == CONCURRENT_CALLERS
            assert sorted(plan.fired, key=lambda point: point.occurrence) == points
            assert plan.pending == ()

    def test_lets_concurrent_operations_run_at_the_same_time(
        self, executor: Executor
    ) -> None:
        plan = CrashPlan()
        meeting = Barrier(CONCURRENT_CALLERS)

        def operation_waiting_for_the_others() -> str:
            meeting.wait(timeout=MEETING_TIMEOUT_SECONDS)

            return RESULT

        futures = [
            executor.submit(plan.run, UPDATE, operation_waiting_for_the_others)
            for _ in range(CONCURRENT_CALLERS)
        ]

        assert [future.result() for future in futures] == [RESULT] * CONCURRENT_CALLERS


class TestCrashPlanSharedByDecorators:
    def setup_method(self) -> None:
        self.publish_point = CrashPoint(PortCall.SINK_PUBLISH, CrashTiming.BEFORE)
        self.plan = CrashPlan(self.publish_point)
        self.archive = FaultInjectingArchive(
            InMemoryArchive(ARCHIVE_LOCATION), self.plan
        )
        self.event_sink = FaultInjectingEventSink(RecordingSink(), self.plan)

    def test_counts_the_calls_of_each_port_apart(self) -> None:
        self.archive.put(FLAT_NAME, FIRST_PAYLOAD)
        self.archive.put(FLAT_NAME, FIRST_PAYLOAD)

        assert self.plan.calls_to(PortCall.ARCHIVE_PUT) == 2
        assert self.plan.calls_to(PortCall.SINK_PUBLISH) == 0

    def test_calls_to_one_port_do_not_trigger_a_point_armed_on_another(self) -> None:
        self.archive.put(FLAT_NAME, FIRST_PAYLOAD)

        assert self.plan.fired == ()
        assert self.plan.pending == (self.publish_point,)

    def test_a_point_armed_on_one_port_fires_in_that_ports_decorator(self) -> None:
        self.archive.put(FLAT_NAME, FIRST_PAYLOAD)

        with pytest.raises(SimulatedCrash) as crashed:
            self.event_sink.publish(stray_object_envelopes(1))

        assert crashed.value.point == self.publish_point

    def test_counts_the_calls_of_two_decorators_of_one_port_together(self) -> None:
        point = CrashPoint(PortCall.ARCHIVE_PUT, CrashTiming.BEFORE, occurrence=2)
        plan = CrashPlan(point)
        first = FaultInjectingArchive(InMemoryArchive(ARCHIVE_LOCATION), plan)
        second = FaultInjectingArchive(InMemoryArchive(ARCHIVE_LOCATION), plan)
        first.put(FLAT_NAME, FIRST_PAYLOAD)

        with pytest.raises(SimulatedCrash) as crashed:
            second.put(FLAT_NAME, FIRST_PAYLOAD)

        assert crashed.value.point == point


class TestSimulatedCrashInAWorkerThread:
    def setup_method(self) -> None:
        self.point = CrashPoint(PortCall.ARCHIVE_PUT, CrashTiming.AFTER)
        self.archive = FaultInjectingArchive(
            InMemoryArchive(ARCHIVE_LOCATION), CrashPlan(self.point)
        )

    def test_comes_out_of_the_future_as_the_very_crash_that_was_raised(self) -> None:
        raised_in_worker: list[SimulatedCrash] = []

        def put_noting_the_crash() -> str:
            try:
                return self.archive.put(FLAT_NAME, FIRST_PAYLOAD)
            except SimulatedCrash as crash:
                raised_in_worker.append(crash)
                raise

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(put_noting_the_crash)
            with pytest.raises(SimulatedCrash) as raised:
                future.result()

        assert raised.value is raised_in_worker[0]
        assert future.exception() is raised.value
        assert raised.value.point == self.point

    def test_is_not_absorbed_by_an_exception_handler_around_the_call(self) -> None:
        def put_swallowing_exceptions() -> str:
            try:
                return self.archive.put(FLAT_NAME, FIRST_PAYLOAD)
            except Exception:
                return SWALLOWED

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(put_swallowing_exceptions)
            with pytest.raises(SimulatedCrash) as raised:
                future.result()

        assert raised.value.point == self.point
