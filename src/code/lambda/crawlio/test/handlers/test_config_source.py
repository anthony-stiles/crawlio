import codecs
import io
import json
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NoReturn

import boto3
import pytest
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    NoRegionError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from botocore.response import StreamingBody
from botocore.stub import Stubber
from crawlio.adapters.memory.object_store import InMemoryObjectStore
from crawlio.config.errors import ConfigError
from crawlio.domain.identity import ObjectKey
from crawlio.handlers.config_source import (
    ConfigSource,
    ConfigSourceError,
    S3ConfigObjects,
    StoredConfigObjects,
)
from moto import mock_aws
from mypy_boto3_s3 import S3Client
from urllib3.exceptions import ProtocolError

from ..adapters.aws.conftest import REGION, RealAwsCallBlocked

BUCKET = "example-lake"
CONFIG_KEY = "config/crawlio.config.json"
CONFIG_OBJECT = ObjectKey(BUCKET, CONFIG_KEY)
MISSING_KEY_OBJECT = ObjectKey(BUCKET, "config/absent.config.json")
MISSING_TOP_LEVEL_OBJECT = ObjectKey(BUCKET, "absent.config.json")
MISSING_BUCKET_OBJECT = ObjectKey("example-absent", CONFIG_KEY)
OTHER_BUCKET_OBJECT = ObjectKey("example-other", CONFIG_KEY)
TOP_LEVEL_OBJECT = ObjectKey(BUCKET, "crawlio.config.json")
SIBLING_KEYS = ["config/a.json", "config/a.json.bak", "config/nested/a.json"]
DEPLOYMENT = "example-prod"
TABLE_NAMES = ["inventory", "rates"]
BYTE_ORDER_MARK = codecs.BOM_UTF8
UNDECODABLE_BYTES = b'{"deployment": "\xff\xfe"}'
READABLE_TEXT = '{\n  "city": "zürich café 日本語"\n}\n'
UNREACHABLE_ENDPOINT = "https://s3.example.invalid"
INVALID_DOCUMENTS = [
    pytest.param("{not json", id="not-json"),
    pytest.param('{"version": 1}', id="missing-fields"),
]
BLANK_DOCUMENTS = [
    pytest.param(b"", id="empty"),
    pytest.param(BYTE_ORDER_MARK, id="byte-order-mark-only"),
    pytest.param(b" \n\t\n", id="whitespace-only"),
]
AWKWARD_KEYS = [
    pytest.param("config/crawlio config.json", id="space"),
    pytest.param("config/crawlio+config.json", id="plus"),
    pytest.param("config/crawlio%20config.json", id="percent-encoded-lookalike"),
    pytest.param("config/日本語/café.json", id="non-ascii"),
]
FAILING_OPERATIONS = [
    pytest.param(ConfigSource.read, id="read"),
    pytest.param(ConfigSource.load, id="load"),
]
ERRORS_WITHOUT_A_CODE = [
    pytest.param(ClientError({}, "GetObject"), id="no-error-section"),
    pytest.param(ClientError({"Error": {}}, "GetObject"), id="no-code"),
]
BOTOCORE_FAILURES = [
    pytest.param(
        EndpointConnectionError(endpoint_url=UNREACHABLE_ENDPOINT),
        id="endpoint-unreachable",
    ),
    pytest.param(
        ConnectTimeoutError(endpoint_url=UNREACHABLE_ENDPOINT), id="connect-timeout"
    ),
    pytest.param(
        ReadTimeoutError(endpoint_url=UNREACHABLE_ENDPOINT), id="read-timeout"
    ),
    pytest.param(NoCredentialsError(), id="no-credentials"),
]
CLIENT_PROVIDER_FAILURES = [
    pytest.param(NoCredentialsError(), id="no-credentials"),
    pytest.param(NoRegionError(), id="no-region"),
]


class BrokenStream(io.BytesIO):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def read(self, size: int | None = -1) -> bytes:
        raise self._error


def truncated_body() -> StreamingBody:
    return StreamingBody(io.BytesIO(b'{"version": 1'), 1024)


