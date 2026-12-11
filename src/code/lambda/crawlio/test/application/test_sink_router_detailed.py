from collections.abc import Callable, Sequence
from dataclasses import dataclass

import pytest
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.event_delivery import EventDelivery
from crawlio.application.sink_router import SinkRoute, SinkRouter
from crawlio.domain.events import Envelope, EnvelopeFactory, EventType
from crawlio.ports.errors import OperatorActionRequired, TransientError

from .application_fixtures import CRAWLIO_VERSION, DEPLOYMENT
from .sink_router_fixtures import (
    BusUnreachable,
    CallRecordingSink,
    CountingFailureListener,
    MisreportingSink,
    RaisingSink,
    event_type_filter,
    make_envelope,
)

AVAILABLE = make_envelope("available-1")
OTHER_AVAILABLE = make_envelope("available-2")
VIOLATION = make_envelope("violation-1", EventType.LAYOUT_VIOLATION)
REJECTION = make_envelope("rejection-1", EventType.OBJECT_REJECTED)
EVERYTHING = (AVAILABLE, OTHER_AVAILABLE, VIOLATION, REJECTION)
ALL_IDS = frozenset(envelope.id for envelope in EVERYTHING)
SLOW_DOWN = TransientError("sink.publish", "SlowDown")
ACCESS_DENIED = OperatorActionRequired("sink.publish", "AccessDenied")


@dataclass(frozen=True, slots=True)
class Topology:
    routes: Callable[[], list[SinkRoute]]
    envelopes: Sequence[Envelope]


def ids(*envelopes: Envelope) -> frozenset[str]:
    return frozenset(envelope.id for envelope in envelopes)


TOPOLOGIES = pytest.mark.parametrize(
    "topology",
    [
        pytest.param(
            Topology(lambda: [SinkRoute(RecordingSink("bus"))], EVERYTHING),
            id="healthy",
        ),
        pytest.param(
            Topology(lambda: [SinkRoute(RaisingSink("bus", SLOW_DOWN))], EVERYTHING),
            id="raising",
        ),
        pytest.param(
            Topology(lambda: [SinkRoute(FailingSink.failing_all("queue"))], EVERYTHING),
            id="rejecting",
        ),
        pytest.param(
            Topology(
                lambda: [
                    SinkRoute(
                        MisreportingSink("queue", frozenset({"available-1", "stray"}))
                    )
                ],
                EVERYTHING,
            ),
            id="misreporting",
        ),
        pytest.param(
            Topology(
                lambda: [
                    SinkRoute(
                        RaisingSink("bus", ACCESS_DENIED),
                        event_type_filter(EventType.LAYOUT_VIOLATION),
                    ),
                    SinkRoute(RecordingSink("archive")),
                ],
                (AVAILABLE,),
            ),
            id="raising-sink-filtered-away",
        ),
        pytest.param(
            Topology(
                lambda: [
                    SinkRoute(RaisingSink("first", SLOW_DOWN)),
                    SinkRoute(RaisingSink("second", ACCESS_DENIED)),
                    SinkRoute(FailingSink.failing(["violation-1"], "queue")),
                ],
                (AVAILABLE, AVAILABLE, VIOLATION),
            ),
            id="several-failing-sinks-and-a-duplicate",
        ),
        pytest.param(Topology(lambda: [], EVERYTHING), id="no-routes"),
        pytest.param(
            Topology(lambda: [SinkRoute(RaisingSink("bus", SLOW_DOWN))], ()),
            id="nothing-to-publish",
        ),
    ],
)


class TestRoutedPublishAgainstPublish:
    @TOPOLOGIES
    def test_reports_the_same_failed_ids_as_publish(self, topology: Topology) -> None:
        detailed = SinkRouter(topology.routes()).publish_detailed(topology.envelopes)

        plain = SinkRouter(topology.routes()).publish(topology.envelopes)

        assert detailed.result == plain

    @TOPOLOGIES
    def test_makes_the_same_sink_calls_as_publish(self, topology: Topology) -> None:
        detailed_sink = CallRecordingSink("bus")
        plain_sink = CallRecordingSink("bus")

        SinkRouter([*topology.routes(), SinkRoute(detailed_sink)]).publish_detailed(
            topology.envelopes
        )
        SinkRouter([*topology.routes(), SinkRoute(plain_sink)]).publish(
            topology.envelopes
        )

        assert detailed_sink.calls == plain_sink.calls

    def test_tells_the_failure_listener_about_a_raising_sink_just_as_publish_does(
        self,
    ) -> None:
        detailed_listener = CountingFailureListener()
        plain_listener = CountingFailureListener()

        SinkRouter(
            [SinkRoute(RaisingSink("bus", SLOW_DOWN))], detailed_listener
        ).publish_detailed(EVERYTHING)
        SinkRouter([SinkRoute(RaisingSink("bus", SLOW_DOWN))], plain_listener).publish(
            EVERYTHING
        )

        assert (
            detailed_listener.failures
            == plain_listener.failures
            == (("bus", SLOW_DOWN),)
        )


