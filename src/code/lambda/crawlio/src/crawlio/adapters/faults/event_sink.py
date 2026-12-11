from collections.abc import Sequence

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.events import Envelope
from crawlio.ports.event_sink import EventSink, PublishResult


class FaultInjectingEventSink:
    def __init__(self, inner: EventSink, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    @property
    def name(self) -> str:
        return self._inner.name

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        return self._plan.run(
            PortCall.SINK_PUBLISH, lambda: self._inner.publish(envelopes)
        )
