from collections.abc import Sequence

from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.sink_router import SinkDelivery, SinkRoute, SinkRouter
from crawlio.domain.events import Envelope, EventType
from crawlio.ports.event_sink import PublishResult

from .sink_router_fixtures import (
    CallRecordingSink,
    CountingFailureListener,
    RaisingSink,
    event_type_filter,
    make_envelope,
)


class BusUnreachableOnce:
    def __init__(self, name: str, error: Exception) -> None:
        self._name = name
        self._error = error
        self._has_failed = False
        self.accepted: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        if not self._has_failed:
            self._has_failed = True
            raise self._error
        self.accepted.extend(envelope.id for envelope in envelopes)

        return PublishResult()


class TestRoutedDeliveries:
    def test_reports_one_delivery_per_route_in_route_order(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(RecordingSink("alpha")),
                SinkRoute(FailingSink.failing({"a"}, name="beta")),
                SinkRoute(RecordingSink("gamma")),
            ]
        )

        published = router.publish_detailed([make_envelope("a"), make_envelope("b")])

        assert published.deliveries == (
            SinkDelivery("alpha", frozenset()),
            SinkDelivery("beta", frozenset({"a"})),
            SinkDelivery("gamma", frozenset()),
        )

    def test_reports_a_delivery_without_failures_for_a_route_that_was_not_called(
        self,
    ) -> None:
        idle = CallRecordingSink("idle")
        router = SinkRouter(
            [
                SinkRoute(idle, event_type_filter(EventType.LAYOUT_VIOLATION)),
                SinkRoute(RecordingSink("busy")),
            ]
        )

        published = router.publish_detailed([make_envelope("a")])

        assert idle.calls == ()
        assert published.deliveries == (
            SinkDelivery("idle", frozenset()),
            SinkDelivery("busy", frozenset()),
        )

    def test_reports_the_sent_ids_and_the_raised_error_for_a_raising_route(
        self,
    ) -> None:
        error = RuntimeError("bus unreachable")
        router = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("bus", error),
                    event_type_filter(EventType.PARTITION_AVAILABLE),
                )
            ]
        )

        published = router.publish_detailed(
            [
                make_envelope("a"),
                make_envelope("b", EventType.LAYOUT_VIOLATION),
                make_envelope("c"),
            ]
        )

        assert published.deliveries == (
            SinkDelivery("bus", frozenset({"a", "c"}), error),
        )
        assert published.deliveries[0].error is error

    def test_reports_no_error_for_a_route_that_only_reported_failed_ids(self) -> None:
        router = SinkRouter([SinkRoute(FailingSink.failing_all("bus"))])

        published = router.publish_detailed([make_envelope("a")])

        assert published.deliveries[0].error is None


class TestRouterAfterASinkRecovers:
    def test_a_sink_that_raised_once_is_attempted_again_and_accepts_the_next_publish(
        self,
    ) -> None:
        sink = BusUnreachableOnce("bus", RuntimeError("bus unreachable"))
        listener = CountingFailureListener()
        router = SinkRouter([SinkRoute(sink)], listener)

        first = router.publish([make_envelope("a")])
        second = router.publish([make_envelope("a")])

        assert first.failed_ids == frozenset({"a"})
        assert second.failed_ids == frozenset()
        assert sink.accepted == ["a"]
        assert len(listener) == 1