class TestErrorsAffectingAnObject:
    def test_names_the_error_of_a_sink_that_raised_on_the_object(self) -> None:
        published = SinkRouter(
            [SinkRoute(RaisingSink("bus", ACCESS_DENIED))]
        ).publish_detailed([AVAILABLE])

        assert published.errors_affecting(ids(AVAILABLE)) == [ACCESS_DENIED]

    def test_names_nothing_for_an_object_the_raising_sink_was_never_sent(self) -> None:
        published = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("bus", ACCESS_DENIED),
                    event_type_filter(EventType.LAYOUT_VIOLATION),
                ),
                SinkRoute(RecordingSink("archive")),
            ]
        ).publish_detailed([AVAILABLE, VIOLATION])

        assert published.errors_affecting(ids(AVAILABLE)) == []
        assert published.errors_affecting(ids(VIOLATION)) == [ACCESS_DENIED]

    def test_names_nothing_for_a_sink_that_only_reported_the_failure(self) -> None:
        published = SinkRouter(
            [SinkRoute(FailingSink.failing_all("queue"))]
        ).publish_detailed([AVAILABLE])

        assert published.result.failed_ids == ids(AVAILABLE)
        assert published.errors_affecting(ids(AVAILABLE)) == []

    def test_names_nothing_for_ids_that_were_never_published(self) -> None:
        published = SinkRouter(
            [SinkRoute(RaisingSink("bus", ACCESS_DENIED))]
        ).publish_detailed([AVAILABLE])

        assert published.errors_affecting(frozenset({"unknown"})) == []
        assert published.errors_affecting(frozenset()) == []

    def test_names_every_raising_sink_in_route_order(self) -> None:
        published = SinkRouter(
            [
                SinkRoute(RaisingSink("first", SLOW_DOWN)),
                SinkRoute(RecordingSink("archive")),
                SinkRoute(RaisingSink("second", ACCESS_DENIED)),
                SinkRoute(RaisingSink("third", BusUnreachable("down"))),
            ]
        ).publish_detailed([AVAILABLE])

        errors = published.errors_affecting(ids(AVAILABLE))

        assert errors[:2] == [SLOW_DOWN, ACCESS_DENIED]
        assert isinstance(errors[2], BusUnreachable)
        assert len(errors) == 3

    def test_separates_the_errors_of_objects_that_met_different_sinks(self) -> None:
        published = SinkRouter(
            [
                SinkRoute(
                    RaisingSink("bus", SLOW_DOWN),
                    event_type_filter(EventType.PARTITION_AVAILABLE),
                ),
                SinkRoute(
                    RaisingSink("audit", ACCESS_DENIED),
                    event_type_filter(EventType.OBJECT_REJECTED),
                ),
            ]
        ).publish_detailed([AVAILABLE, REJECTION])

        assert published.errors_affecting(ids(AVAILABLE)) == [SLOW_DOWN]
        assert published.errors_affecting(ids(REJECTION)) == [ACCESS_DENIED]
        assert published.errors_affecting(ids(AVAILABLE, REJECTION)) == [
            SLOW_DOWN,
            ACCESS_DENIED,
        ]

    def test_names_a_sink_once_however_many_of_its_envelopes_failed(self) -> None:
        published = SinkRouter(
            [SinkRoute(RaisingSink("bus", ACCESS_DENIED))]
        ).publish_detailed([AVAILABLE, AVAILABLE, OTHER_AVAILABLE])

        assert published.errors_affecting(ALL_IDS) == [ACCESS_DENIED]


class TestEventDeliveryAgainstTheRouter:
    ENVELOPES = EnvelopeFactory(DEPLOYMENT, CRAWLIO_VERSION)

    def test_publishes_nothing_in_detail_without_calling_a_sink(self) -> None:
        sink = CallRecordingSink("bus")
        delivery = EventDelivery(SinkRouter([SinkRoute(sink)]), self.ENVELOPES)

        published = delivery.publish_detailed([])

        assert sink.calls == ()
        assert published.deliveries == ()
        assert published.result.failed_ids == frozenset()
        assert published.errors_affecting(ALL_IDS) == []

    @TOPOLOGIES
    def test_reports_in_detail_what_publish_reports(self, topology: Topology) -> None:
        detailed = EventDelivery(
            SinkRouter(topology.routes()), self.ENVELOPES
        ).publish_detailed(topology.envelopes)

        plain = EventDelivery(SinkRouter(topology.routes()), self.ENVELOPES).publish(
            topology.envelopes
        )

        assert detailed.result == plain

    def test_names_the_error_of_a_sink_that_raised_on_the_object(self) -> None:
        delivery = EventDelivery(
            SinkRouter([SinkRoute(RaisingSink("bus", ACCESS_DENIED))]), self.ENVELOPES
        )

        published = delivery.publish_detailed([AVAILABLE])

        assert published.errors_affecting(ids(AVAILABLE)) == [ACCESS_DENIED]
