import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

import boto3
from botocore.awsrequest import AWSPreparedRequest
from botocore.model import OperationModel
from crawlio.domain.contract import TableMode
from crawlio.domain.events import (
    Envelope,
    EnvelopeFactory,
    EventOrigin,
    LayoutViolation,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    CONFIG_URI_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
    RuntimeSettings,
)
from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource, Table
from mypy_boto3_events import EventBridgeClient
from mypy_boto3_glue import GlueClient
from mypy_boto3_glue.type_defs import ColumnTypeDef, TableInputTypeDef
from mypy_boto3_s3 import S3Client
from mypy_boto3_sqs import SQSClient
from mypy_boto3_sqs.type_defs import MessageTypeDef

from ..adapters.aws.conftest import FAKE_CREDENTIAL_VALUE, REGION
from .runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    inventory_key,
    inventory_parquet,
)

STATE_TABLE = "crawlio-state"
OBJECTS_TABLE = "crawlio-objects"
ARCHIVE_PREFIX = "crawlio-archive/"
CONFIG_KEY = "config/crawlio.config.json"
CONFIG_URI = f"s3://{BUCKET}/{CONFIG_KEY}"
ARCHIVE_URI = f"s3://{BUCKET}/{ARCHIVE_PREFIX}"
INDEX_NAME = "gsi1"
EXPIRY_ATTRIBUTE = "expiresAt"
PARQUET_INPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
PARQUET_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
PARQUET_SERDE = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
ID_COLUMN: ColumnTypeDef = {"Name": "id", "Type": "bigint"}
NAME_COLUMN: ColumnTypeDef = {"Name": "name", "Type": "string"}
EXAMPLE_ACCESS_KEY_ID = "example-access-key-id"
EXAMPLE_SESSION_TOKEN = "example-session-token-value"
REGION_VARIABLE = "AWS_DEFAULT_REGION"
CONFIG_FILE_VARIABLE = "AWS_CONFIG_FILE"
EVENT_SOURCE = "crawlio"
INBOX_RULE_NAME = "crawlio-inbox-rule"
INBOX_TARGET_ID = "crawlio-inbox"
INBOX_BATCH_SIZE = 10
CREDENTIAL_SCOPE = re.compile(
    r"Credential=(?P<access_key_id>[^/]+)/\d{8}/(?P<region>[^/]+)"
    r"/(?P<service>[^/]+)/aws4_request"
)


def new_session(
    region_name: str | None = REGION,
    access_key_id: str = FAKE_CREDENTIAL_VALUE,
    session_token: str = FAKE_CREDENTIAL_VALUE,
) -> boto3.Session:
    return boto3.Session(
        aws_access_key_id=access_key_id,
        aws_secret_access_key=FAKE_CREDENTIAL_VALUE,
        aws_session_token=session_token,
        region_name=region_name,
    )


def environment_region_session() -> boto3.Session:
    return new_session(region_name=None)


@dataclass(frozen=True, slots=True)
class SigningScope:
    access_key_id: str
    region: str
    service: str


class SignedRequests:
    def __init__(self, session: boto3.Session) -> None:
        self.scopes: list[SigningScope] = []
        session.events.register("before-send", self._record)

    def _record(self, request: AWSPreparedRequest, **_keywords: object) -> None:
        authorization = str(request.headers["Authorization"])
        scope = CREDENTIAL_SCOPE.search(authorization)
        assert scope is not None
        self.scopes.append(SigningScope(**scope.groupdict()))


class RequestedOperations:
    def __init__(self, session: boto3.Session) -> None:
        self.names: list[str] = []
        session.events.register("before-call", self._record)

    def _record(self, model: OperationModel, **_keywords: object) -> None:
        self.names.append(f"{model.service_model.service_name}:{model.name}")


class CreatedClients:
    def __init__(self, session: boto3.Session) -> None:
        self.services: list[str] = []
        session.events.register("creating-client-class", self._record)

    def _record(self, event_name: str, **_keywords: object) -> None:
        self.services.append(event_name.removeprefix("creating-client-class."))


