import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Protocol, cast

import pytest
from botocore.client import ClientMeta
from botocore.exceptions import ClientError
from crawlio.adapters.aws.client_config import (
    ATTEMPTS_PER_CALL,
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    RETRY_MODE,
)
from crawlio.adapters.aws.deadline_guard import INVOCATION_RESERVE
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.deadline import ClockDeadline
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.identity import PartitionRef
from crawlio.domain.layout import S3Location
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import ClaimStatus, PartitionState, PartitionStatus
from crawlio.handlers.aws_runtime import AwsClients, AwsPorts
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.invocation_deadline import CurrentDeadline
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts
from crawlio.handlers.settings import RuntimeSettings
from crawlio.ports.errors import TransientError
from crawlio.ports.message_visibility import MessageHandle
from moto import mock_aws

from ..adapters.aws.conftest import RealAwsCallBlocked
from .aws_fixtures import (
    EXAMPLE_ACCESS_KEY_ID,
    BusInbox,
    CreatedClients,
    MotoLake,
    RequestedOperations,
    SignedRequests,
    SigningScope,
    new_session,
    runtime_settings,
    stray_object_envelope,
)
from .runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    OTHER_BUS_NAME,
    REGION_DIRECTORY,
    REGION_VALUES,
    bootstrapping_config,
    created_event,
    event_bus_config,
    log_sink_config,
)
from .sqs_fixtures import created_notification, sqs_event

OTHER_REGION = "eu-west-2"
SERVICE_NAMES = ["s3", "glue", "events", "dynamodb"]
CLIENT_SERVICE_IDS = ["dynamodb", "eventbridge", "glue", "s3", "sqs"]
SQS_SERVICE = "sqs"
INGEST_QUEUE_NAME = "example-ingest"
MESSAGE_BODY = "example-message-body"
UNKNOWN_RECEIPT_HANDLE = "handle-never-received"
UNKNOWN_MESSAGE_ID = "message-never-received"
MISSING_QUEUE_NAME = "example-missing"
MISSING_QUEUE_ARN = f"arn:aws:sqs:us-east-1:123456789012:{MISSING_QUEUE_NAME}"
MISSING_QUEUE_ERROR_CODE = "AWS.SimpleQueueService.NonExistentQueue"
INSTANTLY_VISIBLE = "0"
POSTPONEMENT_LOGGER_NAME = "crawlio.handlers.ingest_postponement"
POSTPONEMENT_NOT_CONFIRMED = "queue did not confirm the ingest postponement"
FIRST_RECEIPT = 1
POSTPONEMENT = timedelta(minutes=5)
EVENTS_LOGGER_NAME = "crawlio.events"
STATE_TABLE = "example-state"
OBJECTS_TABLE = "example-objects"
MISSING_TABLE = "example-missing-table"
MISSING_TABLE_ERROR_CODE = "ResourceNotFoundException"
LEASE = timedelta(minutes=15)
MISSING_BUS_NAME = "crawlio-missing-events"
ARCHIVE_NAME = "snapshots/example_db/inventory/change-1.json.gz"
ARCHIVED_BYTES = b"archived snapshot"
OTHER_ARCHIVE = S3Location("example-archive", "audit/crawlio/")
BUCKET_ROOT = S3Location(BUCKET, "")
PARTITION_KEYS = ("region",)
DEADLINE_OPERATION = "deadline"
NO_TIME = timedelta(0)
PLENTY_OF_TIME = timedelta(minutes=5)
ONE_MICROSECOND = timedelta(microseconds=1)
MANY_DEADLINES = 25


class CountingDeadline:
    def __init__(self, time_left: timedelta) -> None:
        self.time_left = time_left
        self.consultations = 0

    def remaining(self) -> timedelta:
        self.consultations += 1

        return self.time_left


def deadline_with(time_left: timedelta) -> ClockDeadline:
    return ClockDeadline(ManualClock(NOW), NOW + time_left)


def metadata_by_service(clients: AwsClients) -> dict[str, ClientMeta]:
    return {
        "s3": clients.s3.meta,
        "glue": clients.glue.meta,
        "events": clients.events.meta,
        "dynamodb": clients.dynamodb.meta.client.meta,
    }


def read_operations(clients: AwsClients) -> dict[str, Callable[[], object]]:
    return {
        "s3": clients.s3.list_buckets,
        "glue": clients.glue.get_databases,
        "events": clients.events.list_event_buses,
        "dynamodb": clients.dynamodb.meta.client.list_tables,
    }


class ConfiguredRetries(Protocol):
    retries: Mapping[str, str]


class ConfiguredClient(Protocol):
    retries: Mapping[str, object]
    connect_timeout: float
    read_timeout: float


def retry_settings(metadata: ClientMeta) -> Mapping[str, str]:
    return cast(ConfiguredRetries, metadata.config).retries


