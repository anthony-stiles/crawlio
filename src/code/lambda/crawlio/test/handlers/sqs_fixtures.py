import json
from collections.abc import Iterable, Mapping
from urllib.parse import quote_plus

from crawlio.domain.identity import ObjectKey, ObjectVersion

from .runtime_fixtures import BUCKET

S3_EVENT_TIME = "2026-10-28T15:30:00.000Z"
EVENTBRIDGE_TIME = "2026-10-28T15:30:00Z"
S3_TEST_EVENT_TIME = "2026-10-28T15:00:00.000Z"
CREATED_EVENT_NAME = "ObjectCreated:Put"
REMOVED_EVENT_NAME = "ObjectRemoved:Delete"
RESTORE_EVENT_NAME = "ObjectRestore:Completed"
SNS_TOPIC_ARN = "arn:aws:sns:us-east-1:123456789012:example-lake-object-events"
INGEST_QUEUE_ARN = "arn:aws:sqs:us-east-1:123456789012:example-ingest"
FIRST_DELIVERY = 1


def sqs_event(*records: Mapping[str, object]) -> dict[str, object]:
    return {"Records": list(records)}


def receipt_handle_for(message_id: str) -> str:
    return f"handle-{message_id}"


def sqs_record(
    message_id: str,
    body: str,
    *,
    receive_count: int = FIRST_DELIVERY,
    queue_arn: str = INGEST_QUEUE_ARN,
) -> dict[str, object]:
    return sqs_record_with_raw_body(
        message_id, body, receive_count=receive_count, queue_arn=queue_arn
    )


def sqs_record_with_raw_body(
    message_id: str,
    body: object,
    *,
    receive_count: int = FIRST_DELIVERY,
    queue_arn: str = INGEST_QUEUE_ARN,
) -> dict[str, object]:
    delivered = sqs_record_without_body(
        message_id, receive_count=receive_count, queue_arn=queue_arn
    )

    return {**delivered, "body": body}


def sqs_record_without_body(
    message_id: str,
    *,
    receive_count: int = FIRST_DELIVERY,
    queue_arn: str = INGEST_QUEUE_ARN,
) -> dict[str, object]:
    return {
        "messageId": message_id,
        "receiptHandle": receipt_handle_for(message_id),
        "attributes": {"ApproximateReceiveCount": str(receive_count)},
        "eventSourceARN": queue_arn,
        "eventSource": "aws:sqs",
    }


def created_notification(*versions: ObjectVersion) -> str:
    return _records_body(_created_record(CREATED_EVENT_NAME, v) for v in versions)


def removed_notification(*keys: ObjectKey) -> str:
    return _records_body(_removed_record(key) for key in keys)


def restore_completed_notification(version: ObjectVersion) -> str:
    return _records_body([_created_record(RESTORE_EVENT_NAME, version)])


def s3_test_event_notification() -> str:
    return json.dumps(
        {
            "Service": "Amazon S3",
            "Event": "s3:TestEvent",
            "Time": S3_TEST_EVENT_TIME,
            "Bucket": BUCKET,
            "RequestId": "EXAMPLE5A1B2C3D4",
            "HostId": "EXAMPLE/hostid/9f8e7d6c5b4a",
        }
    )


def sns_notification(message: str) -> str:
    return json.dumps(
        {
            "Type": "Notification",
            "MessageId": "22b80b92-fdea-4c2c-8f9d-bdfb0c7bf324",
            "TopicArn": SNS_TOPIC_ARN,
            "Subject": "Amazon S3 Notification",
            "Message": message,
            "Timestamp": S3_EVENT_TIME,
        }
    )


def eventbridge_created_notification(version: ObjectVersion) -> str:
    return _eventbridge_body(
        "Object Created", version.key.bucket, _eventbridge_created_object(version)
    )


def eventbridge_removed_notification(key: ObjectKey) -> str:
    return _eventbridge_body("Object Deleted", key.bucket, {"key": key.key})


def eventbridge_restore_completed_notification(version: ObjectVersion) -> str:
    return _eventbridge_body(
        "Object Restore Completed",
        version.key.bucket,
        _eventbridge_created_object(version),
    )


def _records_body(records: Iterable[Mapping[str, object]]) -> str:
    return json.dumps({"Records": list(records)})


def _created_record(event_name: str, version: ObjectVersion) -> dict[str, object]:
    s3_object: dict[str, object] = {
        "key": quote_plus(version.key.key, safe="/"),
        "size": version.size,
        "eTag": version.etag,
        **_optional_text("sequencer", version.sequencer),
        **_optional_text("versionId", version.version_id),
    }

    return _s3_record(event_name, version.key.bucket, s3_object)


def _removed_record(key: ObjectKey) -> dict[str, object]:
    s3_object: dict[str, object] = {"key": quote_plus(key.key, safe="/")}

    return _s3_record(REMOVED_EVENT_NAME, key.bucket, s3_object)


def _s3_record(
    event_name: str, bucket: str, s3_object: Mapping[str, object]
) -> dict[str, object]:
    return {
        "eventVersion": "2.1",
        "eventSource": "aws:s3",
        "awsRegion": "us-east-1",
        "eventTime": S3_EVENT_TIME,
        "eventName": event_name,
        "s3": {
            "s3SchemaVersion": "1.0",
            "configurationId": "crawlio-object-events",
            "bucket": {"name": bucket},
            "object": dict(s3_object),
        },
    }


def _eventbridge_created_object(version: ObjectVersion) -> dict[str, object]:
    return {
        "key": version.key.key,
        "size": version.size,
        "etag": version.etag,
        **_optional_text("sequencer", version.sequencer),
        **_optional_text("version-id", version.version_id),
    }


def _eventbridge_body(
    detail_type: str, bucket: str, s3_object: Mapping[str, object]
) -> str:
    return json.dumps(
        {
            "version": "0",
            "id": "17793124-05d4-b198-2fde-7ededc63b103",
            "detail-type": detail_type,
            "source": "aws.s3",
            "account": "123456789012",
            "time": EVENTBRIDGE_TIME,
            "region": "us-east-1",
            "detail": {
                "version": "0",
                "bucket": {"name": bucket},
                "object": dict(s3_object),
            },
        }
    )


def _optional_text(name: str, value: str | None) -> dict[str, str]:
    if value is None:
        return {}

    return {name: value}
