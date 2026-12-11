import pytest
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.sink_router import SinkFilter, SinkRoute, SinkRouter
from crawlio.domain.contract import TableMode
from crawlio.domain.events import EventType
from crawlio.ports.event_sink import PublishResult

from .sink_router_fixtures import (
    BusUnreachable,
    FailureLog,
    Happenings,
    ListenerUnavailable,
    NotingFailureListener,
    NotingRaisingSink,
    NotingSink,
    RaisingFailureLog,
    RaisingListener,
    RaisingSink,
    event_type_filter,
    ids_of,
    make_envelope,
)


class TestSinkRouterRaisingSinks:
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ValueError("bad payload"), id="value-error"),
            pytest.param(RuntimeError("bus unreachable"), id="runtime-error"),
            pytest.param(ConnectionResetError("reset by peer"), id="os-error"),
            pytest.param(BusUnreachable("no route to bus"), id="custom-error"),
        ],
    )
    def test_a_raising_sink_fails_every_id_it_was_sent_without_propagating(
        self, error: Exception
    ) -> None:
        router = SinkRouter([SinkRoute(RaisingSink("broken", error))])

        result = router.publish([make_envelope("a"), make_envelope("b")])

        assert result == PublishResult(frozenset({"a", "b"}))

    def test_a_raising_sink_notifies_the_listener_with_its_name_and_the_error(
        self,
    ) -> None:
        failure_log = FailureLog()
        error = BusUnreachable("no route to bus")
        router = SinkRouter(
            [SinkRoute(RaisingSink("broken", error))],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a"), make_envelope("b"), make_envelope("c")])

        assert failure_log.failures == (("broken", error),)

    def test_a_raising_sink_does_not_stop_the_other_routes(self) -> None:
        before = RecordingSink("before")
        after = RecordingSink("after")
        router = SinkRouter(
            [
                SinkRoute(before),
                SinkRoute(RaisingSink("broken", RuntimeError("boom"))),
                SinkRoute(after),
            ]
        )

        router.publish([make_envelope("a"), make_envelope("b")])

        assert ids_of(before.published) == ("a", "b")
        assert ids_of(after.published) == ("a", "b")

    def test_a_raising_listener_does_not_stop_the_routes_after_the_raising_sink(
        self,
    ) -> None:
        healthy = RecordingSink("healthy")
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("broken", RuntimeError("boom"))),
                SinkRoute(healthy),
            ],
            on_sink_failure=RaisingListener(ListenerUnavailable("no logger")).record,
        )

        with pytest.raises(ListenerUnavailable):
            router.publish([make_envelope("a"), make_envelope("b")])

        assert ids_of(healthy.published) == ("a", "b")

    def test_every_route_is_attempted_before_the_listener_hears_of_any_failure(
        self,
    ) -> None:
        happenings = Happenings()
        listener = NotingFailureListener(happenings)
        first_error = RuntimeError("first boom")
        second_error = ValueError("second boom")
        router = SinkRouter(
            [
                SinkRoute(NotingRaisingSink("first", first_error, happenings)),
                SinkRoute(NotingRaisingSink("second", second_error, happenings)),
            ],
            on_sink_failure=listener.record,
        )

        router.publish([make_envelope("a")])

        assert happenings.entries == (
            "attempted first",
            "attempted second",
            "notified first",
            "notified second",
        )
        assert listener.failures == (
            ("first", first_error),
            ("second", second_error),
        )

    def test_a_raising_sink_only_fails_the_ids_its_filter_let_through(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("broken", RuntimeError("boom")),
                    event_type_filter(EventType.LAYOUT_VIOLATION),
                )
            ]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"violation-1"}))

    def test_a_raising_sink_with_nothing_to_send_is_not_called(self) -> None:
        failure_log = FailureLog()
        router = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("broken", RuntimeError("boom")),
                    event_type_filter(EventType.LAYOUT_VIOLATION),
                )
            ],
            on_sink_failure=failure_log.record,
        )

        result = router.publish([make_envelope("available-1")])

        assert result == PublishResult()
        assert failure_log.failures == ()

    def test_each_raising_sink_notifies_the_listener_once_in_route_order(self) -> None:
        failure_log = FailureLog()
        first_error = RuntimeError("first boom")
        second_error = ValueError("second boom")
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("first", first_error)),
                SinkRoute(RaisingSink("second", second_error)),
            ],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a")])

        assert failure_log.failures == (
            ("first", first_error),
            ("second", second_error),
        )

    def test_failures_of_raising_and_failing_sinks_are_united(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("broken", RuntimeError("boom")),
                    event_type_filter(EventType.LAYOUT_VIOLATION),
                ),
                SinkRoute(FailingSink.failing({"available-1"}, name="flaky")),
            ]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"available-1", "violation-1"}))

    def test_an_id_sent_to_a_raising_route_stays_failed_when_another_route_accepts_it(
        self,
    ) -> None:
        accepting = RecordingSink("accepting")
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("broken", RuntimeError("boom"))),
                SinkRoute(accepting),
            ]
        )

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))
        assert ids_of(accepting.published) == ("a",)

    def test_an_id_sent_to_a_raising_route_stays_failed_when_an_earlier_route_accepted_it(
        self,
    ) -> None:
        accepting = RecordingSink("accepting")
        router = SinkRouter(
            [
                SinkRoute(accepting),
                SinkRoute(RaisingSink("broken", RuntimeError("boom"))),
            ]
        )

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))
        assert ids_of(accepting.published) == ("a",)

    def test_without_a_listener_a_raising_sink_is_still_contained(self) -> None:
        router = SinkRouter([SinkRoute(RaisingSink("broken", RuntimeError("boom")))])

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))

    def test_an_interrupt_raised_by_a_sink_is_not_swallowed(self) -> None:
        router = SinkRouter([SinkRoute(RaisingSink("broken", KeyboardInterrupt()))])

        with pytest.raises(KeyboardInterrupt):
            router.publish([make_envelope("a")])


