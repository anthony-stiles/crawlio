import json
import logging
from dataclasses import replace

import pytest
from botocore.stub import Stubber
from crawlio.adapters.memory.clock import ManualClock
from crawlio.domain.events import Envelope
from crawlio.handlers.aws_runtime import (
    EVENTS_LOGGER_NAME,
    AwsClients,
    AwsPorts,
    AwsSinkFactories,
)
from mypy_boto3_events import EventBridgeClient

from .aws_fixtures import new_session, runtime_settings, stray_object_envelope
from .runtime_fixtures import (
    BUS_NAME,
    NOW,
    OTHER_BUS_NAME,
    event_bus_config,
    log_sink_config,
)

EVENT_SOURCE = "crawlio"
COMPACT_JSON_SEPARATORS = (",", ":")


def compact_json(envelope: Envelope) -> str:
    return json.dumps(envelope.to_dict(), separators=COMPACT_JSON_SEPARATORS)


def put_events_request(envelope: Envelope, bus_name: str) -> dict[str, object]:
    entry = {
        "Source": EVENT_SOURCE,
        "DetailType": envelope.type.value,
        "Detail": compact_json(envelope),
        "EventBusName": bus_name,
    }

    return {"Entries": [entry]}


def accepted_put_events_response() -> dict[str, object]:
    return {"FailedEntryCount": 0, "Entries": [{"EventId": "event-1"}]}


def events_logger_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == EVENTS_LOGGER_NAME
    ]


@pytest.fixture
def events_client() -> EventBridgeClient:
    return new_session().client("events")


@pytest.fixture
def stubber(events_client: EventBridgeClient) -> Stubber:
    return Stubber(events_client)


class SinkFactoriesBehaviour:
    @pytest.fixture
    def factories(self, events_client: EventBridgeClient) -> AwsSinkFactories:
        raise NotImplementedError

    def test_logs_published_envelopes_to_the_events_logger(
        self, factories: AwsSinkFactories, caplog: pytest.LogCaptureFixture
    ) -> None:
        envelope = stray_object_envelope()
        sink = factories.log_sink(log_sink_config())

        with caplog.at_level(logging.INFO, logger=EVENTS_LOGGER_NAME):
            result = sink.publish([envelope])

        assert events_logger_messages(caplog) == [compact_json(envelope)]
        assert result.all_accepted

    def test_names_the_log_sink_log(self, factories: AwsSinkFactories) -> None:
        sink = factories.log_sink(log_sink_config())

        assert sink.name == "log"

    @pytest.mark.parametrize("bus_name", [BUS_NAME, OTHER_BUS_NAME])
    def test_names_the_eventbridge_sink_after_its_bus(
        self, factories: AwsSinkFactories, bus_name: str
    ) -> None:
        sink = factories.eventbridge_sink(event_bus_config(bus_name))

        assert sink.name == f"eventbridge:{bus_name}"

    @pytest.mark.parametrize("bus_name", [BUS_NAME, OTHER_BUS_NAME])
    def test_puts_events_on_the_bus_of_the_eventbridge_sink(
        self, factories: AwsSinkFactories, stubber: Stubber, bus_name: str
    ) -> None:
        envelope = stray_object_envelope()
        sink = factories.eventbridge_sink(event_bus_config(bus_name))
        stubber.add_response(
            "put_events",
            accepted_put_events_response(),
            put_events_request(envelope, bus_name),
        )

        with stubber:
            result = sink.publish([envelope])

        assert result.all_accepted
        stubber.assert_no_pending_responses()


class TestAwsSinkFactoriesOverAnEventsClient(SinkFactoriesBehaviour):
    @pytest.fixture
    def factories(self, events_client: EventBridgeClient) -> AwsSinkFactories:
        return AwsSinkFactories.over(events_client)


class TestAwsPortsSinkFactories(SinkFactoriesBehaviour):
    @pytest.fixture
    def factories(self, events_client: EventBridgeClient) -> AwsSinkFactories:
        clients = replace(AwsClients.from_session(new_session()), events=events_client)
        ports = AwsPorts(clients, runtime_settings(), ManualClock(NOW)).ports()

        return AwsSinkFactories(ports.log_sink, ports.eventbridge_sink)


class TestAwsSinkFactoriesOverSeveralClients:
    def test_publishes_through_the_client_each_factory_set_was_built_over(
        self,
    ) -> None:
        first_client = new_session().client("events")
        second_client = new_session().client("events")
        first_stubber, second_stubber = Stubber(first_client), Stubber(second_client)
        envelope = stray_object_envelope()
        first = AwsSinkFactories.over(first_client)
        second = AwsSinkFactories.over(second_client)
        for stubber, bus_name in (
            (first_stubber, BUS_NAME),
            (second_stubber, OTHER_BUS_NAME),
        ):
            stubber.add_response(
                "put_events",
                accepted_put_events_response(),
                put_events_request(envelope, bus_name),
            )

        with first_stubber, second_stubber:
            first_result = first.eventbridge_sink(event_bus_config(BUS_NAME)).publish(
                [envelope]
            )
            second_result = second.eventbridge_sink(
                event_bus_config(OTHER_BUS_NAME)
            ).publish([envelope])

        assert first_result.all_accepted
        assert second_result.all_accepted
        first_stubber.assert_no_pending_responses()
        second_stubber.assert_no_pending_responses()
