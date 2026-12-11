from collections.abc import Callable, Sequence
from enum import StrEnum

from crawlio.application.sink_router import (
    SinkFailureListener,
    SinkFilter,
    SinkRoute,
    SinkRouter,
    ignore_sink_failure,
)
from crawlio.config.document import (
    EventBridgeSinkConfig,
    LogSinkConfig,
    SinkConfig,
    SinkFilterConfig,
)
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, EventType
from crawlio.ports.event_sink import EventSink

LogSinkFactory = Callable[[LogSinkConfig], EventSink]
EventBridgeSinkFactory = Callable[[EventBridgeSinkConfig], EventSink]


def _members[Member: StrEnum](
    kind: type[Member], names: Sequence[str] | None
) -> frozenset[Member] | None:
    if names is None:
        return None

    return frozenset(kind(name) for name in names)


def _filter_from(config: SinkFilterConfig | None) -> SinkFilter:
    if config is None:
        return SinkFilter()

    return SinkFilter(
        event_types=_members(EventType, config.events),
        origins=_members(EventOrigin, config.origins),
        modes=_members(TableMode, config.modes),
    )


class SinkRoutesFromConfig:
    def __init__(
        self, log_sink: LogSinkFactory, eventbridge_sink: EventBridgeSinkFactory
    ) -> None:
        self._log_sink = log_sink
        self._eventbridge_sink = eventbridge_sink

    def routes(self, sinks: Sequence[SinkConfig]) -> tuple[SinkRoute, ...]:
        return tuple(self._route(sink) for sink in sinks)

    def router(
        self,
        sinks: Sequence[SinkConfig],
        on_sink_failure: SinkFailureListener | None = None,
    ) -> SinkRouter:
        listener = ignore_sink_failure if on_sink_failure is None else on_sink_failure

        return SinkRouter(self.routes(sinks), listener)

    def _route(self, sink: SinkConfig) -> SinkRoute:
        return SinkRoute(self._build_sink(sink), _filter_from(sink.filter))

    def _build_sink(self, sink: SinkConfig) -> EventSink:
        match sink:
            case LogSinkConfig():
                return self._log_sink(sink)
            case EventBridgeSinkConfig():
                return self._eventbridge_sink(sink)
