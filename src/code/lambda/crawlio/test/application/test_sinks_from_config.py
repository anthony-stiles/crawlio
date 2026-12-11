import json
from collections.abc import Callable, Mapping, Sequence
from typing import get_args

import pytest
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.sink_router import SinkFilter, SinkRoute
from crawlio.application.sinks_from_config import SinkRoutesFromConfig
from crawlio.config.document import (
    CrawlioConfig,
    EventBridgeSinkConfig,
    LogSinkConfig,
    Origin,
    SinkConfig,
)
from crawlio.config.loader import ConfigLoader
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventOrigin, EventType
from crawlio.ports.event_sink import EventSink, PublishResult

from .application_fixtures import DATABASE, DEPLOYMENT
from .sink_router_fixtures import (
    BusUnreachable,
    CountingFailureListener,
    FailureLog,
    RaisingSink,
    make_envelope,
)

LOG_SINK_NAME = "log"
EVENTBRIDGE_SINK_PREFIX = "eventbridge:"
EVENTS_BUS = "example-events"
AUDIT_BUS = "example-audit"
CONFIG_ORIGINS = [EventOrigin(name) for name in get_args(Origin)]

FilterDocument = Mapping[str, Sequence[str]]


def log_sink(_config: LogSinkConfig) -> EventSink:
    return RecordingSink(LOG_SINK_NAME)


def eventbridge_sink(config: EventBridgeSinkConfig) -> EventSink:
    return RecordingSink(f"{EVENTBRIDGE_SINK_PREFIX}{config.bus_name}")


def failing_log_sink(_config: LogSinkConfig) -> EventSink:
    return FailingSink.failing_all(LOG_SINK_NAME)


def raising_log_sink_for(error: Exception) -> Callable[[LogSinkConfig], EventSink]:
    def raising_log_sink(_config: LogSinkConfig) -> EventSink:
        return RaisingSink(LOG_SINK_NAME, error)

    return raising_log_sink


def unexpected_eventbridge_sink(_config: EventBridgeSinkConfig) -> EventSink:
    raise AssertionError("the eventbridge factory must not be used")


def unexpected_log_sink(_config: LogSinkConfig) -> EventSink:
    raise AssertionError("the log factory must not be used")


def routes_from_config() -> SinkRoutesFromConfig:
    return SinkRoutesFromConfig(log_sink, eventbridge_sink)


def with_filter(
    document: Mapping[str, object], sink_filter: FilterDocument | None
) -> dict[str, object]:
    if sink_filter is None:
        return dict(document)

    return {**document, "filter": sink_filter}


def log_config(sink_filter: FilterDocument | None = None) -> LogSinkConfig:
    return LogSinkConfig.model_validate(with_filter({"type": "log"}, sink_filter))


def eventbridge_config(
    bus_name: str = EVENTS_BUS, sink_filter: FilterDocument | None = None
) -> EventBridgeSinkConfig:
    document = {"type": "eventbridge", "busName": bus_name}

    return EventBridgeSinkConfig.model_validate(with_filter(document, sink_filter))


def published_ids(route: SinkRoute) -> tuple[str, ...]:
    sink = route.sink
    assert isinstance(sink, RecordingSink)

    return tuple(envelope.id for envelope in sink.published)


def sink_names(routes: Sequence[SinkRoute]) -> tuple[str, ...]:
    return tuple(route.sink.name for route in routes)


def parsed_config(sinks: Sequence[Mapping[str, object]] | None = None) -> CrawlioConfig:
    document: dict[str, object] = {
        "version": 1,
        "deployment": DEPLOYMENT,
        "defaults": {"database": DATABASE},
        "tables": [
            {
                "name": "inventory",
                "location": "s3://example-lake/lake/inventory/",
                "format": {"type": "parquet"},
            }
        ],
    }
    if sinks is not None:
        document["sinks"] = sinks

    return ConfigLoader().parse(json.dumps(document))