def dropped_connection_body() -> StreamingBody:
    return StreamingBody(BrokenStream(ProtocolError("connection broken")), 1024)


BODIES_THAT_FAIL_WHILE_READING = [
    pytest.param(truncated_body, id="truncated"),
    pytest.param(dropped_connection_body, id="dropped-connection"),
]
BOTOCORE_ERRORS_WHILE_READING = [
    pytest.param(
        ReadTimeoutError(endpoint_url=UNREACHABLE_ENDPOINT), id="read-timeout"
    ),
    pytest.param(
        ConnectionClosedError(endpoint_url=UNREACHABLE_ENDPOINT),
        id="connection-closed",
    ),
    pytest.param(ResponseStreamingError(error="stream reset"), id="response-streaming"),
]
LOCAL_FILES_IN_ANOTHER_ENCODING = [
    pytest.param(
        codecs.BOM_UTF16_LE + READABLE_TEXT.encode("utf-16-le"), id="utf-16-with-mark"
    ),
    pytest.param(b'{"city": "\xed\xa0\x80"}', id="encoded-surrogate"),
    pytest.param(b'{"city": "\xe6\x97"}', id="truncated-multibyte-character"),
    pytest.param('{"city": "zürich"}'.encode("latin-1"), id="latin-1"),
]
LOOKALIKE_KEYS = [
    pytest.param("config/Crawlio.config.json", id="other-case"),
    pytest.param("config/crawlio.config.json ", id="trailing-space"),
    pytest.param("./config/crawlio.config.json", id="dot-slash-prefix"),
    pytest.param("/config/crawlio.config.json", id="leading-slash"),
    pytest.param("config//crawlio.config.json", id="doubled-slash"),
]
UNUSABLE_BUCKETS = [
    pytest.param("Example_Lake", id="uppercase-and-underscore"),
    pytest.param("ab", id="too-short"),
    pytest.param("example lake", id="space"),
]


class FailingGetObject:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def __call__(self, **_event: object) -> NoReturn:
        raise self._error


def client_failing_with(error: Exception) -> S3Client:
    client = boto3.client("s3", region_name=REGION)
    client.meta.events.register("before-call.s3.GetObject", FailingGetObject(error))

    return client


def client_that_returns(body: StreamingBody) -> tuple[S3Client, Stubber]:
    client = boto3.client("s3", region_name=REGION)
    stubber = Stubber(client)
    stubber.add_response("get_object", {"Body": body})

    return client, stubber


def provider_failing_with(error: Exception) -> Callable[[], S3Client]:
    def provide() -> S3Client:
        raise error

    return provide


def valid_config_text() -> str:
    document = {
        "version": 1,
        "deployment": DEPLOYMENT,
        "defaults": {"database": "example_db"},
        "tables": [
            {
                "name": "inventory",
                "location": "s3://example-lake/lake/inventory/",
                "format": {"type": "parquet"},
            },
            {
                "name": "rates",
                "location": "s3://example-lake/lake/rates/",
                "format": {"type": "parquet"},
            },
        ],
    }

    return json.dumps(document, indent=2) + "\n"


def refuse_to_build_a_client() -> S3Client:
    raise AssertionError("a local path must not build an S3 client")


def refuse_to_be_used() -> NoReturn:
    raise AssertionError("a local path must not touch the object store")


class UntouchableObjectStore:
    def open(self, *_arguments: object, **_keywords: object) -> NoReturn:
        refuse_to_be_used()

    def head(self, *_arguments: object, **_keywords: object) -> NoReturn:
        refuse_to_be_used()

    def list_prefixes(self, *_arguments: object, **_keywords: object) -> NoReturn:
        refuse_to_be_used()

    def list_objects(self, *_arguments: object, **_keywords: object) -> NoReturn:
        refuse_to_be_used()


def store_object(client: S3Client, body: bytes, location: ObjectKey) -> None:
    client.put_object(Bucket=location.bucket, Key=location.key, Body=body)


def write_file(directory: Path, body: bytes, name: str = "crawlio.config.json") -> Path:
    path = directory / name
    path.write_bytes(body)

    return path