def configured_client(metadata: ClientMeta) -> ConfiguredClient:
    return cast(ConfiguredClient, metadata.config)


def aws_ports(settings: RuntimeSettings, clock: ManualClock) -> RuntimePorts:
    clients = AwsClients.from_session(new_session())

    return AwsPorts(clients, settings, clock).ports()


def registered_partition() -> PartitionState:
    partition = PartitionRef(INVENTORY_REF, PARTITION_KEYS, REGION_VALUES)

    return PartitionState(
        partition, PartitionStatus.REGISTERED, REGION_DIRECTORY, None, NOW
    )


def events_logger_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == EVENTS_LOGGER_NAME
    ]


@pytest.fixture
def settings() -> RuntimeSettings:
    return replace(
        runtime_settings(), state_table=STATE_TABLE, objects_table=OBJECTS_TABLE
    )


@pytest.fixture
def lake(settings: RuntimeSettings) -> Iterator[MotoLake]:
    with mock_aws():
        yield MotoLake.create(new_session(), settings)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


@pytest.fixture
def ports(
    lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
) -> RuntimePorts:
    return aws_ports(settings, clock)


class TestAwsClients:
    @pytest.fixture
    def clients(self) -> AwsClients:
        return AwsClients.from_session(new_session(OTHER_REGION))

    def test_builds_the_clients_without_calling_aws(self) -> None:
        clients = AwsClients.from_session(new_session())

        with pytest.raises(RealAwsCallBlocked):
            clients.s3.list_buckets()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_builds_the_client_for_each_service(
        self, clients: AwsClients, service: str
    ) -> None:
        metadata = metadata_by_service(clients)[service]

        assert metadata.service_model.service_name == service

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_uses_the_region_of_the_session(
        self, clients: AwsClients, service: str
    ) -> None:
        metadata = metadata_by_service(clients)[service]

        assert metadata.region_name == OTHER_REGION

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_retries_in_standard_mode(self, clients: AwsClients, service: str) -> None:
        metadata = metadata_by_service(clients)[service]

        assert retry_settings(metadata)["mode"] == "standard"

    def test_creates_each_client_once(self) -> None:
        session = new_session()
        created = CreatedClients(session)

        AwsClients.from_session(session)

        assert sorted(created.services) == CLIENT_SERVICE_IDS

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_signs_requests_with_the_credentials_and_region_of_the_session(
        self, service: str
    ) -> None:
        session = new_session(OTHER_REGION, EXAMPLE_ACCESS_KEY_ID)
        signed = SignedRequests(session)
        with mock_aws():
            clients = AwsClients.from_session(session)

            read_operations(clients)[service]()

        expected = SigningScope(EXAMPLE_ACCESS_KEY_ID, OTHER_REGION, service)
        assert signed.scopes == [expected]


class TestClientConfiguration:
    @pytest.fixture
    def clients(self) -> AwsClients:
        return AwsClients.from_session(new_session())

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_retries_in_the_published_mode_with_the_published_attempt_cap(
        self, clients: AwsClients, service: str
    ) -> None:
        metadata = metadata_by_service(clients)[service]

        retries = configured_client(metadata).retries

        assert dict(retries) == {
            "mode": RETRY_MODE,
            "total_max_attempts": ATTEMPTS_PER_CALL,
        }

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_gives_up_connecting_after_the_published_timeout(
        self, clients: AwsClients, service: str
    ) -> None:
        metadata = metadata_by_service(clients)[service]

        assert configured_client(metadata).connect_timeout == CONNECT_TIMEOUT_SECONDS

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_gives_up_reading_after_the_published_timeout(
        self, clients: AwsClients, service: str
    ) -> None:
        metadata = metadata_by_service(clients)[service]

        assert configured_client(metadata).read_timeout == READ_TIMEOUT_SECONDS

    def test_makes_no_aws_call_while_building_the_clients(self) -> None:
        session = new_session()
        operations = RequestedOperations(session)

        AwsClients.from_session(session)

        assert operations.names == []


