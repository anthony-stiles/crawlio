from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.domain.events import EventType
from crawlio.ports.event_sink import PublishResult

from .sink_router_fixtures import (
    FailureLog,
    MisreportingSink,
    event_type_filter,
    ids_of,
    make_envelope,
)


class TestSinkRouterFailures:
    def test_a_sink_reporting_some_failed_ids_fails_only_those_ids(self) -> None:
        sink = FailingSink.failing({"b"}, name="flaky")
        router = SinkRouter([SinkRoute(sink)])

        result = router.publish(
            [make_envelope("a"), make_envelope("b"), make_envelope("c")]
        )

        assert result == PublishResult(frozenset({"b"}))
        assert not result.all_accepted
        assert ids_of(sink.published) == ("a", "c")

    def test_a_sink_failing_everything_fails_every_id_it_was_sent(self) -> None:
        router = SinkRouter([SinkRoute(FailingSink.failing_all("down"))])

        result = router.publish([make_envelope("a"), make_envelope("b")])

        assert result == PublishResult(frozenset({"a", "b"}))

    def test_a_failing_sink_only_fails_the_ids_its_filter_let_through(self) -> None:
        down = FailingSink.failing_all("down")
        router = SinkRouter(
            [SinkRoute(down, event_type_filter(EventType.LAYOUT_VIOLATION))]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"violation-1"}))

    def test_every_route_is_attempted_after_an_earlier_route_reports_failures(
        self,
    ) -> None:
        later = RecordingSink("later")
        router = SinkRouter(
            [SinkRoute(FailingSink.failing_all("down")), SinkRoute(later)]
        )

        router.publish([make_envelope("a"), make_envelope("b")])

        assert ids_of(later.published) == ("a", "b")

    def test_failures_of_different_routes_are_united(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(FailingSink.failing({"a"}, name="first")),
                SinkRoute(FailingSink.failing({"c"}, name="second")),
            ]
        )

        result = router.publish(
            [make_envelope("a"), make_envelope("b"), make_envelope("c")]
        )

        assert result == PublishResult(frozenset({"a", "c"}))

    def test_overlapping_failures_are_united_without_repeats(self) -> None:
        router = SinkRouter(
            [
                SinkRoute(FailingSink.failing({"a", "b"}, name="first")),
                SinkRoute(FailingSink.failing({"b", "c"}, name="second")),
            ]
        )

        result = router.publish(
            [make_envelope("a"), make_envelope("b"), make_envelope("c")]
        )

        assert result == PublishResult(frozenset({"a", "b", "c"}))

    def test_an_id_failing_in_one_route_stays_failed_when_another_route_accepts_it(
        self,
    ) -> None:
        accepting = RecordingSink("accepting")
        router = SinkRouter(
            [SinkRoute(FailingSink.failing({"a"}, name="flaky")), SinkRoute(accepting)]
        )

        result = router.publish([make_envelope("a")])

        assert result == PublishResult(frozenset({"a"}))
        assert ids_of(accepting.published) == ("a",)

    def test_an_id_failing_in_a_later_route_stays_failed_when_an_earlier_route_accepted_it(
        self,
    ) -> None:
        accepting = RecordingSink("accepting")
        router = SinkRouter(
            [SinkRoute(accepting), SinkRoute(FailingSink.failing({"a"}, name="flaky"))]
        )

        result = router.publish([make_envelope("a"), make_envelope("b")])

        assert result == PublishResult(frozenset({"a"}))
        assert ids_of(accepting.published) == ("a", "b")

    def test_a_filtered_sink_failing_a_subset_fails_only_that_subset_of_what_it_was_sent(
        self,
    ) -> None:
        flaky = FailingSink.failing({"available-2"}, name="flaky")
        router = SinkRouter(
            [SinkRoute(flaky, event_type_filter(EventType.PARTITION_AVAILABLE))]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("available-2"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"available-2"}))
        assert ids_of(flaky.published) == ("available-1",)

    def test_a_partially_failing_sink_is_sent_each_duplicated_id_once(self) -> None:
        flaky = FailingSink.failing({"b"}, name="flaky")
        router = SinkRouter([SinkRoute(flaky)])

        result = router.publish(
            [make_envelope("a"), make_envelope("b"), make_envelope("b")]
        )

        assert result == PublishResult(frozenset({"b"}))
        assert ids_of(flaky.published) == ("a",)

    def test_the_result_is_all_accepted_when_no_sink_reports_a_failure(self) -> None:
        router = SinkRouter(
            [SinkRoute(RecordingSink("first")), SinkRoute(RecordingSink("second"))]
        )

        result = router.publish([make_envelope("a")])

        assert result == PublishResult()
        assert result.all_accepted

    def test_an_id_reported_failed_by_a_sink_that_never_received_it_is_ignored(
        self,
    ) -> None:
        misreporting = MisreportingSink(
            "misreporting", frozenset({"violation-1", "never-published"})
        )
        violations = RecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(
                    misreporting, event_type_filter(EventType.PARTITION_AVAILABLE)
                ),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult()

    def test_only_the_reported_ids_that_were_actually_sent_fail(self) -> None:
        misreporting = MisreportingSink(
            "misreporting", frozenset({"available-1", "violation-1"})
        )
        violations = RecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(
                    misreporting, event_type_filter(EventType.PARTITION_AVAILABLE)
                ),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        result = router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert result == PublishResult(frozenset({"available-1"}))

    def test_reported_failures_do_not_notify_the_failure_listener(self) -> None:
        failure_log = FailureLog()
        router = SinkRouter(
            [SinkRoute(FailingSink.failing_all("down"))],
            on_sink_failure=failure_log.record,
        )

        router.publish([make_envelope("a")])

        assert failure_log.failures == ()

    def test_a_fully_accepted_publish_does_not_notify_the_failure_listener(
        self,
    ) -> None:
        failure_log = FailureLog()
        router = SinkRouter(
            [SinkRoute(RecordingSink("healthy"))], on_sink_failure=failure_log.record
        )

        router.publish([make_envelope("a")])

        assert failure_log.failures == ()