def runtime_environment(
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    return {
        CONFIG_URI_VARIABLE: CONFIG_URI,
        STATE_TABLE_VARIABLE: STATE_TABLE,
        OBJECTS_TABLE_VARIABLE: OBJECTS_TABLE,
        ARCHIVE_URI_VARIABLE: ARCHIVE_URI,
        **(overrides or {}),
    }


def runtime_settings() -> RuntimeSettings:
    return RuntimeSettings.from_environment(runtime_environment())


def stray_object_envelope() -> Envelope:
    stray_key = ObjectKey(BUCKET, "lake/inventory/stray-0.tmp")
    violation = LayoutViolation(INVENTORY_REF, stray_key, "outside the layout", NOW)

    return EnvelopeFactory(DEPLOYMENT, CRAWLIO_VERSION).wrap(
        violation, TableMode.ACTIVE, EventOrigin.NOTIFICATION, "correlation-1"
    )


def inventory_table_input(*columns: ColumnTypeDef) -> TableInputTypeDef:
    return {
        "Name": INVENTORY,
        "TableType": "EXTERNAL_TABLE",
        "PartitionKeys": [{"Name": "region", "Type": "string"}],
        "StorageDescriptor": {
            "Columns": list(columns),
            "Location": f"s3://{BUCKET}/lake/{INVENTORY}/",
            "InputFormat": PARQUET_INPUT_FORMAT,
            "OutputFormat": PARQUET_OUTPUT_FORMAT,
            "SerdeInfo": {"SerializationLibrary": PARQUET_SERDE},
        },
    }


@dataclass(frozen=True, slots=True)
class MotoLake:
    s3: S3Client
    glue: GlueClient
    events: EventBridgeClient
    dynamodb: DynamoDBServiceResource

    @classmethod
    def create(cls, session: boto3.Session, settings: RuntimeSettings) -> MotoLake:
        lake = cls(
            session.client("s3"),
            session.client("glue"),
            session.client("events"),
            session.resource("dynamodb"),
        )
        lake.s3.create_bucket(Bucket=BUCKET)
        lake.glue.create_database(DatabaseInput={"Name": DATABASE})
        lake.events.create_event_bus(Name=BUS_NAME)
        lake.create_state_table(settings.state_table)
        lake.create_objects_table(settings.objects_table)

        return lake

    def create_state_table(self, name: str) -> None:
        self._create_indexed_table(name)

    def create_objects_table(self, name: str) -> None:
        table = self._create_indexed_table(name)
        table.meta.client.update_time_to_live(
            TableName=name,
            TimeToLiveSpecification={
                "Enabled": True,
                "AttributeName": EXPIRY_ATTRIBUTE,
            },
        )

    def item_count(self, table_name: str) -> int:
        return self.dynamodb.Table(table_name).scan()["Count"]

    def put_text(self, key: str, text: str) -> None:
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=text.encode())

    def put_config(self, document: Mapping[str, object]) -> None:
        self.put_text(CONFIG_KEY, json.dumps(document))

    def read_text(self, key: str) -> str:
        return self.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()

    def store_inventory_object(self) -> ObjectVersion:
        key = inventory_key()
        self.s3.put_object(Bucket=key.bucket, Key=key.key, Body=inventory_parquet())
        stored = self.s3.head_object(Bucket=key.bucket, Key=key.key)

        return ObjectVersion(key, stored["ContentLength"], stored["ETag"])

    def create_inventory_table(self) -> None:
        self.glue.create_table(
            DatabaseName=DATABASE, TableInput=inventory_table_input(ID_COLUMN)
        )

    def add_name_column_to_inventory_table(self) -> None:
        self.glue.update_table(
            DatabaseName=DATABASE,
            TableInput=inventory_table_input(ID_COLUMN, NAME_COLUMN),
        )

    def _create_indexed_table(self, name: str) -> Table:
        return self.dynamodb.create_table(
            TableName=name,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "gsi1pk", "AttributeType": "S"},
                {"AttributeName": "gsi1sk", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": INDEX_NAME,
                    "KeySchema": [
                        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
                        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )


@dataclass(frozen=True, slots=True)
class BusInbox:
    sqs: SQSClient
    queue_url: str

    @classmethod
    def create(cls, session: boto3.Session, bus_name: str) -> BusInbox:
        sqs = session.client("sqs")
        queue_url = sqs.create_queue(QueueName=f"inbox-{bus_name}")["QueueUrl"]
        queue_arn = sqs.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        events = session.client("events")
        events.put_rule(
            Name=INBOX_RULE_NAME,
            EventBusName=bus_name,
            EventPattern=json.dumps({"source": [EVENT_SOURCE]}),
        )
        events.put_targets(
            Rule=INBOX_RULE_NAME,
            EventBusName=bus_name,
            Targets=[{"Id": INBOX_TARGET_ID, "Arn": queue_arn}],
        )

        return cls(sqs, queue_url)

    def delivered_envelope_ids(self) -> list[str]:
        ids: list[str] = []
        while messages := self._receive_messages():
            ids.extend(
                json.loads(message["Body"])["detail"]["id"] for message in messages
            )

        return sorted(ids)

    def _receive_messages(self) -> list[MessageTypeDef]:
        response = self.sqs.receive_message(
            QueueUrl=self.queue_url, MaxNumberOfMessages=INBOX_BATCH_SIZE
        )

        return response.get("Messages", [])