class ClientProvider:
    def __init__(self, client: S3Client) -> None:
        self.client = client
        self.call_count = 0

    def __call__(self) -> S3Client:
        self.call_count += 1

        return self.client


@pytest.fixture
def s3_client() -> Iterator[S3Client]:
    with mock_aws():
        yield boto3.client("s3", region_name=REGION)


@pytest.fixture
def lake_client(s3_client: S3Client) -> S3Client:
    s3_client.create_bucket(Bucket=BUCKET)

    return s3_client


class TestReadingALocalFile:
    @pytest.fixture
    def source(self) -> ConfigSource:
        return ConfigSource(S3ConfigObjects(refuse_to_build_a_client))

    def test_returns_the_exact_text_of_the_file(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, READABLE_TEXT.encode())

        text = source.read(path)

        assert text == READABLE_TEXT

    def test_tolerates_a_utf8_byte_order_mark(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, BYTE_ORDER_MARK + READABLE_TEXT.encode())

        text = source.read(path)

        assert text == READABLE_TEXT

    def test_reads_an_invalid_document_without_validating_it(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, b"{not json")

        text = source.read(path)

        assert text == "{not json"

    def test_loads_a_valid_config(self, source: ConfigSource, tmp_path: Path) -> None:
        path = write_file(tmp_path, valid_config_text().encode())

        config = source.load(path)

        assert config.deployment == DEPLOYMENT
        assert [table.name for table in config.tables] == TABLE_NAMES
        assert config.defaults.database == "example_db"

    def test_loads_a_valid_config_that_starts_with_a_byte_order_mark(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, BYTE_ORDER_MARK + valid_config_text().encode())

        config = source.load(path)

        assert config.deployment == DEPLOYMENT

    def test_never_builds_an_s3_client(
        self, lake_client: S3Client, tmp_path: Path
    ) -> None:
        provider = ClientProvider(lake_client)
        path = write_file(tmp_path, valid_config_text().encode())

        ConfigSource(S3ConfigObjects(provider)).read(path)
        ConfigSource(S3ConfigObjects(provider)).load(path)

        assert provider.call_count == 0

    @pytest.mark.parametrize("document", INVALID_DOCUMENTS)
    def test_reports_an_invalid_document_as_a_config_error(
        self, source: ConfigSource, tmp_path: Path, document: str
    ) -> None:
        path = write_file(tmp_path, document.encode())

        with pytest.raises(ConfigError):
            source.load(path)

    @pytest.mark.parametrize("document", BLANK_DOCUMENTS)
    def test_reports_a_blank_file_as_a_config_error(
        self, source: ConfigSource, tmp_path: Path, document: bytes
    ) -> None:
        path = write_file(tmp_path, document)

        with pytest.raises(ConfigError):
            source.load(path)

    def test_reads_a_file_whose_path_has_spaces_and_non_ascii_characters(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        directory = tmp_path / "config files ünï"
        directory.mkdir()
        path = write_file(directory, READABLE_TEXT.encode(), "crawlio ünï.config.json")

        text = source.read(path)

        assert text == READABLE_TEXT

    def test_reads_a_path_relative_to_the_working_directory(
        self, source: ConfigSource, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_file(tmp_path, valid_config_text().encode())
        monkeypatch.chdir(tmp_path)

        config = source.load(Path("crawlio.config.json"))

        assert config.deployment == DEPLOYMENT


class TestFailingToReadALocalFile:
    @pytest.fixture
    def source(self) -> ConfigSource:
        return ConfigSource(S3ConfigObjects(refuse_to_build_a_client))

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_path_of_a_missing_file(
        self,
        source: ConfigSource,
        tmp_path: Path,
        operation: Callable[[ConfigSource, Path], object],
    ) -> None:
        path = tmp_path / "absent.config.json"

        with pytest.raises(ConfigSourceError, match=re.escape(str(path))):
            operation(source, path)

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_path_of_a_directory(
        self,
        source: ConfigSource,
        tmp_path: Path,
        operation: Callable[[ConfigSource, Path], object],
    ) -> None:
        path = tmp_path / "config-directory"
        path.mkdir()

        with pytest.raises(ConfigSourceError, match=re.escape(str(path))):
            operation(source, path)

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_path_of_a_file_that_is_not_utf8(
        self,
        source: ConfigSource,
        tmp_path: Path,
        operation: Callable[[ConfigSource, Path], object],
    ) -> None:
        path = write_file(tmp_path, UNDECODABLE_BYTES)

        with pytest.raises(ConfigSourceError, match=re.escape(str(path))):
            operation(source, path)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_path_of_an_unreadable_file(
        self,
        source: ConfigSource,
        tmp_path: Path,
        operation: Callable[[ConfigSource, Path], object],
    ) -> None:
        path = write_file(tmp_path, valid_config_text().encode())
        path.chmod(0o000)

        with pytest.raises(ConfigSourceError, match=re.escape(str(path))):
            operation(source, path)


class TestReadingFromS3:
    @pytest.fixture
    def provider(self, lake_client: S3Client) -> ClientProvider:
        return ClientProvider(lake_client)

    @pytest.fixture
    def source(self, provider: ClientProvider) -> ConfigSource:
        return ConfigSource(S3ConfigObjects(provider))

    def test_returns_the_exact_text_of_the_object(
        self, source: ConfigSource, lake_client: S3Client
    ) -> None:
        store_object(lake_client, READABLE_TEXT.encode(), CONFIG_OBJECT)

        text = source.read(CONFIG_OBJECT)

        assert text == READABLE_TEXT

    def test_tolerates_a_utf8_byte_order_mark(
        self, source: ConfigSource, lake_client: S3Client
    ) -> None:
        store_object(
            lake_client, BYTE_ORDER_MARK + READABLE_TEXT.encode(), CONFIG_OBJECT
        )

        text = source.read(CONFIG_OBJECT)

        assert text == READABLE_TEXT

    def test_reads_an_invalid_document_without_validating_it(
        self, source: ConfigSource, lake_client: S3Client
    ) -> None:
        store_object(lake_client, b"{not json", CONFIG_OBJECT)

        text = source.read(CONFIG_OBJECT)

        assert text == "{not json"

    def test_loads_a_valid_config(
        self, source: ConfigSource, lake_client: S3Client
    ) -> None:
        store_object(lake_client, valid_config_text().encode(), CONFIG_OBJECT)

        config = source.load(CONFIG_OBJECT)

        assert config.deployment == DEPLOYMENT
        assert [table.name for table in config.tables] == TABLE_NAMES
        assert config.defaults.database == "example_db"

    def test_loads_a_valid_config_that_starts_with_a_byte_order_mark(
        self, source: ConfigSource, lake_client: S3Client
    ) -> None:
        body = BYTE_ORDER_MARK + valid_config_text().encode()
        store_object(lake_client, body, CONFIG_OBJECT)

        config = source.load(CONFIG_OBJECT)

        assert config.deployment == DEPLOYMENT

    def test_asks_the_provider_for_a_client_when_it_reads(
        self,
        source: ConfigSource,
        provider: ClientProvider,
        lake_client: S3Client,
    ) -> None:
        store_object(lake_client, valid_config_text().encode(), CONFIG_OBJECT)

        source.read(CONFIG_OBJECT)

        assert provider.call_count == 1

    def test_does_not_ask_the_provider_for_a_client_before_it_reads(
        self, provider: ClientProvider
    ) -> None:
        ConfigSource(S3ConfigObjects(provider))

        assert provider.call_count == 0

    @pytest.mark.parametrize("document", INVALID_DOCUMENTS)
    def test_reports_an_invalid_document_as_a_config_error(
        self, source: ConfigSource, lake_client: S3Client, document: str
    ) -> None:
        store_object(lake_client, document.encode(), CONFIG_OBJECT)

        with pytest.raises(ConfigError):
            source.load(CONFIG_OBJECT)

    @pytest.mark.parametrize("document", BLANK_DOCUMENTS)
    def test_reports_a_blank_object_as_a_config_error(
        self, source: ConfigSource, lake_client: S3Client, document: bytes
    ) -> None:
        store_object(lake_client, document, CONFIG_OBJECT)

        with pytest.raises(ConfigError):
            source.load(CONFIG_OBJECT)

    @pytest.mark.parametrize("key", AWKWARD_KEYS)
    def test_reads_an_object_whose_key_has_awkward_characters(
        self, source: ConfigSource, lake_client: S3Client, key: str
    ) -> None:
        location = ObjectKey(BUCKET, key)
        store_object(lake_client, READABLE_TEXT.encode(), location)

        text = source.read(location)

        assert text == READABLE_TEXT


class TestFailingToReadFromS3:
    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_uri_and_the_code_of_a_missing_key(
        self,
        lake_client: S3Client,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        source = ConfigSource(S3ConfigObjects(ClientProvider(lake_client)))

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, MISSING_KEY_OBJECT)

        assert MISSING_KEY_OBJECT.uri in str(raised.value)
        assert "NoSuchKey" in str(raised.value)

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_uri_and_the_code_of_a_missing_bucket(
        self,
        s3_client: S3Client,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        source = ConfigSource(S3ConfigObjects(ClientProvider(s3_client)))

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, MISSING_BUCKET_OBJECT)

        assert MISSING_BUCKET_OBJECT.uri in str(raised.value)
        assert "NoSuchBucket" in str(raised.value)

    def test_names_the_uri_and_the_code_of_a_denied_request(self) -> None:
        client = boto3.client("s3", region_name=REGION)
        stubber = Stubber(client)
        stubber.add_client_error(
            "get_object",
            service_error_code="AccessDenied",
            expected_params={"Bucket": BUCKET, "Key": CONFIG_KEY},
        )
        source = ConfigSource(S3ConfigObjects(ClientProvider(client)))

        with stubber, pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert CONFIG_OBJECT.uri in str(raised.value)
        assert "AccessDenied" in str(raised.value)

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_uri_of_an_object_that_is_not_utf8(
        self,
        lake_client: S3Client,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        store_object(lake_client, UNDECODABLE_BYTES, CONFIG_OBJECT)
        source = ConfigSource(S3ConfigObjects(ClientProvider(lake_client)))

        with pytest.raises(ConfigSourceError, match=re.escape(CONFIG_OBJECT.uri)):
            operation(source, CONFIG_OBJECT)


class TestFailingToCompleteAnS3Read:
    @pytest.mark.parametrize("failure", ERRORS_WITHOUT_A_CODE)
    def test_reports_an_error_response_that_carries_no_code_as_unknown(
        self, failure: ClientError
    ) -> None:
        source = ConfigSource(
            S3ConfigObjects(ClientProvider(client_failing_with(failure)))
        )

        with pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: Unknown"
        )

    @pytest.mark.parametrize("failure", BOTOCORE_FAILURES)
    def test_names_the_uri_and_the_error_of_a_failure_that_gets_no_response(
        self, failure: Exception
    ) -> None:
        source = ConfigSource(
            S3ConfigObjects(ClientProvider(client_failing_with(failure)))
        )

        with pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: {failure}"
        )

    @pytest.mark.parametrize("failure", CLIENT_PROVIDER_FAILURES)
    def test_names_the_uri_and_the_error_when_the_client_provider_fails(
        self, failure: Exception
    ) -> None:
        source = ConfigSource(S3ConfigObjects(provider_failing_with(failure)))

        with pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: {failure}"
        )

    @pytest.mark.parametrize("make_body", BODIES_THAT_FAIL_WHILE_READING)
    def test_names_the_uri_of_a_body_that_fails_while_it_is_read(
        self, make_body: Callable[[], StreamingBody]
    ) -> None:
        client, stubber = client_that_returns(make_body())
        source = ConfigSource(S3ConfigObjects(ClientProvider(client)))

        with stubber, pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert CONFIG_OBJECT.uri in str(raised.value)


