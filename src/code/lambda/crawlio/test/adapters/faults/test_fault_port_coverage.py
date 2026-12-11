import inspect
import pkgutil
from dataclasses import dataclass
from importlib import import_module
from typing import is_protocol

import pytest
from crawlio import ports
from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import PortCall
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.faults.table_versions import FaultInjectingTableVersions
from crawlio.ports.archive import Archive
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.catalog import Catalog
from crawlio.ports.clock import Clock
from crawlio.ports.deadline import InvocationDeadline
from crawlio.ports.event_sink import EventSink
from crawlio.ports.message_visibility import MessageVisibility
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.receipt_store import ReceiptStore
from crawlio.ports.state_store import StateStore
from crawlio.ports.table_versions import TableVersions

from .call_scenarios import calls_of_port


@dataclass(frozen=True, slots=True)
class FaultInjectedPort:
    call_prefix: str
    protocol: type[object]
    decorator: type[object]


FAULT_INJECTED_PORTS = [
    FaultInjectedPort("catalog", Catalog, FaultInjectingCatalog),
    FaultInjectedPort("state", StateStore, FaultInjectingStateStore),
    FaultInjectedPort("receipts", ReceiptStore, FaultInjectingReceiptStore),
    FaultInjectedPort("sink", EventSink, FaultInjectingEventSink),
    FaultInjectedPort("archive", Archive, FaultInjectingArchive),
    FaultInjectedPort("table_versions", TableVersions, FaultInjectingTableVersions),
    FaultInjectedPort("objects", ObjectStore, FaultInjectingObjectStore),
]
PORTS_WITHOUT_FAULTS = {ByteSource, Clock, InvocationDeadline, MessageVisibility}


def named_after_prefix(port: FaultInjectedPort) -> str:
    return port.call_prefix


def public_methods(cls: type[object]) -> set[str]:
    return {
        name
        for name, _ in inspect.getmembers(cls, inspect.isfunction)
        if not name.startswith("_")
    }


def methods_named_by_calls(call_prefix: str) -> set[str]:
    return {call.value.partition(".")[2] for call in calls_of_port(call_prefix)}


def protocols_declared_by_the_ports_package() -> set[type[object]]:
    modules = [
        import_module(f"{ports.__name__}.{module.name}")
        for module in pkgutil.iter_modules(ports.__path__)
    ]

    return {
        member
        for module in modules
        for _, member in inspect.getmembers(module, inspect.isclass)
        if is_protocol(member) and member.__module__ == module.__name__
    }


class TestFaultPortCoverage:
    @pytest.mark.parametrize("port", FAULT_INJECTED_PORTS, ids=named_after_prefix)
    def test_every_port_method_has_a_port_call_and_every_port_call_a_port_method(
        self, port: FaultInjectedPort
    ) -> None:
        assert public_methods(port.protocol) == methods_named_by_calls(port.call_prefix)

    @pytest.mark.parametrize("port", FAULT_INJECTED_PORTS, ids=named_after_prefix)
    def test_every_port_method_has_a_decorator_method_and_vice_versa(
        self, port: FaultInjectedPort
    ) -> None:
        assert public_methods(port.decorator) == public_methods(port.protocol)

    def test_every_port_call_belongs_to_a_decorated_port(self) -> None:
        prefixes_of_calls = {call.value.partition(".")[0] for call in PortCall}

        assert prefixes_of_calls == {port.call_prefix for port in FAULT_INJECTED_PORTS}

    def test_no_port_is_both_decorated_and_deliberately_left_undecorated(self) -> None:
        decorated = {port.protocol for port in FAULT_INJECTED_PORTS}

        assert decorated & PORTS_WITHOUT_FAULTS == set()

    def test_every_port_protocol_is_decorated_or_deliberately_left_undecorated(
        self,
    ) -> None:
        decorated = {port.protocol for port in FAULT_INJECTED_PORTS}

        assert protocols_declared_by_the_ports_package() == (
            decorated | PORTS_WITHOUT_FAULTS
        )
