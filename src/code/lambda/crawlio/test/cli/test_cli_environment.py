import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from crawlio.adapters.aws.dynamo_receipt_store import DynamoReceiptStore
from crawlio.adapters.aws.dynamo_state_store import DynamoStateStore
from crawlio.adapters.aws.glue_catalog import GlueCatalog
from crawlio.adapters.aws.glue_table_versions import GlueTableVersions
from crawlio.adapters.aws.s3_archive import S3Archive
from crawlio.adapters.aws.s3_object_store import S3ObjectStore
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.cli.environment import AwsCliEnvironment, CliResources, CliResourcesError
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.config.errors import ConfigError
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.domain.state import ReceiptStatus
from crawlio.handlers.config_source import ConfigSourceError
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
)
from moto import mock_aws

from ..handlers.aws_fixtures import (
    ARCHIVE_PREFIX,
    ARCHIVE_URI,
    CONFIG_KEY,
    OBJECTS_TABLE,
    STATE_TABLE,
    CreatedClients,
    MotoLake,
    new_session,
    runtime_environment,
    runtime_settings,
)
from ..handlers.runtime_fixtures import (
    BUCKET,
    INVENTORY_REF,
    config_document,
    create_inventory_table,
    inventory_config,
    new_memory_ports,
    parse_config,
)
from .cli_fixtures import (
    CONFIG_OBJECT_KEY,
    CONFIG_OBJECT_URI,
    CountingSessions,
    put_config_object,
    write_config,
    write_config_text,
)

ENVIRONMENT_RESOURCES = {
    STATE_TABLE_VARIABLE: "environment-state",
    OBJECTS_TABLE_VARIABLE: "environment-objects",
    ARCHIVE_URI_VARIABLE: "s3://environment-lake/archive/",
}
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"
RESOURCE_VARIABLES = (
    STATE_TABLE_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    ARCHIVE_URI_VARIABLE,
)
RESOURCES = CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
EXPORT_LOCATION = S3Location(BUCKET, "exports/")
OTHER_EXPORT_LOCATION = S3Location(BUCKET, "other-exports/")
CLIENT_SERVICE_IDS = ["dynamodb", "eventbridge", "glue", "s3"]
MISSING_STATE_TABLE = "missing-state-table"
MISSING_OBJECTS_TABLE = "missing-objects-table"
MISSING_TABLE_ERROR_CODE = "ResourceNotFoundException"
UNKNOWN_RUN = "example-run"
CORRELATION_ID_FORMAT = re.compile(r"cli-[0-9a-f]{32}")


class TestCliResources:
    def test_resolves_every_resource_from_the_environment(self) -> None:
        resources = CliResources.resolve(ENVIRONMENT_RESOURCES, None, None, None)

        assert resources == CliResources(
            "environment-state",
            "environment-objects",
            S3Location("environment-lake", "archive/"),
        )

    def test_lets_flags_override_the_environment(self) -> None:
        resources = CliResources.resolve(
            ENVIRONMENT_RESOURCES,
            FLAG_STATE_TABLE,
            FLAG_OBJECTS_TABLE,
            FLAG_ARCHIVE_URI,
        )

        assert resources == CliResources(
            FLAG_STATE_TABLE, FLAG_OBJECTS_TABLE, S3Location("flag-lake", "archive/")
        )

    def test_overrides_only_the_resources_that_have_a_flag(self) -> None:
        resources = CliResources.resolve(
            ENVIRONMENT_RESOURCES, None, FLAG_OBJECTS_TABLE, None
        )

        assert resources == CliResources(
            "environment-state",
            FLAG_OBJECTS_TABLE,
            S3Location("environment-lake", "archive/"),
        )

    def test_resolves_from_flags_alone(self) -> None:
        resources = CliResources.resolve(
            {}, FLAG_STATE_TABLE, FLAG_OBJECTS_TABLE, FLAG_ARCHIVE_URI
        )

        assert resources.state_table == FLAG_STATE_TABLE

    def test_ignores_an_invalid_environment_value_that_a_flag_overrides(self) -> None:
        environment = {**ENVIRONMENT_RESOURCES, STATE_TABLE_VARIABLE: "x"}

        resources = CliResources.resolve(environment, FLAG_STATE_TABLE, None, None)

        assert resources.state_table == FLAG_STATE_TABLE

    def test_reports_resource_problems_as_a_value_error(self) -> None:
        with pytest.raises(ValueError):
            CliResources.resolve({}, None, None, None)

    def test_lists_every_missing_resource_at_once(self) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve({}, None, None, None)

        error = raised.value
        assert len(error.problems) == len(RESOURCE_VARIABLES)
        for problem, variable in zip(error.problems, RESOURCE_VARIABLES, strict=True):
            assert variable in problem
            assert problem in str(error)

    def test_lists_only_the_resources_that_are_unusable(self) -> None:
        environment = {STATE_TABLE_VARIABLE: "environment-state"}

        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve(environment, None, None, None)

        assert len(raised.value.problems) == 2
        assert STATE_TABLE_VARIABLE not in str(raised.value)

    def test_lists_every_invalid_value_at_once(self) -> None:
        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve({}, "x", "bad name!", "not-an-s3-uri")

        problems = raised.value.problems
        assert len(problems) == len(RESOURCE_VARIABLES)
        for problem, variable, value in zip(
            problems,
            RESOURCE_VARIABLES,
            ("x", "bad name!", "not-an-s3-uri"),
            strict=True,
        ):
            assert variable in problem
            assert value in problem

    def test_treats_a_blank_environment_value_as_missing(self) -> None:
        environment = {**ENVIRONMENT_RESOURCES, OBJECTS_TABLE_VARIABLE: "   "}

        with pytest.raises(CliResourcesError) as raised:
            CliResources.resolve(environment, None, None, None)

        problems = raised.value.problems
        assert len(problems) == 1
        assert OBJECTS_TABLE_VARIABLE in problems[0]


