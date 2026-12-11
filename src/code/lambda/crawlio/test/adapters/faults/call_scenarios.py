from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import PortCall, SimulatedCrash


@dataclass(frozen=True, slots=True)
class CallScenario[Setup]:
    call: PortCall
    invoke: Callable[[Setup], object]


@dataclass(frozen=True, slots=True)
class WriteScenario[Setup](CallScenario[Setup]):
    effect_is_visible: Callable[[Setup], bool]


def named_after_call[Setup](scenario: CallScenario[Setup]) -> str:
    return scenario.call.value


def calls_of_port(prefix: str) -> set[PortCall]:
    return {call for call in PortCall if call.value.partition(".")[0] == prefix}


def crash_of[Setup](scenario: CallScenario[Setup], setup: Setup) -> SimulatedCrash:
    with pytest.raises(SimulatedCrash) as crashed:
        scenario.invoke(setup)

    return crashed.value


def drained(result: object) -> object:
    if isinstance(result, Iterator):
        deque(result, maxlen=0)

    return result