class TestSinkRouterFailureNotifications:
    def test_raising_sinks_are_notified_in_route_order_whatever_their_names(
        self,
    ) -> None:
        failure_log = FailureLog()
        zulu_error = RuntimeError("zulu boom")
        alpha_error = ValueError("alpha boom")
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("zulu", zulu_error)),
                SinkRoute(RecordingSink("healthy")),
                SinkRoute(RaisingSink("alpha", alpha_error)),
            ],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a")])

        assert failure_log.failures == (("zulu", zulu_error), ("alpha", alpha_error))

    def test_a_healthy_route_between_raising_routes_is_attempted_before_any_notification(
        self,
    ) -> None:
        happenings = Happenings()
        listener = NotingFailureListener(happenings)
        router = SinkRouter(
            [
                SinkRoute(NotingRaisingSink("first", RuntimeError("1"), happenings)),
                SinkRoute(NotingSink("healthy", happenings)),
                SinkRoute(NotingRaisingSink("last", ValueError("2"), happenings)),
            ],
            on_sink_failure=listener.record,
        )

        router.publish([make_envelope("a")])

        assert happenings.entries == (
            "attempted first",
            "attempted healthy",
            "attempted last",
            "notified first",
            "notified last",
        )

    def test_a_listener_raising_on_the_first_notification_propagates_after_every_route_was_attempted(
        self,
    ) -> None:
        happenings = Happenings()
        listener_error = ListenerUnavailable("no logger")
        router = SinkRouter(
            [
                SinkRoute(NotingRaisingSink("first", RuntimeError("1"), happenings)),
                SinkRoute(NotingRaisingSink("second", ValueError("2"), happenings)),
                SinkRoute(NotingSink("healthy", happenings)),
            ],
            on_sink_failure=RaisingListener(listener_error).record,
        )

        with pytest.raises(ListenerUnavailable) as raised:
            router.publish([make_envelope("a")])

        assert raised.value is listener_error
        assert happenings.entries == (
            "attempted first",
            "attempted second",
            "attempted healthy",
        )

    def test_a_listener_raising_on_a_notification_ends_the_notifications_after_it(
        self,
    ) -> None:
        first_error = RuntimeError("first boom")
        listener = RaisingFailureLog(ListenerUnavailable("no logger"))
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("first", first_error)),
                SinkRoute(RaisingSink("second", ValueError("second boom"))),
            ],
            on_sink_failure=listener.record,
        )

        with pytest.raises(ListenerUnavailable):
            router.publish([make_envelope("a")])

        assert listener.failures == (("first", first_error),)

    def test_two_raising_sinks_sharing_a_name_are_each_notified_with_their_own_error(
        self,
    ) -> None:
        failure_log = FailureLog()
        first_error = RuntimeError("first boom")
        second_error = ValueError("second boom")
        router = SinkRouter(
            [
                SinkRoute(RaisingSink("bus", first_error)),
                SinkRoute(RaisingSink("bus", second_error)),
            ],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a")])

        assert failure_log.failures == (("bus", first_error), ("bus", second_error))

    def test_only_raising_sinks_notify_the_listener_when_other_sinks_report_failed_ids(
        self,
    ) -> None:
        failure_log = FailureLog()
        error = BusUnreachable("no route to bus")
        router = SinkRouter(
            [
                SinkRoute(FailingSink.failing({"a"}, name="flaky")),
                SinkRoute(RaisingSink("broken", error)),
                SinkRoute(FailingSink.failing_all("down")),
            ],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a"), make_envelope("b")])

        assert failure_log.failures == (("broken", error),)

    def test_a_duplicated_envelope_fails_and_notifies_once_for_a_raising_sink(
        self,
    ) -> None:
        failure_log = FailureLog()
        error = BusUnreachable("no route to bus")
        router = SinkRouter(
            [SinkRoute(RaisingSink("broken", error))],
            on_sink_failure=failure_log.record,
        )

        result = router.publish(
            [make_envelope("a"), make_envelope("a"), make_envelope("b")]
        )

        assert result == PublishResult(frozenset({"a", "b"}))
        assert failure_log.failures == (("broken", error),)

    def test_publishing_nothing_neither_calls_raising_sinks_nor_notifies_the_listener(
        self,
    ) -> None:
        listener = RaisingFailureLog(ListenerUnavailable("no logger"))
        router = SinkRouter(
            [SinkRoute(RaisingSink("broken", RuntimeError("boom")))],
            on_sink_failure=listener.record,
        )

        result = router.publish([])

        assert result == PublishResult()
        assert listener.failures == ()


class TestSinkRouterUnitedFailures:
    def test_a_partial_failure_and_a_raise_on_the_same_id_report_it_once(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(
                    FailingSink.failing({"available-1", "violation-1"}, name="flaky")
                ),
                SinkRoute(
                    RaisingSink("broken", RuntimeError("boom")),
                    event_type_filter(EventType.LAYOUT_VIOLATION),
                ),
            ]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("available-2"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
                make_envelope("violation-2", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(
            frozenset({"available-1", "violation-1", "violation-2"})
        )

    def test_overlapping_routes_fail_only_the_envelopes_the_raising_route_was_sent(
        self,
    ) -> None:
        violations = RecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("shadow-bus", RuntimeError("boom")),
                    SinkFilter(modes=frozenset({TableMode.SHADOW})),
                ),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        result = router.publish(
            [
                make_envelope("available-shadow", mode=TableMode.SHADOW),
                make_envelope(
                    "violation-shadow",
                    EventType.LAYOUT_VIOLATION,
                    mode=TableMode.SHADOW,
                ),
                make_envelope("violation-active", EventType.LAYOUT_VIOLATION),
                make_envelope("available-active"),
            ]
        )

        assert result == PublishResult(
            frozenset({"available-shadow", "violation-shadow"})
        )
        assert ids_of(violations.published) == ("violation-shadow", "violation-active")