class TestAwsClientsDeadline:
    @pytest.fixture
    def slot(self) -> CurrentDeadline:
        return CurrentDeadline()

    @pytest.fixture
    def clients(self, slot: CurrentDeadline) -> AwsClients:
        return AwsClients.from_session(new_session(), deadline=slot)

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_refuses_a_call_once_the_deadline_has_expired(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError) as refusal:
            read_operations(clients)[service]()

        assert refusal.value.operation == DEADLINE_OPERATION

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_signs_and_sends_nothing_for_a_refused_call(
        self, slot: CurrentDeadline, service: str
    ) -> None:
        session = new_session()
        signed = SignedRequests(session)
        clients = AwsClients.from_session(session, deadline=slot)
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            read_operations(clients)[service]()

        assert signed.scopes == []

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_lets_a_call_through_while_time_is_left(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        slot.begin(deadline_with(PLENTY_OF_TIME))

        with pytest.raises(RealAwsCallBlocked):
            read_operations(clients)[service]()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_refuses_a_call_with_less_than_the_invocation_reserve_left(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        slot.begin(deadline_with(INVOCATION_RESERVE - ONE_MICROSECOND))

        with pytest.raises(TransientError):
            read_operations(clients)[service]()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_lets_a_call_through_with_exactly_the_invocation_reserve_left(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        slot.begin(deadline_with(INVOCATION_RESERVE))

        with pytest.raises(RealAwsCallBlocked):
            read_operations(clients)[service]()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_consults_the_deadline_once_for_each_call(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        deadline = CountingDeadline(PLENTY_OF_TIME)
        slot.begin(deadline)

        with pytest.raises(RealAwsCallBlocked):
            read_operations(clients)[service]()

        assert deadline.consultations == 1

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_consults_only_the_latest_deadline_for_each_call_however_many_began(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        operation = read_operations(clients)[service]
        deadlines = [CountingDeadline(PLENTY_OF_TIME) for _ in range(MANY_DEADLINES)]
        for deadline in deadlines:
            slot.begin(deadline)
            with pytest.raises(RealAwsCallBlocked):
                operation()

        assert [deadline.consultations for deadline in deadlines] == [
            1
        ] * MANY_DEADLINES

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_keeps_the_deadlines_of_clients_built_from_one_session_apart(
        self, service: str
    ) -> None:
        session = new_session()
        expired, roomy = CurrentDeadline(), CurrentDeadline()
        expired.begin(deadline_with(NO_TIME))
        roomy.begin(deadline_with(PLENTY_OF_TIME))
        expired_clients = AwsClients.from_session(session, deadline=expired)
        roomy_clients = AwsClients.from_session(session, deadline=roomy)

        with pytest.raises(TransientError):
            read_operations(expired_clients)[service]()
        with pytest.raises(RealAwsCallBlocked):
            read_operations(roomy_clients)[service]()

    def test_refuses_a_call_of_a_table_resource_once_the_deadline_has_expired(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError) as refusal:
            clients.dynamodb.Table(STATE_TABLE).scan()

        assert refusal.value.operation == DEADLINE_OPERATION

    def test_consults_the_deadline_once_for_each_call_of_a_table_resource(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        deadline = CountingDeadline(PLENTY_OF_TIME)
        slot.begin(deadline)

        with pytest.raises(RealAwsCallBlocked):
            clients.dynamodb.Table(STATE_TABLE).scan()

        assert deadline.consultations == 1

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_refuses_the_next_call_once_the_slot_holds_an_expired_deadline(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        operation = read_operations(clients)[service]
        slot.begin(deadline_with(PLENTY_OF_TIME))
        with pytest.raises(RealAwsCallBlocked):
            operation()

        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            operation()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_lets_the_next_call_through_once_the_slot_holds_a_deadline_with_time_left(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        operation = read_operations(clients)[service]
        slot.begin(deadline_with(NO_TIME))
        with pytest.raises(TransientError):
            operation()

        slot.begin(deadline_with(PLENTY_OF_TIME))

        with pytest.raises(RealAwsCallBlocked):
            operation()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_lets_the_next_call_through_once_the_slot_is_cleared(
        self, clients: AwsClients, slot: CurrentDeadline, service: str
    ) -> None:
        operation = read_operations(clients)[service]
        slot.begin(deadline_with(NO_TIME))
        with pytest.raises(TransientError):
            operation()

        slot.clear()

        with pytest.raises(RealAwsCallBlocked):
            operation()

    @pytest.mark.parametrize("service", SERVICE_NAMES)
    def test_never_refuses_a_call_when_given_no_deadline(self, service: str) -> None:
        clients = AwsClients.from_session(new_session())

        with pytest.raises(RealAwsCallBlocked):
            read_operations(clients)[service]()

    def test_writes_to_the_lake_while_time_is_left(
        self, lake: MotoLake, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(PLENTY_OF_TIME))

        clients.s3.put_object(Bucket=BUCKET, Key=ARCHIVE_NAME, Body=ARCHIVED_BYTES)

        assert lake.read_text(ARCHIVE_NAME).encode() == ARCHIVED_BYTES

    def test_leaves_the_lake_untouched_when_a_write_is_refused(
        self, lake: MotoLake, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            clients.s3.put_object(Bucket=BUCKET, Key=ARCHIVE_NAME, Body=ARCHIVED_BYTES)

        assert lake.s3.list_objects_v2(Bucket=BUCKET)["KeyCount"] == 0


class TestAwsPortsArchive:
    def test_writes_archived_payloads_under_the_configured_archive(
        self, lake: MotoLake, ports: RuntimePorts, settings: RuntimeSettings
    ) -> None:
        ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        stored = lake.read_text(settings.archive.key_for(ARCHIVE_NAME))

        assert stored.encode() == ARCHIVED_BYTES

    def test_reads_back_what_it_archived(self, ports: RuntimePorts) -> None:
        uri = ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        archived = ports.archive.get(uri)

        assert archived == ARCHIVED_BYTES

    def test_reports_the_uri_of_the_object_it_wrote(
        self, ports: RuntimePorts, settings: RuntimeSettings
    ) -> None:
        uri = ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        assert uri == f"{settings.archive.uri}{ARCHIVE_NAME}"

    def test_follows_another_configured_archive_location(
        self, lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
    ) -> None:
        lake.s3.create_bucket(Bucket=OTHER_ARCHIVE.bucket)
        other_ports = aws_ports(replace(settings, archive=OTHER_ARCHIVE), clock)

        other_ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        stored = lake.s3.get_object(
            Bucket=OTHER_ARCHIVE.bucket, Key=OTHER_ARCHIVE.key_for(ARCHIVE_NAME)
        )
        assert stored["Body"].read() == ARCHIVED_BYTES


class TestAwsPortsArchiveAtTheBucketRoot:
    @pytest.fixture
    def root_ports(
        self, lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
    ) -> RuntimePorts:
        return aws_ports(replace(settings, archive=BUCKET_ROOT), clock)

    def test_writes_archived_payloads_at_the_root_of_the_bucket(
        self, lake: MotoLake, root_ports: RuntimePorts
    ) -> None:
        root_ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        stored = lake.read_text(ARCHIVE_NAME)

        assert stored.encode() == ARCHIVED_BYTES

    def test_reports_the_uri_of_the_object_it_wrote_at_the_root(
        self, root_ports: RuntimePorts
    ) -> None:
        uri = root_ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        assert uri == f"s3://{BUCKET}/{ARCHIVE_NAME}"

    def test_reads_back_what_it_archived_at_the_root(
        self, root_ports: RuntimePorts
    ) -> None:
        uri = root_ports.archive.put(ARCHIVE_NAME, ARCHIVED_BYTES)

        archived = root_ports.archive.get(uri)

        assert archived == ARCHIVED_BYTES


class TestAwsPortsStateStore:
    def test_saves_partition_state_in_the_configured_state_table(
        self, lake: MotoLake, ports: RuntimePorts, settings: RuntimeSettings
    ) -> None:
        ports.state.save_partition(registered_partition())

        assert lake.item_count(settings.state_table) == 1
        assert lake.item_count(settings.objects_table) == 0

    def test_reads_back_the_partition_state_it_saved(self, ports: RuntimePorts) -> None:
        saved = registered_partition()
        ports.state.save_partition(saved)

        found = ports.state.find_partition(INVENTORY_REF, REGION_VALUES)

        assert found == saved


class TestAwsPortsReceiptStore:
    def test_claims_objects_in_the_configured_objects_table(
        self, lake: MotoLake, ports: RuntimePorts, settings: RuntimeSettings
    ) -> None:
        version = lake.store_inventory_object()

        claim = ports.receipts.claim(version, LEASE)

        assert claim.status is ClaimStatus.ACQUIRED
        assert lake.item_count(settings.objects_table) == 1
        assert lake.item_count(settings.state_table) == 0

    def test_refuses_a_second_claim_on_an_object_in_flight(
        self, lake: MotoLake, ports: RuntimePorts
    ) -> None:
        version = lake.store_inventory_object()
        ports.receipts.claim(version, LEASE)

        second_claim = ports.receipts.claim(version, LEASE)

        assert second_claim.status is ClaimStatus.BUSY


class TestAwsPortsWithTablesThatDoNotExist:
    def test_wires_the_ports_without_looking_the_tables_up(
        self, lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
    ) -> None:
        session = new_session()
        operations = RequestedOperations(session)
        clients = AwsClients.from_session(session)
        missing = replace(
            settings, state_table=MISSING_TABLE, objects_table=MISSING_TABLE
        )

        AwsPorts(clients, missing, clock).ports()

        assert operations.names == []

    def test_fails_to_save_state_in_a_state_table_that_does_not_exist(
        self, lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
    ) -> None:
        missing_state = aws_ports(replace(settings, state_table=MISSING_TABLE), clock)

        with pytest.raises(ClientError) as failure:
            missing_state.state.save_partition(registered_partition())

        assert failure.value.response["Error"]["Code"] == MISSING_TABLE_ERROR_CODE

    def test_fails_to_claim_an_object_in_an_objects_table_that_does_not_exist(
        self, lake: MotoLake, settings: RuntimeSettings, clock: ManualClock
    ) -> None:
        missing_objects = aws_ports(
            replace(settings, objects_table=MISSING_TABLE), clock
        )
        version = lake.store_inventory_object()

        with pytest.raises(ClientError) as failure:
            missing_objects.receipts.claim(version, LEASE)

        assert failure.value.response["Error"]["Code"] == MISSING_TABLE_ERROR_CODE


class TestAwsPortsObjectStore:
    def test_lists_the_objects_stored_in_the_lake(
        self, lake: MotoLake, ports: RuntimePorts
    ) -> None:
        stored = lake.store_inventory_object()

        listed = list(ports.objects.list_objects(REGION_DIRECTORY))

        assert listed == [stored]


class TestAwsPortsGlue:
    def test_reads_tables_from_the_glue_catalog(
        self, lake: MotoLake, ports: RuntimePorts
    ) -> None:
        lake.create_inventory_table()

        table = ports.catalog.get_table(INVENTORY_REF)

        assert table is not None
        assert table.ref == INVENTORY_REF
        assert table.location == S3Location(BUCKET, "lake/inventory/")

    def test_finds_no_table_that_glue_does_not_have(self, ports: RuntimePorts) -> None:
        table = ports.catalog.get_table(INVENTORY_REF)

        assert table is None

    def test_lists_the_versions_glue_keeps_of_a_table(
        self, lake: MotoLake, ports: RuntimePorts
    ) -> None:
        lake.create_inventory_table()
        lake.add_name_column_to_inventory_table()

        versions = list(ports.table_versions.list_versions(INVENTORY_REF))

        assert len(versions) == 2


class TestAwsPortsLogSink:
    def test_logs_published_envelopes_to_the_events_logger(
        self, ports: RuntimePorts, caplog: pytest.LogCaptureFixture
    ) -> None:
        envelope = stray_object_envelope()
        sink = ports.log_sink(log_sink_config())

        with caplog.at_level(logging.INFO, logger=EVENTS_LOGGER_NAME):
            result = sink.publish([envelope])

        [message] = events_logger_messages(caplog)
        assert json.loads(message)["id"] == envelope.id
        assert result.all_accepted

    def test_names_the_sink_log(self, ports: RuntimePorts) -> None:
        sink = ports.log_sink(log_sink_config())

        assert sink.name == "log"


class TestAwsPortsEventBridgeSink:
    def test_names_the_sink_after_its_bus(self, ports: RuntimePorts) -> None:
        sink = ports.eventbridge_sink(event_bus_config(BUS_NAME))

        assert sink.name == f"eventbridge:{BUS_NAME}"

    def test_names_each_sink_after_its_own_bus(self, ports: RuntimePorts) -> None:
        sinks = [
            ports.eventbridge_sink(event_bus_config(bus_name))
            for bus_name in (BUS_NAME, OTHER_BUS_NAME)
        ]

        names = [sink.name for sink in sinks]

        assert names == [f"eventbridge:{BUS_NAME}", f"eventbridge:{OTHER_BUS_NAME}"]

    def test_publishes_only_to_the_bus_of_the_sink(
        self, lake: MotoLake, ports: RuntimePorts
    ) -> None:
        lake.events.create_event_bus(Name=OTHER_BUS_NAME)
        main_inbox = BusInbox.create(new_session(), BUS_NAME)
        audit_inbox = BusInbox.create(new_session(), OTHER_BUS_NAME)
        audit_sink = ports.eventbridge_sink(event_bus_config(OTHER_BUS_NAME))
        envelope = stray_object_envelope()

        audit_sink.publish([envelope])

        assert audit_inbox.delivered_envelope_ids() == [envelope.id]
        assert main_inbox.delivered_envelope_ids() == []

    def test_publishes_to_the_configured_bus(self, ports: RuntimePorts) -> None:
        sink = ports.eventbridge_sink(event_bus_config(BUS_NAME))

        result = sink.publish([stray_object_envelope()])

        assert result.failed_ids == frozenset()

    def test_fails_to_publish_to_a_bus_that_does_not_exist(
        self, ports: RuntimePorts
    ) -> None:
        envelope = stray_object_envelope()
        sink = ports.eventbridge_sink(event_bus_config(MISSING_BUS_NAME))

        result = sink.publish([envelope])

        assert result.failed_ids == frozenset({envelope.id})


class TestAwsPortsClock:
    def test_hands_out_the_clock_it_was_given(
        self, ports: RuntimePorts, clock: ManualClock
    ) -> None:
        assert ports.clock is clock


class TestAwsClientsSqs:
    @pytest.fixture
    def clients(self) -> AwsClients:
        return AwsClients.from_session(new_session(OTHER_REGION))

    def test_builds_the_sqs_client(self, clients: AwsClients) -> None:
        assert clients.sqs.meta.service_model.service_name == SQS_SERVICE

    def test_uses_the_region_of_the_session(self, clients: AwsClients) -> None:
        assert clients.sqs.meta.region_name == OTHER_REGION

    def test_retries_in_the_published_mode_with_the_published_attempt_cap(
        self, clients: AwsClients
    ) -> None:
        retries = configured_client(clients.sqs.meta).retries

        assert dict(retries) == {
            "mode": RETRY_MODE,
            "total_max_attempts": ATTEMPTS_PER_CALL,
        }

    def test_gives_up_connecting_after_the_published_timeout(
        self, clients: AwsClients
    ) -> None:
        connect_timeout = configured_client(clients.sqs.meta).connect_timeout

        assert connect_timeout == CONNECT_TIMEOUT_SECONDS

    def test_gives_up_reading_after_the_published_timeout(
        self, clients: AwsClients
    ) -> None:
        read_timeout = configured_client(clients.sqs.meta).read_timeout

        assert read_timeout == READ_TIMEOUT_SECONDS

    def test_signs_requests_with_the_credentials_and_region_of_the_session(
        self,
    ) -> None:
        session = new_session(OTHER_REGION, EXAMPLE_ACCESS_KEY_ID)
        signed = SignedRequests(session)
        with mock_aws():
            clients = AwsClients.from_session(session)

            clients.sqs.list_queues()

        expected = SigningScope(EXAMPLE_ACCESS_KEY_ID, OTHER_REGION, SQS_SERVICE)
        assert signed.scopes == [expected]


class TestAwsClientsSqsDeadline:
    @pytest.fixture
    def slot(self) -> CurrentDeadline:
        return CurrentDeadline()

    @pytest.fixture
    def clients(self, slot: CurrentDeadline) -> AwsClients:
        return AwsClients.from_session(new_session(), deadline=slot)

    def test_refuses_a_call_once_the_deadline_has_expired(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError) as refusal:
            clients.sqs.list_queues()

        assert refusal.value.operation == DEADLINE_OPERATION

    def test_signs_and_sends_nothing_for_a_refused_call(
        self, slot: CurrentDeadline
    ) -> None:
        session = new_session()
        signed = SignedRequests(session)
        clients = AwsClients.from_session(session, deadline=slot)
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            clients.sqs.list_queues()

        assert signed.scopes == []

    def test_lets_a_call_through_while_time_is_left(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(PLENTY_OF_TIME))

        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()

    def test_refuses_a_call_with_less_than_the_invocation_reserve_left(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(INVOCATION_RESERVE - ONE_MICROSECOND))

        with pytest.raises(TransientError):
            clients.sqs.list_queues()

    def test_lets_a_call_through_with_exactly_the_invocation_reserve_left(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(INVOCATION_RESERVE))

        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()

    def test_consults_the_deadline_once_for_each_call(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        deadline = CountingDeadline(PLENTY_OF_TIME)
        slot.begin(deadline)

        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()

        assert deadline.consultations == 1

    def test_refuses_the_next_call_once_the_slot_holds_an_expired_deadline(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(PLENTY_OF_TIME))
        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()

        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError):
            clients.sqs.list_queues()

    def test_lets_the_next_call_through_once_the_slot_is_cleared(
        self, clients: AwsClients, slot: CurrentDeadline
    ) -> None:
        slot.begin(deadline_with(NO_TIME))
        with pytest.raises(TransientError):
            clients.sqs.list_queues()

        slot.clear()

        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()

    def test_never_refuses_a_call_when_given_no_deadline(self) -> None:
        clients = AwsClients.from_session(new_session())

        with pytest.raises(RealAwsCallBlocked):
            clients.sqs.list_queues()


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    queue_arn: str
    receipt_handle: str


class TestAwsPortsQueues:
    @pytest.fixture
    def received(self, lake: MotoLake) -> ReceivedMessage:
        sqs = new_session().client("sqs")
        queue_url = sqs.create_queue(QueueName=INGEST_QUEUE_NAME)["QueueUrl"]
        queue_arn = sqs.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        sqs.send_message(QueueUrl=queue_url, MessageBody=MESSAGE_BODY)
        [message] = sqs.receive_message(QueueUrl=queue_url)["Messages"]

        return ReceivedMessage(queue_arn, message["ReceiptHandle"])

    def test_postpones_a_message_received_from_the_queue_of_the_arn(
        self, ports: RuntimePorts, received: ReceivedMessage
    ) -> None:
        handle = MessageHandle(received.receipt_handle, FIRST_RECEIPT)

        refused = ports.queues.visibility_for(received.queue_arn).postpone(
            {handle: POSTPONEMENT}
        )

        assert refused == frozenset()

    def test_reports_a_handle_the_queue_does_not_recognise(
        self, ports: RuntimePorts, received: ReceivedMessage
    ) -> None:
        unknown = MessageHandle(UNKNOWN_RECEIPT_HANDLE, FIRST_RECEIPT)

        refused = ports.queues.visibility_for(received.queue_arn).postpone(
            {unknown: POSTPONEMENT}
        )

        assert refused == frozenset({unknown})


class MotoQueue:
    def __init__(self, name: str, visibility_timeout: str) -> None:
        self._sqs = new_session().client("sqs")
        self.url = self._sqs.create_queue(
            QueueName=name, Attributes={"VisibilityTimeout": visibility_timeout}
        )["QueueUrl"]
        self.arn = self._sqs.get_queue_attributes(
            QueueUrl=self.url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]

    def send(self, body: str) -> None:
        self._sqs.send_message(QueueUrl=self.url, MessageBody=body)

    def receive_records(self) -> list[dict[str, object]]:
        messages = self._sqs.receive_message(
            QueueUrl=self.url, AttributeNames=["ApproximateReceiveCount"]
        ).get("Messages", [])

        return [
            {
                "messageId": message["MessageId"],
                "receiptHandle": message["ReceiptHandle"],
                "body": message["Body"],
                "attributes": dict(message["Attributes"]),
                "eventSourceARN": self.arn,
                "eventSource": "aws:sqs",
            }
            for message in messages
        ]


class AnswerEveryEvent:
    def __init__(self, outcome: IngestOutcome) -> None:
        self._outcome = outcome

    def __call__(
        self, events: Sequence[ObjectEvent]
    ) -> Mapping[ObjectEvent, IngestOutcome]:
        return {event: self._outcome for event in events}


def ingest_records(
    ports: RuntimePorts,
    monkeypatch: pytest.MonkeyPatch,
    outcome: IngestOutcome,
    *records: dict[str, object],
) -> BatchResponse:
    runtime = CrawlioRuntime(bootstrapping_config(), ports, False, CRAWLIO_VERSION)
    monkeypatch.setattr(runtime.ingest, "handle_batch", AnswerEveryEvent(outcome))

    return SqsBatchIngest(runtime).handle(sqs_event(*records))


def failed_message_ids(response: BatchResponse) -> list[str]:
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


class TestAwsPortsQueueLookups:
    def test_raises_the_error_of_a_queue_that_does_not_exist(
        self, ports: RuntimePorts
    ) -> None:
        with pytest.raises(ClientError) as failure:
            ports.queues.visibility_for(MISSING_QUEUE_ARN)

        assert failure.value.response["Error"]["Code"] == MISSING_QUEUE_ERROR_CODE

    def test_postpones_on_a_queue_created_after_a_lookup_found_it_missing(
        self, ports: RuntimePorts
    ) -> None:
        with pytest.raises(ClientError):
            ports.queues.visibility_for(MISSING_QUEUE_ARN)
        queue = MotoQueue(MISSING_QUEUE_NAME, INSTANTLY_VISIBLE)
        queue.send(MESSAGE_BODY)
        [record] = queue.receive_records()
        handle = MessageHandle(str(record["receiptHandle"]), FIRST_RECEIPT)

        refused = ports.queues.visibility_for(MISSING_QUEUE_ARN).postpone(
            {handle: POSTPONEMENT}
        )

        assert refused == frozenset()


class TestAwsPortsQueuesWithTheDeadline:
    @pytest.fixture
    def slot(self) -> CurrentDeadline:
        return CurrentDeadline()

    @pytest.fixture
    def queue(self, lake: MotoLake) -> MotoQueue:
        return MotoQueue(INGEST_QUEUE_NAME, INSTANTLY_VISIBLE)

    @pytest.fixture
    def guarded_ports(
        self,
        lake: MotoLake,
        settings: RuntimeSettings,
        clock: ManualClock,
        slot: CurrentDeadline,
    ) -> RuntimePorts:
        clients = AwsClients.from_session(new_session(), deadline=slot)

        return AwsPorts(clients, settings, clock).ports()

    def test_refuses_to_look_a_queue_up_once_the_deadline_has_expired(
        self, guarded_ports: RuntimePorts, slot: CurrentDeadline, queue: MotoQueue
    ) -> None:
        slot.begin(deadline_with(NO_TIME))

        with pytest.raises(TransientError) as refusal:
            guarded_ports.queues.visibility_for(queue.arn)

        assert refusal.value.operation == DEADLINE_OPERATION

    def test_reports_the_handle_as_unpostponed_when_the_deadline_expires_after_the_lookup(
        self, guarded_ports: RuntimePorts, slot: CurrentDeadline, queue: MotoQueue
    ) -> None:
        queue.send(MESSAGE_BODY)
        [record] = queue.receive_records()
        handle = MessageHandle(str(record["receiptHandle"]), FIRST_RECEIPT)
        slot.begin(deadline_with(PLENTY_OF_TIME))
        visibility = guarded_ports.queues.visibility_for(queue.arn)
        slot.begin(deadline_with(NO_TIME))

        refused = visibility.postpone({handle: POSTPONEMENT})

        assert refused == frozenset({handle})


class TestIngestPostponingThroughAws:
    @pytest.fixture
    def queue(self, lake: MotoLake) -> MotoQueue:
        queue = MotoQueue(INGEST_QUEUE_NAME, INSTANTLY_VISIBLE)
        queue.send(created_notification(lake.store_inventory_object()))

        return queue

    def test_keeps_a_retried_message_out_of_the_queue_until_its_backoff_has_passed(
        self, ports: RuntimePorts, monkeypatch: pytest.MonkeyPatch, queue: MotoQueue
    ) -> None:
        [record] = queue.receive_records()

        response = ingest_records(ports, monkeypatch, IngestOutcome.RETRY, record)

        assert failed_message_ids(response) == [record["messageId"]]
        assert queue.receive_records() == []

    def test_leaves_a_poisoned_message_to_the_visibility_timeout_of_the_queue(
        self, ports: RuntimePorts, monkeypatch: pytest.MonkeyPatch, queue: MotoQueue
    ) -> None:
        [record] = queue.receive_records()

        response = ingest_records(ports, monkeypatch, IngestOutcome.POISONED, record)

        assert failed_message_ids(response) == [record["messageId"]]
        assert [received["messageId"] for received in queue.receive_records()] == [
            record["messageId"]
        ]

    def test_warns_about_a_receipt_handle_the_queue_refused_and_still_reports_the_record(
        self,
        ports: RuntimePorts,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        queue: MotoQueue,
    ) -> None:
        caplog.set_level(logging.WARNING)
        [record] = queue.receive_records()
        unknown = {
            **record,
            "messageId": UNKNOWN_MESSAGE_ID,
            "receiptHandle": UNKNOWN_RECEIPT_HANDLE,
        }

        response = ingest_records(
            ports, monkeypatch, IngestOutcome.RETRY, record, unknown
        )

        [warning] = [
            entry
            for entry in caplog.records
            if entry.name == POSTPONEMENT_LOGGER_NAME
            and entry.getMessage() == POSTPONEMENT_NOT_CONFIRMED
        ]
        assert vars(warning)["message_ids"] == [UNKNOWN_MESSAGE_ID]
        assert failed_message_ids(response) == [record["messageId"], UNKNOWN_MESSAGE_ID]
        assert queue.receive_records() == []


@dataclass(frozen=True, slots=True)
class Ingestion:
    event: ObjectEvent
    outcomes: Mapping[ObjectEvent, IngestOutcome]


class TestIngestingThroughAws:
    @pytest.fixture
    def ingestion(self, lake: MotoLake, ports: RuntimePorts) -> Ingestion:
        runtime = CrawlioRuntime(bootstrapping_config(), ports, False, CRAWLIO_VERSION)
        event = created_event(lake.store_inventory_object())

        return Ingestion(event, runtime.ingest.handle_batch([event]))

    def test_registers_a_new_parquet_object(self, ingestion: Ingestion) -> None:
        assert ingestion.outcomes == {ingestion.event: IngestOutcome.REGISTERED}

    def test_creates_the_table_in_the_glue_catalog(
        self, lake: MotoLake, ingestion: Ingestion
    ) -> None:
        table = lake.glue.get_table(DatabaseName=DATABASE, Name=INVENTORY)["Table"]

        assert table["Name"] == INVENTORY_REF.name
        assert (
            table["StorageDescriptor"]["Location"]
            == "s3://example-lake/lake/inventory/"
        )

    def test_registers_the_partition_of_the_object_in_the_glue_catalog(
        self, lake: MotoLake, ingestion: Ingestion
    ) -> None:
        partitions = lake.glue.get_partitions(
            DatabaseName=DATABASE, TableName=INVENTORY
        )

        [partition] = partitions["Partitions"]
        assert partition["Values"] == list(REGION_VALUES)
        assert partition["StorageDescriptor"]["Location"] == REGION_DIRECTORY.uri

    def test_records_a_receipt_for_the_object_in_the_configured_objects_table(
        self, lake: MotoLake, ingestion: Ingestion, settings: RuntimeSettings
    ) -> None:
        assert lake.item_count(settings.objects_table) == 1

    def test_remembers_the_schema_and_partition_in_the_configured_state_table(
        self, lake: MotoLake, ingestion: Ingestion, settings: RuntimeSettings
    ) -> None:
        assert lake.item_count(settings.state_table) > 0