class TestMemoryCliEnvironment:
    @pytest.fixture
    def memory(self) -> InMemoryPorts:
        return new_memory_ports()

    @pytest.fixture
    def environment(self, memory: InMemoryPorts) -> MemoryCliEnvironment:
        return MemoryCliEnvironment(memory)

    def test_reads_a_local_config_file(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        config = environment.read_config(write_config(tmp_path))

        assert config == inventory_config()

    def test_reads_a_config_object_from_the_object_store(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        put_config_object(memory)

        config = environment.read_config(ObjectKey(BUCKET, CONFIG_OBJECT_KEY))

        assert config == inventory_config()

    def test_refuses_a_missing_local_file(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        missing = tmp_path / "missing.json"

        with pytest.raises(ConfigSourceError, match=re.escape(str(missing))):
            environment.read_config(missing)

    def test_refuses_a_missing_config_object(
        self, environment: MemoryCliEnvironment
    ) -> None:
        with pytest.raises(ConfigSourceError, match=re.escape(CONFIG_OBJECT_URI)):
            environment.read_config(ObjectKey(BUCKET, CONFIG_OBJECT_KEY))

    def test_refuses_a_config_that_is_not_valid(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        with pytest.raises(ConfigError):
            environment.read_config(write_config_text(tmp_path, "{"))

    def test_shares_the_catalog_and_objects_when_online(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        ports = environment.catalog_ports(offline=False)

        assert ports.catalog is memory.catalog
        assert ports.objects is memory.objects

    def test_swaps_in_an_empty_catalog_when_offline(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        create_inventory_table(memory, inventory_config())

        ports = environment.catalog_ports(offline=True)

        assert isinstance(ports.catalog, InMemoryCatalog)
        assert ports.catalog is not memory.catalog
        assert ports.catalog.get_table(INVENTORY_REF) is None

    def test_keeps_the_object_store_when_offline(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        ports = environment.catalog_ports(offline=True)

        assert ports.objects is memory.objects

    def test_starts_each_offline_request_with_a_fresh_catalog(
        self, environment: MemoryCliEnvironment
    ) -> None:
        first = environment.catalog_ports(offline=True)
        second = environment.catalog_ports(offline=True)

        assert first.catalog is not second.catalog

    def test_shares_every_store_for_the_full_ports(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        ports = environment.full_ports(RESOURCES)

        assert ports.catalog is memory.catalog
        assert ports.objects is memory.objects
        assert ports.state is memory.state
        assert ports.receipts is memory.receipts
        assert ports.archive is memory.archive

    def test_serves_the_table_versions_of_the_ports(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        assert environment.table_versions() is memory.table_versions

    def test_records_each_export_archive_by_location(
        self, environment: MemoryCliEnvironment
    ) -> None:
        assert dict(environment.exports) == {}

        archive = environment.export_archive(EXPORT_LOCATION)
        other = environment.export_archive(OTHER_EXPORT_LOCATION)

        assert isinstance(archive, InMemoryArchive)
        assert other is not archive
        assert dict(environment.exports) == {
            EXPORT_LOCATION: archive,
            OTHER_EXPORT_LOCATION: other,
        }

    def test_hands_out_the_same_export_archive_for_the_same_location(
        self, environment: MemoryCliEnvironment
    ) -> None:
        first = environment.export_archive(EXPORT_LOCATION)
        second = environment.export_archive(EXPORT_LOCATION)

        assert first is second

    def test_numbers_the_correlation_ids_in_order(
        self, environment: MemoryCliEnvironment
    ) -> None:
        correlation_ids = [environment.correlation_id() for _ in range(3)]

        assert correlation_ids == ["cli-1", "cli-2", "cli-3"]

    def test_resolves_resources_from_its_own_environment(
        self, memory: InMemoryPorts
    ) -> None:
        environment = MemoryCliEnvironment(memory, ENVIRONMENT_RESOURCES)

        resources = environment.resources(None, FLAG_OBJECTS_TABLE, None)

        assert resources == CliResources(
            "environment-state",
            FLAG_OBJECTS_TABLE,
            S3Location("environment-lake", "archive/"),
        )

    def test_has_no_resources_without_an_environment(
        self, environment: MemoryCliEnvironment
    ) -> None:
        with pytest.raises(CliResourcesError):
            environment.resources(None, None, None)


class TestAwsCliEnvironment:
    @pytest.fixture
    def lake(self) -> Iterator[MotoLake]:
        with mock_aws():
            yield MotoLake.create(new_session(), runtime_settings())

    @pytest.fixture
    def sessions(self) -> CountingSessions:
        return CountingSessions()

    @pytest.fixture
    def environment(self, sessions: CountingSessions) -> AwsCliEnvironment:
        return AwsCliEnvironment(runtime_environment(), sessions)

    def test_creates_no_session_when_constructed(
        self, sessions: CountingSessions
    ) -> None:
        AwsCliEnvironment(runtime_environment(), sessions)

        assert sessions.created == 0

    def test_reads_a_local_config_file_without_creating_a_session(
        self,
        environment: AwsCliEnvironment,
        sessions: CountingSessions,
        tmp_path: Path,
    ) -> None:
        config = environment.read_config(write_config(tmp_path))

        assert config == inventory_config()
        assert sessions.created == 0

    def test_refuses_a_missing_local_file_without_creating_a_session(
        self,
        environment: AwsCliEnvironment,
        sessions: CountingSessions,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(ConfigSourceError):
            environment.read_config(tmp_path / "missing.json")

        assert sessions.created == 0

    def test_creates_one_session_and_each_client_once_across_every_request(
        self,
    ) -> None:
        session = new_session()
        created = CreatedClients(session)
        sessions = CountingSessions(session)
        environment = AwsCliEnvironment(runtime_environment(), sessions)

        environment.catalog_ports(offline=False)
        environment.catalog_ports(offline=True)
        environment.full_ports(RESOURCES)
        environment.table_versions()
        environment.export_archive(EXPORT_LOCATION)

        assert sessions.created == 1
        assert sorted(created.services) == CLIENT_SERVICE_IDS

    def test_shares_the_clients_between_a_config_read_and_the_ports(
        self, lake: MotoLake, environment: AwsCliEnvironment, sessions: CountingSessions
    ) -> None:
        lake.put_config(config_document())

        environment.read_config(ObjectKey(BUCKET, CONFIG_KEY))
        environment.full_ports(RESOURCES)

        assert sessions.created == 1

    def test_reads_a_config_object_from_s3(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        lake.put_config(config_document())

        config = environment.read_config(ObjectKey(BUCKET, CONFIG_KEY))

        assert config == parse_config(config_document())

    def test_refuses_a_missing_config_object(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        with pytest.raises(ConfigSourceError, match=re.escape(CONFIG_OBJECT_URI)):
            environment.read_config(ObjectKey(BUCKET, CONFIG_OBJECT_KEY))

    def test_serves_the_glue_catalog_and_s3_objects_when_online(
        self, environment: AwsCliEnvironment
    ) -> None:
        ports = environment.catalog_ports(offline=False)

        assert isinstance(ports.catalog, GlueCatalog)
        assert isinstance(ports.objects, S3ObjectStore)

    def test_serves_an_empty_catalog_and_s3_objects_when_offline(
        self, environment: AwsCliEnvironment
    ) -> None:
        ports = environment.catalog_ports(offline=True)

        assert isinstance(ports.catalog, InMemoryCatalog)
        assert ports.catalog.get_table(INVENTORY_REF) is None
        assert isinstance(ports.objects, S3ObjectStore)

    def test_serves_every_aws_adapter_for_the_full_ports(
        self, environment: AwsCliEnvironment
    ) -> None:
        ports = environment.full_ports(RESOURCES)

        assert isinstance(ports.catalog, GlueCatalog)
        assert isinstance(ports.objects, S3ObjectStore)
        assert isinstance(ports.state, DynamoStateStore)
        assert isinstance(ports.receipts, DynamoReceiptStore)
        assert isinstance(ports.archive, S3Archive)
        assert isinstance(ports.table_versions, GlueTableVersions)

    def test_archives_under_the_resolved_archive_location(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        ports = environment.full_ports(RESOURCES)

        uri = ports.archive.put("snapshot.json", b"payload")

        assert uri == f"{ARCHIVE_URI}snapshot.json"
        assert lake.read_text(f"{ARCHIVE_PREFIX}snapshot.json") == "payload"

    def test_keeps_state_in_the_resolved_state_table(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        resources = CliResources(MISSING_STATE_TABLE, OBJECTS_TABLE, RESOURCES.archive)

        assert environment.full_ports(RESOURCES).state.find_run(UNKNOWN_RUN) is None
        with pytest.raises(ClientError) as raised:
            environment.full_ports(resources).state.find_run(UNKNOWN_RUN)

        assert raised.value.response["Error"]["Code"] == MISSING_TABLE_ERROR_CODE

    def test_keeps_receipts_in_the_resolved_objects_table(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        resources = CliResources(STATE_TABLE, MISSING_OBJECTS_TABLE, RESOURCES.archive)
        committed = ReceiptStatus.COMMITTED

        receipts = environment.full_ports(RESOURCES).receipts
        assert list(receipts.receipts_for_table(INVENTORY_REF, committed)) == []
        with pytest.raises(ClientError) as raised:
            missing = environment.full_ports(resources).receipts
            list(missing.receipts_for_table(INVENTORY_REF, committed))

        assert raised.value.response["Error"]["Code"] == MISSING_TABLE_ERROR_CODE

    def test_serves_the_glue_table_versions(
        self, environment: AwsCliEnvironment
    ) -> None:
        assert isinstance(environment.table_versions(), GlueTableVersions)

    def test_exports_to_the_requested_location(
        self, lake: MotoLake, environment: AwsCliEnvironment
    ) -> None:
        archive = environment.export_archive(EXPORT_LOCATION)

        uri = archive.put("table.json", b"exported")

        assert uri == f"s3://{BUCKET}/exports/table.json"
        assert lake.read_text("exports/table.json") == "exported"

    def test_creates_a_unique_correlation_id_for_each_request(
        self, environment: AwsCliEnvironment
    ) -> None:
        first, second = environment.correlation_id(), environment.correlation_id()

        assert CORRELATION_ID_FORMAT.fullmatch(first)
        assert CORRELATION_ID_FORMAT.fullmatch(second)
        assert first != second

    def test_resolves_resources_from_its_environment_mapping(self) -> None:
        environment = AwsCliEnvironment(ENVIRONMENT_RESOURCES)

        resources = environment.resources(FLAG_STATE_TABLE, None, None)

        assert resources == CliResources(
            FLAG_STATE_TABLE,
            "environment-objects",
            S3Location("environment-lake", "archive/"),
        )

    def test_reports_every_missing_resource_at_once(self) -> None:
        with pytest.raises(CliResourcesError) as raised:
            AwsCliEnvironment({}).resources(None, None, None)

        assert len(raised.value.problems) == len(RESOURCE_VARIABLES)
