from collections.abc import Callable
from dataclasses import replace

from crawlio.adapters.faults.archive import FaultInjectingArchive
from crawlio.adapters.faults.catalog import FaultInjectingCatalog
from crawlio.adapters.faults.crash_plan import CrashPlan
from crawlio.adapters.faults.event_sink import FaultInjectingEventSink
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.adapters.faults.receipt_store import FaultInjectingReceiptStore
from crawlio.adapters.faults.state_store import FaultInjectingStateStore
from crawlio.adapters.faults.table_versions import FaultInjectingTableVersions
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.event_sink import EventSink

from .e2e_observation import (
    JournalingEventSink,
    ObservedObjectStore,
    PortObserver,
    PublishJournal,
)


def _mapped_factory[ConfigT](
    factory: Callable[[ConfigT], EventSink],
    wrap: Callable[[EventSink], EventSink],
) -> Callable[[ConfigT], EventSink]:
    return lambda config: wrap(factory(config))


def journaled(ports: RuntimePorts, journal: PublishJournal) -> RuntimePorts:
    def wrap(sink: EventSink) -> EventSink:
        return JournalingEventSink(sink, journal)

    return replace(
        ports,
        log_sink=_mapped_factory(ports.log_sink, wrap),
        eventbridge_sink=_mapped_factory(ports.eventbridge_sink, wrap),
    )


def with_faults(ports: RuntimePorts, plan: CrashPlan) -> RuntimePorts:
    def wrap(sink: EventSink) -> EventSink:
        return FaultInjectingEventSink(sink, plan)

    return replace(
        ports,
        catalog=FaultInjectingCatalog(ports.catalog, plan),
        objects=FaultInjectingObjectStore(ports.objects, plan),
        state=FaultInjectingStateStore(ports.state, plan),
        receipts=FaultInjectingReceiptStore(ports.receipts, plan),
        archive=FaultInjectingArchive(ports.archive, plan),
        table_versions=FaultInjectingTableVersions(ports.table_versions, plan),
        log_sink=_mapped_factory(ports.log_sink, wrap),
        eventbridge_sink=_mapped_factory(ports.eventbridge_sink, wrap),
    )


def observed(ports: RuntimePorts, observer: PortObserver) -> RuntimePorts:
    return replace(
        with_faults(ports, observer),
        objects=ObservedObjectStore(ports.objects, observer),
    )