class TestReadingFromAnObjectStore:
    @pytest.fixture
    def store(self) -> InMemoryObjectStore:
        return InMemoryObjectStore()

    @pytest.fixture
    def source(self, store: InMemoryObjectStore) -> ConfigSource:
        return ConfigSource(StoredConfigObjects(store))

    def test_returns_the_exact_text_of_a_nested_object(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(CONFIG_OBJECT, READABLE_TEXT.encode())

        text = source.read(CONFIG_OBJECT)

        assert text == READABLE_TEXT

    def test_returns_the_exact_text_of_a_top_level_object(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(TOP_LEVEL_OBJECT, READABLE_TEXT.encode())

        text = source.read(TOP_LEVEL_OBJECT)

        assert text == READABLE_TEXT

    @pytest.mark.parametrize("key", SIBLING_KEYS)
    def test_picks_the_exact_key_when_siblings_share_its_prefix(
        self, source: ConfigSource, store: InMemoryObjectStore, key: str
    ) -> None:
        for sibling_key in SIBLING_KEYS:
            store.put(ObjectKey(BUCKET, sibling_key), sibling_key.encode())

        text = source.read(ObjectKey(BUCKET, key))

        assert text == key

    def test_picks_the_object_of_the_requested_bucket(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(OTHER_BUCKET_OBJECT, b"other bucket")
        store.put(CONFIG_OBJECT, READABLE_TEXT.encode())

        text = source.read(CONFIG_OBJECT)

        assert text == READABLE_TEXT

    def test_tolerates_a_utf8_byte_order_mark(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(CONFIG_OBJECT, BYTE_ORDER_MARK + READABLE_TEXT.encode())

        text = source.read(CONFIG_OBJECT)

        assert text == READABLE_TEXT

    def test_returns_empty_text_for_an_empty_object(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(CONFIG_OBJECT, b"")

        text = source.read(CONFIG_OBJECT)

        assert text == ""

    @pytest.mark.parametrize("key", AWKWARD_KEYS)
    def test_reads_an_object_whose_key_has_awkward_characters(
        self, source: ConfigSource, store: InMemoryObjectStore, key: str
    ) -> None:
        location = ObjectKey(BUCKET, key)
        store.put(location, READABLE_TEXT.encode())

        text = source.read(location)

        assert text == READABLE_TEXT

    def test_loads_a_valid_config(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        store.put(CONFIG_OBJECT, valid_config_text().encode())

        config = source.load(CONFIG_OBJECT)

        assert config.deployment == DEPLOYMENT
        assert [table.name for table in config.tables] == TABLE_NAMES
        assert config.defaults.database == "example_db"

    @pytest.mark.parametrize("document", INVALID_DOCUMENTS)
    def test_reports_an_invalid_document_as_a_config_error(
        self, source: ConfigSource, store: InMemoryObjectStore, document: str
    ) -> None:
        store.put(CONFIG_OBJECT, document.encode())

        with pytest.raises(ConfigError):
            source.load(CONFIG_OBJECT)

    @pytest.mark.parametrize("document", BLANK_DOCUMENTS)
    def test_reports_a_blank_object_as_a_config_error(
        self, source: ConfigSource, store: InMemoryObjectStore, document: bytes
    ) -> None:
        store.put(CONFIG_OBJECT, document)

        with pytest.raises(ConfigError):
            source.load(CONFIG_OBJECT)

    def test_never_touches_the_object_store_for_a_local_path(
        self, tmp_path: Path
    ) -> None:
        source = ConfigSource(StoredConfigObjects(UntouchableObjectStore()))
        path = write_file(tmp_path, valid_config_text().encode())

        text = source.read(path)
        config = source.load(path)

        assert text == valid_config_text()
        assert config.deployment == DEPLOYMENT


class TestFailingToReadFromAnObjectStore:
    @pytest.fixture
    def store(self) -> InMemoryObjectStore:
        return InMemoryObjectStore()

    @pytest.fixture
    def source(self, store: InMemoryObjectStore) -> ConfigSource:
        return ConfigSource(StoredConfigObjects(store))

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    @pytest.mark.parametrize("location", [MISSING_KEY_OBJECT, MISSING_TOP_LEVEL_OBJECT])
    def test_names_the_uri_and_the_code_of_a_missing_key(
        self,
        source: ConfigSource,
        operation: Callable[[ConfigSource, ObjectKey], object],
        location: ObjectKey,
    ) -> None:
        with pytest.raises(ConfigSourceError) as raised:
            operation(source, location)

        assert str(raised.value) == (
            f"cannot read config object s3://{location.bucket}/{location.key}: "
            "NoSuchKey"
        )

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_does_not_find_a_key_that_is_stored_in_another_bucket(
        self,
        source: ConfigSource,
        store: InMemoryObjectStore,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        store.put(OTHER_BUCKET_OBJECT, valid_config_text().encode())

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: NoSuchKey"
        )

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_does_not_find_a_key_that_only_a_sibling_extends(
        self,
        source: ConfigSource,
        store: InMemoryObjectStore,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        store.put(ObjectKey(BUCKET, f"{CONFIG_KEY}.bak"), valid_config_text().encode())

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: NoSuchKey"
        )

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_uri_of_an_object_that_is_not_utf8(
        self,
        source: ConfigSource,
        store: InMemoryObjectStore,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        store.put(CONFIG_OBJECT, UNDECODABLE_BYTES)

        with pytest.raises(ConfigSourceError, match=re.escape(CONFIG_OBJECT.uri)):
            operation(source, CONFIG_OBJECT)


class TestFailingToDecodeALocalFile:
    @pytest.fixture
    def source(self) -> ConfigSource:
        return ConfigSource(S3ConfigObjects(refuse_to_build_a_client))

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    @pytest.mark.parametrize("body", LOCAL_FILES_IN_ANOTHER_ENCODING)
    def test_names_the_path_of_a_file_in_another_encoding(
        self,
        source: ConfigSource,
        tmp_path: Path,
        operation: Callable[[ConfigSource, Path], object],
        body: bytes,
    ) -> None:
        path = write_file(tmp_path, body)

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, path)

        assert str(raised.value).startswith(f"config {path} is not valid UTF-8")

    def test_keeps_a_second_byte_order_mark_in_the_text(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, BYTE_ORDER_MARK * 2 + READABLE_TEXT.encode())

        text = source.read(path)

        assert text == "\ufeff" + READABLE_TEXT

    def test_reports_a_second_byte_order_mark_as_a_config_error_on_load(
        self, source: ConfigSource, tmp_path: Path
    ) -> None:
        path = write_file(tmp_path, BYTE_ORDER_MARK * 2 + valid_config_text().encode())

        with pytest.raises(ConfigError):
            source.load(path)


class TestReadingObjectStoreKeyEdges:
    @pytest.fixture
    def store(self) -> InMemoryObjectStore:
        return InMemoryObjectStore()

    @pytest.fixture
    def source(self, store: InMemoryObjectStore) -> ConfigSource:
        return ConfigSource(StoredConfigObjects(store))

    def test_returns_empty_text_for_a_key_that_ends_in_a_slash(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        marker = ObjectKey(BUCKET, "config/folder/")
        store.put(marker, b"")

        text = source.read(marker)

        assert text == ""

    def test_reports_a_directory_marker_as_a_config_error_on_load(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        marker = ObjectKey(BUCKET, "config/folder/")
        store.put(marker, b"")

        with pytest.raises(ConfigError):
            source.load(marker)

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    def test_names_the_uri_of_a_missing_key_that_ends_in_a_slash(
        self,
        source: ConfigSource,
        operation: Callable[[ConfigSource, ObjectKey], object],
    ) -> None:
        marker = ObjectKey(BUCKET, "config/folder/")

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, marker)

        assert str(raised.value) == (
            f"cannot read config object {marker.uri}: NoSuchKey"
        )

    @pytest.mark.parametrize(
        "key",
        [
            pytest.param("/crawlio.config.json", id="leading-slash"),
            pytest.param("config//crawlio.config.json", id="doubled-slash"),
            pytest.param("/", id="slash-only-name"),
        ],
    )
    def test_reads_a_key_with_empty_path_segments_exactly(
        self, source: ConfigSource, store: InMemoryObjectStore, key: str
    ) -> None:
        location = ObjectKey(BUCKET, key)
        store.put(location, READABLE_TEXT.encode())

        text = source.read(location)

        assert text == READABLE_TEXT

    def test_reads_a_deeply_nested_key_exactly(
        self, source: ConfigSource, store: InMemoryObjectStore
    ) -> None:
        deep_key = "/".join([f"level{depth}" for depth in range(60)] + ["config.json"])
        shallow_key = "level0/config.json"
        store.put(ObjectKey(BUCKET, shallow_key), b"shallow")
        store.put(ObjectKey(BUCKET, deep_key), READABLE_TEXT.encode())

        text = source.read(ObjectKey(BUCKET, deep_key))

        assert text == READABLE_TEXT

    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    @pytest.mark.parametrize("key", LOOKALIKE_KEYS)
    def test_does_not_find_a_key_that_only_looks_like_the_stored_one(
        self,
        source: ConfigSource,
        store: InMemoryObjectStore,
        operation: Callable[[ConfigSource, ObjectKey], object],
        key: str,
    ) -> None:
        store.put(CONFIG_OBJECT, valid_config_text().encode())
        lookalike = ObjectKey(BUCKET, key)

        with pytest.raises(ConfigSourceError) as raised:
            operation(source, lookalike)

        assert str(raised.value) == (
            f"cannot read config object {lookalike.uri}: NoSuchKey"
        )

    def test_reads_the_latest_content_of_a_versioned_object(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        store.put(CONFIG_OBJECT, b"first")
        store.put(CONFIG_OBJECT, b"second")

        text = ConfigSource(StoredConfigObjects(store)).read(CONFIG_OBJECT)

        assert text == "second"

    def test_does_not_find_a_versioned_object_that_was_deleted(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        store.put(CONFIG_OBJECT, valid_config_text().encode())
        store.delete(CONFIG_OBJECT)

        with pytest.raises(ConfigSourceError) as raised:
            ConfigSource(StoredConfigObjects(store)).read(CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: NoSuchKey"
        )

    @pytest.mark.parametrize("bucket", UNUSABLE_BUCKETS)
    def test_names_the_uri_of_a_bucket_name_s3_could_not_hold(
        self, source: ConfigSource, bucket: str
    ) -> None:
        location = ObjectKey(bucket, CONFIG_KEY)

        with pytest.raises(ConfigSourceError, match=re.escape(location.uri)):
            source.read(location)


class TestFailingToReadAnS3BodyWithABotocoreError:
    @pytest.mark.parametrize("operation", FAILING_OPERATIONS)
    @pytest.mark.parametrize("failure", BOTOCORE_ERRORS_WHILE_READING)
    def test_names_the_uri_and_chains_the_error_of_a_body_that_fails_while_it_is_read(
        self,
        operation: Callable[[ConfigSource, ObjectKey], object],
        failure: BotoCoreError,
    ) -> None:
        client, stubber = client_that_returns(
            StreamingBody(BrokenStream(failure), 1024)
        )
        source = ConfigSource(S3ConfigObjects(ClientProvider(client)))

        with stubber, pytest.raises(ConfigSourceError) as raised:
            operation(source, CONFIG_OBJECT)

        assert str(raised.value) == (
            f"cannot read config object {CONFIG_OBJECT.uri}: {failure}"
        )
        assert raised.value.__cause__ is failure

    @pytest.mark.parametrize("make_body", BODIES_THAT_FAIL_WHILE_READING)
    def test_chains_the_botocore_error_that_the_body_raised(
        self, make_body: Callable[[], StreamingBody]
    ) -> None:
        client, stubber = client_that_returns(make_body())
        source = ConfigSource(S3ConfigObjects(ClientProvider(client)))

        with stubber, pytest.raises(ConfigSourceError) as raised:
            source.read(CONFIG_OBJECT)

        assert isinstance(raised.value.__cause__, BotoCoreError)
        assert str(raised.value).endswith(str(raised.value.__cause__))


class TestAwsGuardForHandlerTests:
    def test_blocks_a_call_that_would_reach_the_network(self) -> None:
        client = boto3.client("s3", region_name=REGION)

        with pytest.raises(RealAwsCallBlocked, match="GET https://s3"):
            client.list_buckets()