class TestSinkFilterFromConfig:
    def test_a_sink_without_a_filter_matches_everything(self) -> None:
        routes = routes_from_config().routes([log_config()])

        assert routes[0].filter == SinkFilter()

    def test_an_events_list_becomes_a_set_of_event_types(self) -> None:
        sink = log_config({"events": ["PartitionAvailable", "SchemaChanged"]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(
            event_types=frozenset(
                {EventType.PARTITION_AVAILABLE, EventType.SCHEMA_CHANGED}
            )
        )

    @pytest.mark.parametrize("event_type", list(EventType))
    def test_every_event_name_the_config_accepts_becomes_its_event_type(
        self, event_type: EventType
    ) -> None:
        sink = log_config({"events": [event_type.value]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(event_types=frozenset({event_type}))

    def test_an_origins_list_becomes_a_set_of_origins(self) -> None:
        sink = log_config({"origins": ["reconcile"]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(
            origins=frozenset({EventOrigin.RECONCILE})
        )

    def test_a_modes_list_becomes_a_set_of_table_modes(self) -> None:
        sink = log_config({"modes": ["shadow"]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(modes=frozenset({TableMode.SHADOW}))

    def test_all_three_lists_are_converted_together(self) -> None:
        sink = eventbridge_config(
            sink_filter={
                "events": ["PartitionAvailable", "SchemaQuarantined"],
                "origins": ["notification", "reconcile"],
                "modes": ["active"],
            }
        )

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(
            event_types=frozenset(
                {EventType.PARTITION_AVAILABLE, EventType.SCHEMA_QUARANTINED}
            ),
            origins=frozenset({EventOrigin.NOTIFICATION, EventOrigin.RECONCILE}),
            modes=frozenset({TableMode.ACTIVE}),
        )

    @pytest.mark.parametrize("origin", CONFIG_ORIGINS)
    def test_every_origin_name_the_config_accepts_becomes_its_origin(
        self, origin: EventOrigin
    ) -> None:
        sink = log_config({"origins": [origin.value]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(origins=frozenset({origin}))

    @pytest.mark.parametrize("mode", list(TableMode))
    def test_every_mode_name_the_config_accepts_becomes_its_table_mode(
        self, mode: TableMode
    ) -> None:
        sink = log_config({"modes": [mode.value]})

        routes = routes_from_config().routes([sink])

        assert routes[0].filter == SinkFilter(modes=frozenset({mode}))

    def test_each_sink_gets_the_filter_of_its_own_configuration(self) -> None:
        sinks: list[SinkConfig] = [
            log_config({"modes": ["shadow"]}),
            eventbridge_config(sink_filter={"origins": ["reconcile"]}),
            log_config(),
        ]

        routes = routes_from_config().routes(sinks)

        assert [route.filter for route in routes] == [
            SinkFilter(modes=frozenset({TableMode.SHADOW})),
            SinkFilter(origins=frozenset({EventOrigin.RECONCILE})),
            SinkFilter(),
        ]


class TestSinkRoutesFromConfigFactories:
    def test_a_log_sink_is_built_by_the_log_factory(self) -> None:
        routes = routes_from_config().routes([log_config()])

        assert sink_names(routes) == (LOG_SINK_NAME,)

    def test_an_eventbridge_sink_is_built_by_the_eventbridge_factory_with_its_bus(
        self,
    ) -> None:
        routes = routes_from_config().routes([eventbridge_config(EVENTS_BUS)])

        assert sink_names(routes) == (f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",)

    def test_each_eventbridge_sink_receives_its_own_configuration(self) -> None:
        sinks = [eventbridge_config(EVENTS_BUS), eventbridge_config(AUDIT_BUS)]

        routes = routes_from_config().routes(sinks)

        assert sink_names(routes) == (
            f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",
            f"{EVENTBRIDGE_SINK_PREFIX}{AUDIT_BUS}",
        )

    def test_one_route_is_built_per_sink_in_configuration_order(self) -> None:
        sinks: list[SinkConfig] = [
            eventbridge_config(AUDIT_BUS),
            log_config(),
            eventbridge_config(EVENTS_BUS),
            log_config(),
        ]

        routes = routes_from_config().routes(sinks)

        assert sink_names(routes) == (
            f"{EVENTBRIDGE_SINK_PREFIX}{AUDIT_BUS}",
            LOG_SINK_NAME,
            f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",
            LOG_SINK_NAME,
        )

    def test_no_sinks_give_no_routes(self) -> None:
        assert routes_from_config().routes([]) == ()

    def test_the_eventbridge_factory_is_not_used_when_only_log_sinks_are_configured(
        self,
    ) -> None:
        builder = SinkRoutesFromConfig(log_sink, unexpected_eventbridge_sink)

        routes = builder.routes([log_config()])

        assert sink_names(routes) == (LOG_SINK_NAME,)

    def test_the_log_factory_is_not_used_when_only_eventbridge_sinks_are_configured(
        self,
    ) -> None:
        builder = SinkRoutesFromConfig(unexpected_log_sink, eventbridge_sink)

        routes = builder.routes([eventbridge_config(EVENTS_BUS)])

        assert sink_names(routes) == (f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",)


class TestSinkRouterFromConfig:
    def test_the_router_has_one_route_per_sink_with_its_filter(self) -> None:
        sinks: list[SinkConfig] = [
            log_config(),
            eventbridge_config(EVENTS_BUS, {"events": ["PartitionAvailable"]}),
        ]

        router = routes_from_config().router(sinks)

        assert [(route.sink.name, route.filter) for route in router.routes] == [
            (LOG_SINK_NAME, SinkFilter()),
            (
                f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",
                SinkFilter(event_types=frozenset({EventType.PARTITION_AVAILABLE})),
            ),
        ]

    def test_no_sinks_give_a_router_without_routes_that_publishes_nothing(
        self,
    ) -> None:
        router = routes_from_config().router([])

        result = router.publish([make_envelope("a")])

        assert router.routes == ()
        assert result == PublishResult()

    def test_the_router_delivers_each_envelope_to_the_sinks_whose_filter_matches(
        self,
    ) -> None:
        sinks: list[SinkConfig] = [
            log_config(),
            eventbridge_config(
                EVENTS_BUS,
                {"events": ["PartitionAvailable"], "modes": ["active"]},
            ),
        ]
        router = routes_from_config().router(sinks)

        router.publish(
            [
                make_envelope("available-active"),
                make_envelope("available-shadow", mode=TableMode.SHADOW),
                make_envelope("violation-active", EventType.LAYOUT_VIOLATION),
            ]
        )

        log_route, eventbridge_route = router.routes
        assert published_ids(log_route) == (
            "available-active",
            "available-shadow",
            "violation-active",
        )
        assert published_ids(eventbridge_route) == ("available-active",)

    def test_a_sink_built_from_config_reports_its_failed_ids(self) -> None:
        builder = SinkRoutesFromConfig(failing_log_sink, eventbridge_sink)
        router = builder.router([log_config(), eventbridge_config()])

        result = router.publish([make_envelope("a"), make_envelope("b")])

        assert result == PublishResult(frozenset({"a", "b"}))

    def test_the_failure_listener_is_passed_through_to_the_router(self) -> None:
        failure_log = FailureLog()
        error = BusUnreachable("no route to bus")
        builder = SinkRoutesFromConfig(raising_log_sink_for(error), eventbridge_sink)
        router = builder.router([log_config()], on_sink_failure=failure_log.record)

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))
        assert failure_log.failures == ((LOG_SINK_NAME, error),)

    def test_a_listener_that_is_falsy_before_any_failure_is_still_passed_through(
        self,
    ) -> None:
        listener = CountingFailureListener()
        error = BusUnreachable("no route to bus")
        builder = SinkRoutesFromConfig(raising_log_sink_for(error), eventbridge_sink)
        router = builder.router([log_config()], on_sink_failure=listener)

        router.publish([make_envelope("a")])

        assert listener.failures == ((LOG_SINK_NAME, error),)

    def test_without_a_listener_a_raising_sink_is_still_contained(self) -> None:
        builder = SinkRoutesFromConfig(
            raising_log_sink_for(RuntimeError("boom")), eventbridge_sink
        )
        router = builder.router([log_config(), eventbridge_config()])

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))

    def test_a_raising_sink_does_not_stop_the_other_configured_sinks(self) -> None:
        builder = SinkRoutesFromConfig(
            raising_log_sink_for(RuntimeError("boom")), eventbridge_sink
        )
        router = builder.router([log_config(), eventbridge_config()])

        router.publish([make_envelope("a")])

        _log_route, eventbridge_route = router.routes
        assert published_ids(eventbridge_route) == ("a",)


class TestSinkRoutesFromLoadedConfig:
    def test_builds_routes_from_the_sinks_of_a_parsed_document(self) -> None:
        document: dict[str, object] = {
            "version": 1,
            "deployment": DEPLOYMENT,
            "defaults": {"database": DATABASE},
            "tables": [
                {
                    "name": "inventory",
                    "location": "s3://example-lake/lake/inventory/",
                    "format": {"type": "parquet"},
                }
            ],
            "sinks": [
                {"type": "log"},
                {
                    "type": "eventbridge",
                    "busName": EVENTS_BUS,
                    "filter": {
                        "events": ["PartitionAvailable", "SchemaChanged"],
                        "origins": ["notification", "reconcile"],
                        "modes": ["active"],
                    },
                },
            ],
        }
        config = ConfigLoader().parse(json.dumps(document))

        routes = routes_from_config().routes(config.sinks)

        assert [(route.sink.name, route.filter) for route in routes] == [
            (LOG_SINK_NAME, SinkFilter()),
            (
                f"{EVENTBRIDGE_SINK_PREFIX}{EVENTS_BUS}",
                SinkFilter(
                    event_types=frozenset(
                        {EventType.PARTITION_AVAILABLE, EventType.SCHEMA_CHANGED}
                    ),
                    origins=frozenset(
                        {EventOrigin.NOTIFICATION, EventOrigin.RECONCILE}
                    ),
                    modes=frozenset({TableMode.ACTIVE}),
                ),
            ),
        ]

    def test_an_explicitly_empty_sinks_list_builds_a_router_without_routes(
        self,
    ) -> None:
        document: dict[str, object] = {
            "version": 1,
            "deployment": DEPLOYMENT,
            "defaults": {"database": DATABASE},
            "tables": [
                {
                    "name": "inventory",
                    "location": "s3://example-lake/lake/inventory/",
                    "format": {"type": "parquet"},
                }
            ],
            "sinks": [],
        }
        config = ConfigLoader().parse(json.dumps(document))

        router = routes_from_config().router(config.sinks)

        assert router.routes == ()
        assert router.publish([make_envelope("a")]) == PublishResult()

    def test_a_document_without_sinks_builds_one_unfiltered_log_route(self) -> None:
        config = parsed_config()

        router = routes_from_config().router(config.sinks)

        assert [(route.sink.name, route.filter) for route in router.routes] == [
            (LOG_SINK_NAME, SinkFilter())
        ]

    def test_a_router_from_a_parsed_document_delivers_to_the_sinks_whose_filter_matches(
        self,
    ) -> None:
        config = parsed_config(
            [
                {"type": "log", "filter": {"modes": ["shadow"]}},
                {
                    "type": "eventbridge",
                    "busName": EVENTS_BUS,
                    "filter": {"events": ["LayoutViolation"], "origins": ["reconcile"]},
                },
                {"type": "eventbridge", "busName": AUDIT_BUS},
            ]
        )
        router = routes_from_config().router(config.sinks)

        router.publish(
            [
                make_envelope("available-active"),
                make_envelope("available-shadow", mode=TableMode.SHADOW),
                make_envelope(
                    "violation-reconcile",
                    EventType.LAYOUT_VIOLATION,
                    EventOrigin.RECONCILE,
                ),
                make_envelope("violation-notification", EventType.LAYOUT_VIOLATION),
            ]
        )

        shadow_route, violations_route, audit_route = router.routes
        assert published_ids(shadow_route) == ("available-shadow",)
        assert published_ids(violations_route) == ("violation-reconcile",)
        assert published_ids(audit_route) == (
            "available-active",
            "available-shadow",
            "violation-reconcile",
            "violation-notification",
        )

    def test_a_router_from_a_parsed_document_reports_the_failures_of_its_sinks(
        self,
    ) -> None:
        failure_log = FailureLog()
        error = BusUnreachable("no route to bus")
        builder = SinkRoutesFromConfig(raising_log_sink_for(error), eventbridge_sink)
        config = parsed_config(
            [
                {"type": "log", "filter": {"events": ["LayoutViolation"]}},
                {"type": "eventbridge", "busName": EVENTS_BUS},
            ]
        )
        router = builder.router(config.sinks, on_sink_failure=failure_log.record)

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"violation-1"}))
        assert failure_log.failures == ((LOG_SINK_NAME, error),)
