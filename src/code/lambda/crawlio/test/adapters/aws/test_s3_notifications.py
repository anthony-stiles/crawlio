import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus

import pytest
from crawlio.adapters.aws.s3_notifications import (
    NotificationDecodeError,
    S3NotificationDecoder,
)
from crawlio.domain.identity import IdentityError, ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventError, ObjectEventKind
from hypothesis import given, settings
from hypothesis import strategies as st

FIXTURES = Path(__file__).parent / "fixtures"
BUCKET = "example-lake"
ACCOUNT = "123456789012"
REGION = "us-east-1"
CORRELATION_ID = "sqs-message-0001"
OTHER_CORRELATION_ID = "sqs-message-0002"
NOT_JSON_BODY = "this is not json"
ECHO_MARKER = "payload-marker-that-must-not-be-echoed"
ZERO_OFFSET = timedelta(0)

PART_0 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-0.parquet")
PART_1 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-1.parquet")
PART_2 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-2.parquet")
PART_3 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-3.parquet")
PART_4 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-4.parquet")
PART_5 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-5.parquet")
PART_6 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-6.parquet")
PART_7 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-7.parquet")
PART_8 = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/part-8.parquet")
SPACED_KEY = ObjectKey(
    BUCKET, "lake/inventory/year=2026/month=10/monthly report final.parquet"
)
PLUS_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/q3+q4.parquet")
ZURICH_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/Zürich.parquet")
TOKYO_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/東京.parquet")
SUCCESS_MARKER_KEY = ObjectKey(BUCKET, "lake/inventory/year=2026/month=10/_SUCCESS")
VERBATIM_KEY = ObjectKey(
    BUCKET, "lake/inventory/year=2026/month=10/monthly report+q3%2Bfinal.parquet"
)

PUT_TIME = datetime(2026, 10, 27, 19, 5, 0, 123000, tzinfo=UTC)
PUT_ETAG = "9bb58f26192e4ba00f01e2e7b136bbd8"
PUT_SEQUENCER = "0055AED6DCD90281E5"
PUT_VERSION = ObjectVersion(PART_0, 52428, PUT_ETAG, PUT_SEQUENCER)
PUT_CREATED = ObjectEvent(
    ObjectEventKind.CREATED, PART_0, PUT_VERSION, PUT_TIME, CORRELATION_ID
)
MULTIPART_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_1,
    ObjectVersion(
        PART_1, 15728640, "b54357faf0632cce46e942fa68356b38-3", "0055AED6DCD90281E6"
    ),
    datetime(2026, 10, 27, 19, 6, 15, 456000, tzinfo=UTC),
    CORRELATION_ID,
)
QUOTED_ETAG_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_6,
    ObjectVersion(
        PART_6, 1024, "5d7f9b1c3e4a6c8e0a2d4f6b8c0e1a34", "0055AED6DCD90281F9"
    ),
    datetime(2026, 10, 27, 19, 13, tzinfo=UTC),
    CORRELATION_ID,
)
ZERO_BYTES_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    SUCCESS_MARKER_KEY,
    ObjectVersion(
        SUCCESS_MARKER_KEY, 0, "d41d8cd98f00b204e9800998ecf8427e", "0055AED6DCD90281FA"
    ),
    datetime(2026, 10, 27, 19, 14, tzinfo=UTC),
    CORRELATION_ID,
)
DELETE_REMOVED = ObjectEvent(
    ObjectEventKind.REMOVED,
    PART_0,
    None,
    datetime(2026, 10, 27, 20, 15, 30, 789000, tzinfo=UTC),
    CORRELATION_ID,
)
DELETE_MARKER_REMOVED = ObjectEvent(
    ObjectEventKind.REMOVED,
    PART_1,
    None,
    datetime(2026, 10, 27, 20, 20, tzinfo=UTC),
    CORRELATION_ID,
)
LIFECYCLE_EXPIRED = ObjectEvent(
    ObjectEventKind.LIFECYCLE_EXPIRED,
    PART_2,
    None,
    datetime(2026, 10, 28, 0, 0, tzinfo=UTC),
    CORRELATION_ID,
)
MIXED_CREATED_PART_3 = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_3,
    ObjectVersion(
        PART_3, 2048, "c3a1f0e2b4d6587a9c0b1d2e3f405162", "0055AED6DCD90281F1"
    ),
    datetime(2026, 10, 27, 19, 5, 0, 123000, tzinfo=UTC),
    CORRELATION_ID,
)
MIXED_REMOVED_PART_4 = ObjectEvent(
    ObjectEventKind.REMOVED,
    PART_4,
    None,
    datetime(2026, 10, 27, 19, 6, 30, tzinfo=UTC),
    CORRELATION_ID,
)
MIXED_CREATED_PART_5 = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_5,
    ObjectVersion(
        PART_5, 8192, "7d5b9e1a2c4f60839b1d3f5a7c9e0b24", "0055AED6DCD90281F4"
    ),
    datetime(2026, 10, 27, 19, 7, 45, 500000, tzinfo=UTC),
    CORRELATION_ID,
)
SPACED_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    SPACED_KEY,
    ObjectVersion(
        SPACED_KEY, 4096, "1f3a5c7e9b0d2f4a6c8e0a1b3d5f7092", "0055AED6DCD90281F5"
    ),
    datetime(2026, 10, 27, 19, 10, tzinfo=UTC),
    CORRELATION_ID,
)
PLUS_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PLUS_KEY,
    ObjectVersion(
        PLUS_KEY, 512, "2a4c6e8b0d1f3a5c7e9b1d3f5a7c9e01", "0055AED6DCD90281F6"
    ),
    datetime(2026, 10, 27, 19, 11, 0, 250000, tzinfo=UTC),
    CORRELATION_ID,
)
ZURICH_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    ZURICH_KEY,
    ObjectVersion(
        ZURICH_KEY, 1024, "3b5d7f9a1c2e4a6c8e0b2d4f6a8c0e12", "0055AED6DCD90281F7"
    ),
    datetime(2026, 10, 27, 19, 12, tzinfo=UTC),
    CORRELATION_ID,
)
TOKYO_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    TOKYO_KEY,
    ObjectVersion(
        TOKYO_KEY, 2048, "4c6e8a0b2d3f5b7d9f1c3e5a7b9d1f23", "0055AED6DCD90281F8"
    ),
    datetime(2026, 10, 27, 19, 12, 30, tzinfo=UTC),
    CORRELATION_ID,
)
SNS_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_7,
    ObjectVersion(
        PART_7, 3072, "6e8a0c2d4f5b7d9f1b3d5f7a9c1e2b45", "0055AED6DCD90281FA"
    ),
    datetime(2026, 10, 27, 19, 15, 0, 123000, tzinfo=UTC),
    CORRELATION_ID,
)
EVENTBRIDGE_ETAG = "7f9b1d3e5a6c8e0b2d4f6a8c0e1b2c56"
EVENTBRIDGE_SEQUENCER = "0055AED6DCD90281FB"
EVENTBRIDGE_TIME = datetime(2026, 10, 27, 19, 20, tzinfo=UTC)
EVENTBRIDGE_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_8,
    ObjectVersion(PART_8, 6144, EVENTBRIDGE_ETAG, EVENTBRIDGE_SEQUENCER),
    EVENTBRIDGE_TIME,
    CORRELATION_ID,
)
EVENTBRIDGE_VERSION_ID = "CG612hodqujkf8FaaNfp8U.R.Ytl1ZAD"
EVENTBRIDGE_VERSIONED_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    PART_8,
    ObjectVersion(
        PART_8, 6144, EVENTBRIDGE_ETAG, EVENTBRIDGE_SEQUENCER, EVENTBRIDGE_VERSION_ID
    ),
    EVENTBRIDGE_TIME,
    CORRELATION_ID,
)
EVENTBRIDGE_REMOVED = ObjectEvent(
    ObjectEventKind.REMOVED,
    PART_8,
    None,
    datetime(2026, 10, 27, 20, 30, tzinfo=UTC),
    CORRELATION_ID,
)
EVENTBRIDGE_LIFECYCLE_EXPIRED = ObjectEvent(
    ObjectEventKind.LIFECYCLE_EXPIRED,
    PART_2,
    None,
    datetime(2026, 10, 28, 0, 0, tzinfo=UTC),
    CORRELATION_ID,
)
EVENTBRIDGE_VERBATIM_CREATED = ObjectEvent(
    ObjectEventKind.CREATED,
    VERBATIM_KEY,
    ObjectVersion(
        VERBATIM_KEY, 1536, "8a0c2e4f6b7d9f1c3e5a7b9d1f2c3d67", "0055AED6DCD90281FE"
    ),
    datetime(2026, 10, 27, 19, 25, tzinfo=UTC),
    CORRELATION_ID,
)

PUT_TIME_TEXT = "2026-10-27T19:05:00.123Z"
EVENTBRIDGE_TIME_TEXT = "2026-10-27T19:20:00Z"
NAIVE_EVENT_TIME_TEXT = "2026-10-28T12:00:00.000"
NAIVE_EVENTBRIDGE_TIME_TEXT = "2026-10-28T12:00:00"
DATE_ONLY_TIME_TEXT = "2026-10-28"
BEFORE_UTC_RANGE_TIME_TEXT = "0001-01-01T00:00:00+14:00"
AFTER_UTC_RANGE_TIME_TEXT = "9999-12-31T23:59:59-14:00"
DEEPLY_NESTED_DEPTH = 250_000
BUCKET_FIELDS: Mapping[str, object] = {"name": BUCKET}
S3_OBJECT_FIELDS: Mapping[str, object] = {
    "key": "lake/inventory/year%3D2026/month%3D10/part-0.parquet",
    "size": 52428,
    "eTag": PUT_ETAG,
    "sequencer": PUT_SEQUENCER,
}
EVENTBRIDGE_OBJECT_FIELDS: Mapping[str, object] = {
    "key": "lake/inventory/year=2026/month=10/part-8.parquet",
    "size": 6144,
    "etag": EVENTBRIDGE_ETAG,
    "sequencer": EVENTBRIDGE_SEQUENCER,
}
EVENTBRIDGE_DETAIL: Mapping[str, object] = {
    "version": "0",
    "bucket": BUCKET_FIELDS,
    "object": EVENTBRIDGE_OBJECT_FIELDS,
    "reason": "PutObject",
}
EVENTBRIDGE_DELETED_DETAIL: Mapping[str, object] = {
    "version": "0",
    "bucket": BUCKET_FIELDS,
    "object": {
        "key": "lake/inventory/year=2026/month=10/part-8.parquet",
        "sequencer": "0055AED6DCD90281FC",
    },
    "reason": "DeleteObject",
    "deletion-type": "Permanently Deleted",
}


def without(fields: Mapping[str, object], *names: str) -> dict[str, object]:
    return {name: value for name, value in fields.items() if name not in names}


def s3_record(
    event_name: str = "ObjectCreated:Put",
    object_fields: Mapping[str, object] = S3_OBJECT_FIELDS,
    bucket: Mapping[str, object] = BUCKET_FIELDS,
    **record_fields: object,
) -> dict[str, object]:
    return {
        "eventVersion": "2.1",
        "eventSource": "aws:s3",
        "awsRegion": REGION,
        "eventTime": PUT_TIME_TEXT,
        "eventName": event_name,
        "s3": {"s3SchemaVersion": "1.0", "bucket": bucket, "object": object_fields},
        **record_fields,
    }


def notification(*records: object) -> str:
    return json.dumps({"Records": list(records)})


def sns_envelope(message: object) -> str:
    return json.dumps(
        {
            "Type": "Notification",
            "MessageId": "22b80b92-fdea-4c2c-8f9d-bdfb0c7bf324",
            "TopicArn": f"arn:aws:sns:{REGION}:{ACCOUNT}:example-lake-object-events",
            "Message": message,
        }
    )


def eventbridge_event(
    detail_type: str = "Object Created",
    detail: object = EVENTBRIDGE_DETAIL,
    **envelope_fields: object,
) -> dict[str, object]:
    return {
        "version": "0",
        "id": "17793124-05d4-b198-2fde-7ededc63b103",
        "detail-type": detail_type,
        "source": "aws.s3",
        "account": ACCOUNT,
        "time": EVENTBRIDGE_TIME_TEXT,
        "region": REGION,
        "resources": [f"arn:aws:s3:::{BUCKET}"],
        "detail": detail,
        **envelope_fields,
    }


def decode(body: str, correlation_id: str = CORRELATION_ID) -> tuple[ObjectEvent, ...]:
    return S3NotificationDecoder().decode(body, correlation_id)


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def decode_fixture(
    name: str, correlation_id: str = CORRELATION_ID
) -> tuple[ObjectEvent, ...]:
    return decode(read_fixture(name), correlation_id)


def deeply_nested_json() -> str:
    return "[" * DEEPLY_NESTED_DEPTH + "]" * DEEPLY_NESTED_DEPTH


def unwrapped(body: str) -> str:
    return body


def direct_body_with_key(key: str) -> str:
    return notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "key": key}))


def sns_body_with_key(key: str) -> str:
    return sns_envelope(direct_body_with_key(key))


def eventbridge_body_with_key(key: str) -> str:
    detail = {**EVENTBRIDGE_DETAIL, "object": {**EVENTBRIDGE_OBJECT_FIELDS, "key": key}}

    return json.dumps(eventbridge_event(detail=detail))


def sns_eventbridge_body_with_key(key: str) -> str:
    return sns_envelope(eventbridge_body_with_key(key))


def sequencers_of(events: tuple[ObjectEvent, ...]) -> tuple[str | None, ...]:
    return tuple(
        None if event.version is None else event.version.sequencer for event in events
    )


def version_ids_of(events: tuple[ObjectEvent, ...]) -> tuple[str | None, ...]:
    return tuple(
        None if event.version is None else event.version.version_id for event in events
    )


def generations_of(events: tuple[ObjectEvent, ...]) -> tuple[str | None, ...]:
    return tuple(
        None if event.version is None else event.version.generation for event in events
    )


def assert_same_events(
    decoded: tuple[ObjectEvent, ...], expected: tuple[ObjectEvent, ...]
) -> None:
    assert decoded == expected
    assert sequencers_of(decoded) == sequencers_of(expected)
    assert [event.occurred_at.utcoffset() for event in decoded] == [ZERO_OFFSET] * len(
        expected
    )


def is_not_blank(text: str) -> bool:
    return bool(text.strip())


NON_BLANK_KEYS = st.text(
    alphabet=st.one_of(st.characters(codec="utf-8"), st.sampled_from("+% /=2B")),
    min_size=1,
    max_size=48,
).filter(is_not_blank)


class TestDirectNotificationDecoding:
    def test_decodes_a_put_into_a_created_event_with_its_object_version(self) -> None:
        decoded = decode_fixture("s3_notification_object_created_put.json")

        assert_same_events(decoded, (PUT_CREATED,))

    def test_decodes_a_completed_multipart_upload_into_a_created_event(self) -> None:
        decoded = decode_fixture("s3_notification_object_created_multipart.json")

        assert_same_events(decoded, (MULTIPART_CREATED,))

    def test_strips_the_quotes_around_a_quoted_etag(self) -> None:
        decoded = decode_fixture("s3_notification_object_created_quoted_etag.json")

        assert_same_events(decoded, (QUOTED_ETAG_CREATED,))

    def test_keeps_the_version_of_an_empty_object(self) -> None:
        decoded = decode_fixture("s3_notification_object_created_zero_bytes.json")

        assert_same_events(decoded, (ZERO_BYTES_CREATED,))

    def test_decodes_a_delete_into_a_removed_event_without_a_version(self) -> None:
        decoded = decode_fixture("s3_notification_object_removed_delete.json")

        assert_same_events(decoded, (DELETE_REMOVED,))

    def test_decodes_a_delete_marker_into_a_removed_event_without_a_version(
        self,
    ) -> None:
        decoded = decode_fixture("s3_notification_object_removed_delete_marker.json")

        assert_same_events(decoded, (DELETE_MARKER_REMOVED,))

    def test_decodes_a_lifecycle_expiration_into_a_lifecycle_expired_event(
        self,
    ) -> None:
        decoded = decode_fixture("s3_notification_lifecycle_expiration_delete.json")

        assert_same_events(decoded, (LIFECYCLE_EXPIRED,))

    def test_keeps_record_order_and_skips_ignored_records(self) -> None:
        decoded = decode_fixture("s3_notification_mixed_records.json")

        assert_same_events(
            decoded,
            (MIXED_CREATED_PART_3, MIXED_REMOVED_PART_4, MIXED_CREATED_PART_5),
        )

    def test_stamps_every_event_with_the_given_correlation_id(self) -> None:
        decoded = decode_fixture(
            "s3_notification_mixed_records.json", OTHER_CORRELATION_ID
        )

        assert [event.correlation_id for event in decoded] == [OTHER_CORRELATION_ID] * 3

    @pytest.mark.parametrize(
        ("event_name", "kind"),
        [
            ("ObjectCreated:Put", ObjectEventKind.CREATED),
            ("ObjectCreated:Post", ObjectEventKind.CREATED),
            ("ObjectCreated:Copy", ObjectEventKind.CREATED),
            ("ObjectCreated:CompleteMultipartUpload", ObjectEventKind.CREATED),
            ("ObjectRemoved:Delete", ObjectEventKind.REMOVED),
            ("ObjectRemoved:DeleteMarkerCreated", ObjectEventKind.REMOVED),
            ("LifecycleExpiration:Delete", ObjectEventKind.LIFECYCLE_EXPIRED),
            (
                "LifecycleExpiration:DeleteMarkerCreated",
                ObjectEventKind.LIFECYCLE_EXPIRED,
            ),
        ],
    )
    def test_event_name_family_selects_the_event_kind_and_keeps_the_version(
        self, event_name: str, kind: ObjectEventKind
    ) -> None:
        decoded = decode(notification(s3_record(event_name)))

        assert_same_events(
            decoded, (ObjectEvent(kind, PART_0, PUT_VERSION, PUT_TIME, CORRELATION_ID),)
        )

    @pytest.mark.parametrize(
        "event_name",
        [
            "ObjectRestore:Post",
            "ObjectRestore:Completed",
            "ObjectRestore:Delete",
            "Replication:OperationFailedReplication",
            "Replication:OperationMissedThreshold",
            "LifecycleTransition",
            "IntelligentTiering",
            "ObjectTagging:Put",
            "ObjectTagging:Delete",
            "ObjectAcl:Put",
            "ReducedRedundancyLostObject",
        ],
    )
    def test_ignores_events_that_neither_create_nor_remove_the_object(
        self, event_name: str
    ) -> None:
        decoded = decode(notification(s3_record(event_name)))

        assert decoded == ()

    @pytest.mark.parametrize(
        "object_fields",
        [
            pytest.param(without(S3_OBJECT_FIELDS, "size"), id="without-size"),
            pytest.param(without(S3_OBJECT_FIELDS, "eTag"), id="without-etag"),
            pytest.param(without(S3_OBJECT_FIELDS, "size", "eTag"), id="without-both"),
        ],
    )
    def test_removed_event_has_no_version_unless_size_and_etag_are_both_present(
        self, object_fields: Mapping[str, object]
    ) -> None:
        decoded = decode(notification(s3_record("ObjectRemoved:Delete", object_fields)))

        assert decoded == (
            ObjectEvent(
                ObjectEventKind.REMOVED, PART_0, None, PUT_TIME, CORRELATION_ID
            ),
        )

    @pytest.mark.parametrize(
        "object_fields",
        [
            pytest.param(without(S3_OBJECT_FIELDS, "sequencer"), id="absent"),
            pytest.param({**S3_OBJECT_FIELDS, "sequencer": ""}, id="empty"),
        ],
    )
    def test_version_has_no_sequencer_when_the_notification_carries_none(
        self, object_fields: Mapping[str, object]
    ) -> None:
        decoded = decode(notification(s3_record(object_fields=object_fields)))

        assert_same_events(
            decoded,
            (
                ObjectEvent(
                    ObjectEventKind.CREATED,
                    PART_0,
                    ObjectVersion(PART_0, 52428, PUT_ETAG),
                    PUT_TIME,
                    CORRELATION_ID,
                ),
            ),
        )
        assert sequencers_of(decoded) == (None,)

    def test_normalises_an_event_time_with_an_offset_to_utc(self) -> None:
        offset_time = "2026-10-27T15:05:00.123-04:00"

        decoded = decode(notification(s3_record(eventTime=offset_time)))

        assert_same_events(decoded, (PUT_CREATED,))

    def test_returns_nothing_for_a_document_of_only_ignored_records(self) -> None:
        body = notification(
            s3_record("ObjectRestore:Completed"), s3_record("ObjectTagging:Put")
        )

        decoded = decode(body)

        assert decoded == ()

    def test_returns_an_empty_tuple_for_a_document_without_records(self) -> None:
        decoded = decode(notification())

        assert decoded == ()

    def test_does_not_validate_the_object_of_an_ignored_record(self) -> None:
        record = without(s3_record("ObjectTagging:Put"), "s3")

        decoded = decode(notification(record))

        assert decoded == ()


class TestDirectNotificationKeys:
    def test_turns_plus_signs_into_spaces(self) -> None:
        decoded = decode_fixture("s3_notification_key_with_spaces.json")

        assert_same_events(decoded, (SPACED_CREATED,))

    def test_keeps_a_percent_encoded_plus_as_a_literal_plus(self) -> None:
        decoded = decode_fixture("s3_notification_key_with_literal_plus.json")

        assert_same_events(decoded, (PLUS_CREATED,))

    def test_decodes_percent_encoded_utf8_into_unicode(self) -> None:
        decoded = decode_fixture("s3_notification_key_with_unicode.json")

        assert_same_events(decoded, (ZURICH_CREATED, TOKYO_CREATED))


class TestS3TestEvent:
    def test_ignores_the_test_event_s3_sends_when_a_notification_is_configured(
        self,
    ) -> None:
        decoded = decode_fixture("s3_notification_test_event.json")

        assert decoded == ()


class TestSnsEnvelope:
    def test_decodes_the_notification_inside_the_envelope(self) -> None:
        decoded = decode_fixture("sns_notification_s3_created.json")

        assert_same_events(decoded, (SNS_CREATED,))

    def test_ignores_a_test_event_inside_the_envelope(self) -> None:
        decoded = decode_fixture("sns_notification_s3_test_event.json")

        assert decoded == ()

    def test_decodes_an_envelope_built_around_any_notification(self) -> None:
        decoded = decode(sns_envelope(notification(s3_record())))

        assert_same_events(decoded, (PUT_CREATED,))

    def test_keeps_record_order_and_skips_ignored_records_inside_the_envelope(
        self,
    ) -> None:
        mixed_body = read_fixture("s3_notification_mixed_records.json")

        decoded = decode(sns_envelope(mixed_body))

        assert_same_events(
            decoded,
            (MIXED_CREATED_PART_3, MIXED_REMOVED_PART_4, MIXED_CREATED_PART_5),
        )

    def test_stamps_every_event_inside_the_envelope_with_the_given_correlation_id(
        self,
    ) -> None:
        mixed_body = read_fixture("s3_notification_mixed_records.json")

        decoded = decode(sns_envelope(mixed_body), OTHER_CORRELATION_ID)

        assert [event.correlation_id for event in decoded] == [OTHER_CORRELATION_ID] * 3

    def test_decodes_an_eventbridge_event_inside_the_envelope(self) -> None:
        decoded = decode(sns_envelope(json.dumps(eventbridge_event())))

        assert_same_events(decoded, (EVENTBRIDGE_CREATED,))


class TestEventBridgeEvents:
    def test_decodes_object_created_into_a_created_event_with_its_version(self) -> None:
        decoded = decode_fixture("eventbridge_s3_object_created.json")

        assert_same_events(decoded, (EVENTBRIDGE_VERSIONED_CREATED,))

    def test_decodes_object_deleted_into_a_removed_event_without_a_version(
        self,
    ) -> None:
        decoded = decode_fixture("eventbridge_s3_object_deleted.json")

        assert_same_events(decoded, (EVENTBRIDGE_REMOVED,))

    def test_decodes_a_lifecycle_expiration_into_a_lifecycle_expired_event(
        self,
    ) -> None:
        decoded = decode_fixture(
            "eventbridge_s3_object_deleted_lifecycle_expiration.json"
        )

        assert_same_events(decoded, (EVENTBRIDGE_LIFECYCLE_EXPIRED,))

    def test_ignores_object_restore_completed(self) -> None:
        decoded = decode_fixture("eventbridge_s3_object_restore_completed.json")

        assert decoded == ()

    @pytest.mark.parametrize(
        "detail_type",
        [
            "Object Restore Initiated",
            "Object Restore Expired",
            "Object Tags Added",
            "Object Tags Deleted",
            "Object ACL Updated",
            "Object Storage Class Changed",
            "Object Access Tier Changed",
        ],
    )
    def test_ignores_other_object_detail_types(self, detail_type: str) -> None:
        decoded = decode(json.dumps(eventbridge_event(detail_type)))

        assert decoded == ()

    def test_keeps_a_key_with_a_space_a_plus_and_an_encoded_plus_verbatim(self) -> None:
        decoded = decode_fixture("eventbridge_s3_object_created_verbatim_key.json")

        assert_same_events(decoded, (EVENTBRIDGE_VERBATIM_CREATED,))

    @pytest.mark.parametrize(
        "detail",
        [
            pytest.param(without(EVENTBRIDGE_DELETED_DETAIL, "reason"), id="no-reason"),
            pytest.param(
                {**EVENTBRIDGE_DELETED_DETAIL, "reason": "DeleteObjects"},
                id="other-reason",
            ),
        ],
    )
    def test_treats_any_deletion_other_than_a_lifecycle_expiration_as_a_removal(
        self, detail: Mapping[str, object]
    ) -> None:
        decoded = decode(json.dumps(eventbridge_event("Object Deleted", detail)))

        assert_same_events(
            decoded,
            (
                ObjectEvent(
                    ObjectEventKind.REMOVED,
                    PART_8,
                    None,
                    EVENTBRIDGE_TIME,
                    CORRELATION_ID,
                ),
            ),
        )

    def test_deleted_event_keeps_the_version_when_size_and_etag_are_present(
        self,
    ) -> None:
        detail = {**EVENTBRIDGE_DELETED_DETAIL, "object": EVENTBRIDGE_OBJECT_FIELDS}

        decoded = decode(json.dumps(eventbridge_event("Object Deleted", detail)))

        assert_same_events(
            decoded,
            (
                ObjectEvent(
                    ObjectEventKind.REMOVED,
                    PART_8,
                    EVENTBRIDGE_CREATED.version,
                    EVENTBRIDGE_TIME,
                    CORRELATION_ID,
                ),
            ),
        )

    @pytest.mark.parametrize(
        "object_fields",
        [
            pytest.param(without(EVENTBRIDGE_OBJECT_FIELDS, "size"), id="without-size"),
            pytest.param(without(EVENTBRIDGE_OBJECT_FIELDS, "etag"), id="without-etag"),
            pytest.param(
                without(EVENTBRIDGE_OBJECT_FIELDS, "size", "etag"), id="without-both"
            ),
        ],
    )
    def test_deleted_event_has_no_version_unless_size_and_etag_are_both_present(
        self, object_fields: Mapping[str, object]
    ) -> None:
        detail = {**EVENTBRIDGE_DELETED_DETAIL, "object": object_fields}

        decoded = decode(json.dumps(eventbridge_event("Object Deleted", detail)))

        assert decoded == (
            ObjectEvent(
                ObjectEventKind.REMOVED, PART_8, None, EVENTBRIDGE_TIME, CORRELATION_ID
            ),
        )

    @pytest.mark.parametrize(
        "object_fields",
        [
            pytest.param(without(EVENTBRIDGE_OBJECT_FIELDS, "sequencer"), id="absent"),
            pytest.param({**EVENTBRIDGE_OBJECT_FIELDS, "sequencer": ""}, id="empty"),
        ],
    )
    def test_version_has_no_sequencer_when_the_event_carries_none(
        self, object_fields: Mapping[str, object]
    ) -> None:
        detail = {**EVENTBRIDGE_DETAIL, "object": object_fields}

        decoded = decode(json.dumps(eventbridge_event(detail=detail)))

        assert_same_events(
            decoded,
            (
                ObjectEvent(
                    ObjectEventKind.CREATED,
                    PART_8,
                    ObjectVersion(PART_8, 6144, EVENTBRIDGE_ETAG),
                    EVENTBRIDGE_TIME,
                    CORRELATION_ID,
                ),
            ),
        )
        assert sequencers_of(decoded) == (None,)

    def test_normalises_a_time_with_an_offset_to_utc(self) -> None:
        offset_time = "2026-10-27T15:20:00-04:00"

        decoded = decode(json.dumps(eventbridge_event(time=offset_time)))

        assert_same_events(decoded, (EVENTBRIDGE_CREATED,))

    def test_stamps_the_event_with_the_given_correlation_id(self) -> None:
        decoded = decode(json.dumps(eventbridge_event()), OTHER_CORRELATION_ID)

        assert [event.correlation_id for event in decoded] == [OTHER_CORRELATION_ID]


UNDECODABLE_BODIES = [
    pytest.param(NOT_JSON_BODY, id="not-json"),
    pytest.param("", id="empty-body"),
    pytest.param('{"Records": [', id="truncated-json"),
    pytest.param("[]", id="json-array"),
    pytest.param('"Records"', id="json-string"),
    pytest.param("42", id="json-number"),
    pytest.param("null", id="json-null"),
    pytest.param("{}", id="empty-object"),
    pytest.param('{"hello": "world"}', id="unknown-shape"),
    pytest.param('{"Event": "s3:SomethingElse"}', id="unknown-s3-event"),
    pytest.param(
        json.dumps({"Type": "SubscriptionConfirmation", "Message": "confirm"}),
        id="sns-subscription-confirmation",
    ),
    pytest.param(json.dumps(eventbridge_event(source="aws.ec2")), id="foreign-source"),
    pytest.param('{"Records": "nope"}', id="records-not-a-list"),
    pytest.param('{"Records": {}}', id="records-an-object"),
    pytest.param('{"Records": ["nope"]}', id="record-not-an-object"),
    pytest.param(
        notification(s3_record(eventSource="aws:sqs")), id="event-source-not-s3"
    ),
    pytest.param(
        notification(without(s3_record(), "eventSource")), id="missing-event-source"
    ),
    pytest.param(
        notification(without(s3_record(), "eventName")), id="missing-event-name"
    ),
    pytest.param(notification(s3_record(eventName=7)), id="event-name-not-text"),
    pytest.param(notification(without(s3_record(), "s3")), id="missing-s3-section"),
    pytest.param(notification(s3_record(bucket={})), id="missing-bucket-name"),
    pytest.param(
        notification(s3_record(bucket={"name": 7})), id="bucket-name-not-text"
    ),
    pytest.param(notification(s3_record(bucket={"name": " "})), id="blank-bucket-name"),
    pytest.param(
        notification(s3_record(object_fields=without(S3_OBJECT_FIELDS, "key"))),
        id="missing-object-key",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "key": ""})),
        id="empty-object-key",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "key": "+"})),
        id="blank-object-key-after-decoding",
    ),
    pytest.param(
        notification(s3_record(object_fields=without(S3_OBJECT_FIELDS, "eTag"))),
        id="created-without-etag",
    ),
    pytest.param(
        notification(
            s3_record(
                "ObjectCreated:CompleteMultipartUpload",
                without(S3_OBJECT_FIELDS, "eTag"),
            )
        ),
        id="multipart-created-without-etag",
    ),
    pytest.param(
        notification(s3_record(object_fields=without(S3_OBJECT_FIELDS, "size"))),
        id="created-without-size",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "eTag": ""})),
        id="created-with-empty-etag",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "size": "52428"})),
        id="size-not-a-number",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "size": -1})),
        id="negative-size",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "size": True})),
        id="size-a-boolean",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "sequencer": 7})),
        id="sequencer-not-text",
    ),
    pytest.param(
        notification(s3_record("ObjectRestore:Completed", eventSource="aws:sqs")),
        id="ignored-event-name-with-a-foreign-event-source",
    ),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "eTag": 7})),
        id="etag-not-text",
    ),
    pytest.param(notification(s3_record(eventTime="yesterday")), id="bad-event-time"),
    pytest.param(
        notification(s3_record(eventTime="2026-13-45T25:61:00Z")),
        id="impossible-event-time",
    ),
    pytest.param(
        notification(s3_record(eventTime=NAIVE_EVENT_TIME_TEXT)),
        id="event-time-without-offset",
    ),
    pytest.param(
        notification(s3_record(eventTime=DATE_ONLY_TIME_TEXT)),
        id="event-time-date-only",
    ),
    pytest.param(
        notification(s3_record(eventTime=BEFORE_UTC_RANGE_TIME_TEXT)),
        id="event-time-before-the-utc-range",
    ),
    pytest.param(
        notification(s3_record(eventTime=AFTER_UTC_RANGE_TIME_TEXT)),
        id="event-time-after-the-utc-range",
    ),
    pytest.param(
        notification(without(s3_record(), "eventTime")), id="missing-event-time"
    ),
    pytest.param(notification(s3_record(eventTime=20261027)), id="event-time-not-text"),
    pytest.param(
        notification(s3_record(), s3_record(eventSource="aws:sqs")),
        id="one-bad-record-among-good-ones",
    ),
    pytest.param(
        json.dumps({"Type": "Notification", "Message": {"Records": []}}),
        id="sns-message-not-text",
    ),
    pytest.param(
        json.dumps({"Type": "Notification", "Message": 7}), id="sns-message-a-number"
    ),
    pytest.param(
        json.dumps({"Type": "Notification", "TopicArn": "arn"}),
        id="sns-message-missing",
    ),
    pytest.param(sns_envelope("hello"), id="sns-message-not-json"),
    pytest.param(sns_envelope("[]"), id="sns-message-json-array"),
    pytest.param(sns_envelope('{"hello": "world"}'), id="sns-message-unknown-shape"),
    pytest.param(
        sns_envelope(notification(s3_record(eventSource="aws:sqs"))),
        id="sns-message-with-an-invalid-record",
    ),
    pytest.param(
        sns_envelope(notification(s3_record(eventTime=NAIVE_EVENT_TIME_TEXT))),
        id="sns-message-with-an-event-time-without-offset",
    ),
    pytest.param(
        sns_envelope(json.dumps(eventbridge_event(time=NAIVE_EVENTBRIDGE_TIME_TEXT))),
        id="sns-eventbridge-message-with-a-time-without-offset",
    ),
    pytest.param(
        json.dumps(without(eventbridge_event(), "detail")), id="eventbridge-no-detail"
    ),
    pytest.param(
        json.dumps(eventbridge_event(detail="nope")), id="eventbridge-detail-not-object"
    ),
    pytest.param(
        json.dumps(without(eventbridge_event(), "detail-type")),
        id="eventbridge-missing-detail-type",
    ),
    pytest.param(
        json.dumps(eventbridge_event(detail=without(EVENTBRIDGE_DETAIL, "object"))),
        id="eventbridge-missing-detail-object",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                detail={
                    **EVENTBRIDGE_DETAIL,
                    "object": without(EVENTBRIDGE_OBJECT_FIELDS, "key"),
                }
            )
        ),
        id="eventbridge-missing-object-key",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                detail={
                    **EVENTBRIDGE_DETAIL,
                    "object": {**EVENTBRIDGE_OBJECT_FIELDS, "key": ""},
                }
            )
        ),
        id="eventbridge-empty-object-key",
    ),
    pytest.param(
        json.dumps(eventbridge_event(detail={**EVENTBRIDGE_DETAIL, "bucket": {}})),
        id="eventbridge-missing-bucket-name",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                detail={
                    **EVENTBRIDGE_DETAIL,
                    "object": without(EVENTBRIDGE_OBJECT_FIELDS, "etag"),
                }
            )
        ),
        id="eventbridge-created-without-etag",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                detail={
                    **EVENTBRIDGE_DETAIL,
                    "object": without(EVENTBRIDGE_OBJECT_FIELDS, "size"),
                }
            )
        ),
        id="eventbridge-created-without-size",
    ),
    pytest.param(
        json.dumps(without(eventbridge_event(), "time")), id="eventbridge-missing-time"
    ),
    pytest.param(
        json.dumps(eventbridge_event(time="yesterday")), id="eventbridge-bad-time"
    ),
    pytest.param(
        json.dumps(eventbridge_event(time=NAIVE_EVENTBRIDGE_TIME_TEXT)),
        id="eventbridge-time-without-offset",
    ),
    pytest.param(
        json.dumps(eventbridge_event(time=DATE_ONLY_TIME_TEXT)),
        id="eventbridge-time-date-only",
    ),
    pytest.param(
        json.dumps(eventbridge_event(time=BEFORE_UTC_RANGE_TIME_TEXT)),
        id="eventbridge-time-before-the-utc-range",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                "Object Deleted", {**EVENTBRIDGE_DELETED_DETAIL, "reason": 7}
            )
        ),
        id="eventbridge-deleted-reason-not-text",
    ),
    pytest.param(
        json.dumps(without(eventbridge_event("Object Deleted"), "detail")),
        id="eventbridge-deleted-without-detail",
    ),
]

FAILURES_NAMING_THE_OFFENDING_FIELD = [
    pytest.param(NOT_JSON_BODY, r"(?i)json", id="not-json"),
    pytest.param("[]", r"(?i)object", id="json-array"),
    pytest.param(
        notification(s3_record(eventSource="aws:sqs")),
        r"(?i)event.?source|aws:s3",
        id="event-source-not-s3",
    ),
    pytest.param(
        notification(s3_record(bucket={})), r"(?i)bucket", id="missing-bucket-name"
    ),
    pytest.param(
        notification(s3_record(object_fields=without(S3_OBJECT_FIELDS, "eTag"))),
        r"(?i)etag",
        id="created-without-etag",
    ),
    pytest.param(
        notification(s3_record(eventTime="yesterday")),
        r"(?i)event.?time",
        id="bad-event-time",
    ),
    pytest.param(
        notification(s3_record(eventTime=NAIVE_EVENT_TIME_TEXT)),
        r"(?i)event.?time.*offset",
        id="event-time-without-offset",
    ),
    pytest.param(
        json.dumps(eventbridge_event(time=NAIVE_EVENTBRIDGE_TIME_TEXT)),
        r"(?i)time.*offset",
        id="eventbridge-time-without-offset",
    ),
    pytest.param(
        json.dumps({"Type": "Notification", "Message": {"Records": []}}),
        r"(?i)message",
        id="sns-message-not-text",
    ),
    pytest.param(
        json.dumps(
            eventbridge_event(
                detail={
                    **EVENTBRIDGE_DETAIL,
                    "object": without(EVENTBRIDGE_OBJECT_FIELDS, "key"),
                }
            )
        ),
        r"(?i)key",
        id="eventbridge-missing-object-key",
    ),
]

BODIES_CARRYING_THE_ECHO_MARKER = [
    pytest.param(f"{NOT_JSON_BODY} {ECHO_MARKER}", id="not-json"),
    pytest.param(json.dumps([ECHO_MARKER]), id="json-array"),
    pytest.param(json.dumps({"unexpected": ECHO_MARKER}), id="unknown-shape"),
    pytest.param(sns_envelope(f"{NOT_JSON_BODY} {ECHO_MARKER}"), id="sns-not-json"),
    pytest.param(
        notification(s3_record(ECHO_MARKER, eventSource="aws:sqs")),
        id="event-source-not-s3",
    ),
]

FAILURES_WITH_AN_ORIGINAL_EXCEPTION = [
    pytest.param(NOT_JSON_BODY, json.JSONDecodeError, id="malformed-json"),
    pytest.param(sns_envelope(NOT_JSON_BODY), json.JSONDecodeError, id="sns-not-json"),
    pytest.param(
        notification(s3_record(object_fields={**S3_OBJECT_FIELDS, "size": -1})),
        IdentityError,
        id="negative-size",
    ),
    pytest.param(
        notification(s3_record(eventTime="yesterday")), ValueError, id="bad-event-time"
    ),
    pytest.param(
        json.dumps(eventbridge_event(time="yesterday")),
        ValueError,
        id="eventbridge-bad-time",
    ),
    pytest.param(
        notification(s3_record(eventTime=NAIVE_EVENT_TIME_TEXT)),
        ValueError,
        id="event-time-without-offset",
    ),
    pytest.param(
        json.dumps(eventbridge_event(time=NAIVE_EVENTBRIDGE_TIME_TEXT)),
        ValueError,
        id="eventbridge-time-without-offset",
    ),
    pytest.param(
        notification(s3_record(eventTime=BEFORE_UTC_RANGE_TIME_TEXT)),
        OverflowError,
        id="event-time-before-the-utc-range",
    ),
]


class TestDecodeFailures:
    @pytest.mark.parametrize("body", UNDECODABLE_BODIES)
    def test_rejects_documents_that_are_not_a_supported_notification(
        self, body: str
    ) -> None:
        with pytest.raises(NotificationDecodeError):
            decode(body)

    def test_is_a_value_error_so_callers_can_treat_it_as_bad_input(self) -> None:
        with pytest.raises(ValueError):
            decode(NOT_JSON_BODY)

    @pytest.mark.parametrize(
        "wrap",
        [
            pytest.param(unwrapped, id="direct"),
            pytest.param(sns_envelope, id="inside-sns-message"),
        ],
    )
    def test_rejects_a_deeply_nested_document_instead_of_overflowing_the_stack(
        self, wrap: Callable[[str], str]
    ) -> None:
        body = wrap(deeply_nested_json())

        with pytest.raises(NotificationDecodeError):
            decode(body)

    @pytest.mark.parametrize(
        ("body", "field_pattern"), FAILURES_NAMING_THE_OFFENDING_FIELD
    )
    def test_names_what_was_wrong_in_the_message(
        self, body: str, field_pattern: str
    ) -> None:
        with pytest.raises(NotificationDecodeError, match=field_pattern):
            decode(body)

    @pytest.mark.parametrize("body", BODIES_CARRYING_THE_ECHO_MARKER)
    def test_never_echoes_the_body_in_the_message(self, body: str) -> None:
        with pytest.raises(NotificationDecodeError) as raised:
            decode(body)

        assert str(raised.value)
        assert ECHO_MARKER not in str(raised.value)

    @pytest.mark.parametrize(
        ("body", "original_type"), FAILURES_WITH_AN_ORIGINAL_EXCEPTION
    )
    def test_chains_the_original_exception(
        self, body: str, original_type: type[Exception]
    ) -> None:
        with pytest.raises(NotificationDecodeError) as raised:
            decode(body)

        assert isinstance(raised.value.__cause__, original_type)

    @pytest.mark.parametrize("correlation_id", ["", "  "])
    def test_wraps_the_domain_error_of_a_blank_correlation_id(
        self, correlation_id: str
    ) -> None:
        with pytest.raises(NotificationDecodeError) as raised:
            decode(notification(s3_record()), correlation_id)

        assert isinstance(raised.value.__cause__, ObjectEventError)

    def test_rejects_a_whole_document_when_a_later_record_is_invalid(self) -> None:
        body = notification(s3_record(), s3_record(bucket={}))

        with pytest.raises(NotificationDecodeError):
            decode(body)


KEY_PREFIX = "lake/inventory/year=2026/month=10/"
PERCENT_DECODING_SHAPES: Mapping[str, Callable[[str], str]] = {
    "direct": direct_body_with_key,
    "sns-wrapped": sns_body_with_key,
}
VERBATIM_KEY_SHAPES: Mapping[str, Callable[[str], str]] = {
    "eventbridge": eventbridge_body_with_key,
    "sns-wrapped-eventbridge": sns_eventbridge_body_with_key,
}
EVERY_KEY_SHAPE = {**PERCENT_DECODING_SHAPES, **VERBATIM_KEY_SHAPES}
INVALID_PERCENT_ENCODED_KEYS = {
    "invalid-start-byte": "%FF",
    "bad-continuation-byte": "%C3%28",
    "stray-continuation-byte": f"{KEY_PREFIX}part-0%80.parquet",
    "truncated-three-byte-sequence": f"{KEY_PREFIX}part-0%E2%82.parquet",
    "overlong-slash": "%C0%AF",
    "encoded-surrogate": "%ED%A0%80",
    "beyond-the-last-code-point": "%F4%90%80%80",
}
LONE_SURROGATE_KEYS = {
    "high-surrogate": f"{KEY_PREFIX}part-\ud800.parquet",
    "low-surrogate": f"{KEY_PREFIX}part-\udc00.parquet",
    "reversed-pair": f"{KEY_PREFIX}part-\ude00\ud83d.parquet",
    "only-a-surrogate": "\ud800",
}
VALID_UTF8_KEYS = {
    "two-byte": f"{KEY_PREFIX}Zürich.parquet",
    "three-byte": f"{KEY_PREFIX}東京.parquet",
    "four-byte": f"{KEY_PREFIX}📊.parquet",
    "replacement-character": f"{KEY_PREFIX}\ufffd.parquet",
}
VERBATIM_KEYS = {
    **VALID_UTF8_KEYS,
    "percent-text-that-is-not-utf8": f"{KEY_PREFIX}%FF%C3%28.parquet",
}
INVALID_PERCENT_ENCODING_BODIES = [
    pytest.param(build(key), id=f"{shape}-{label}")
    for shape, build in PERCENT_DECODING_SHAPES.items()
    for label, key in INVALID_PERCENT_ENCODED_KEYS.items()
]
LONE_SURROGATE_BODIES = [
    pytest.param(build(key), id=f"{shape}-{label}")
    for shape, build in EVERY_KEY_SHAPE.items()
    for label, key in LONE_SURROGATE_KEYS.items()
]
PERCENT_ENCODED_VALID_KEY_BODIES = [
    pytest.param(build(quote_plus(key)), key, id=f"{shape}-{label}")
    for shape, build in PERCENT_DECODING_SHAPES.items()
    for label, key in VALID_UTF8_KEYS.items()
]
VERBATIM_VALID_KEY_BODIES = [
    pytest.param(build(key), key, id=f"{shape}-{label}")
    for shape, build in VERBATIM_KEY_SHAPES.items()
    for label, key in VERBATIM_KEYS.items()
]


class TestKeysThatAreNotValidUtf8:
    @pytest.mark.parametrize("body", INVALID_PERCENT_ENCODING_BODIES)
    def test_rejects_a_key_whose_percent_encoded_bytes_are_not_valid_utf8(
        self, body: str
    ) -> None:
        with pytest.raises(NotificationDecodeError):
            decode(body)

    @pytest.mark.parametrize("body", LONE_SURROGATE_BODIES)
    def test_rejects_a_key_that_contains_a_lone_surrogate(self, body: str) -> None:
        with pytest.raises(NotificationDecodeError):
            decode(body)

    @pytest.mark.parametrize(
        "body", [*INVALID_PERCENT_ENCODING_BODIES, *LONE_SURROGATE_BODIES]
    )
    def test_names_the_key_path_of_the_rejected_key(self, body: str) -> None:
        with pytest.raises(NotificationDecodeError, match=r"object\.key"):
            decode(body)

    @pytest.mark.parametrize(("body", "key"), PERCENT_ENCODED_VALID_KEY_BODIES)
    def test_still_decodes_a_percent_encoded_multi_byte_key(
        self, body: str, key: str
    ) -> None:
        decoded = decode(body)

        assert [event.key for event in decoded] == [ObjectKey(BUCKET, key)]

    @pytest.mark.parametrize(("body", "key"), VERBATIM_VALID_KEY_BODIES)
    def test_still_carries_an_eventbridge_key_verbatim(
        self, body: str, key: str
    ) -> None:
        decoded = decode(body)

        assert [event.key for event in decoded] == [ObjectKey(BUCKET, key)]

    def test_still_decodes_an_eventbridge_key_written_as_an_escaped_surrogate_pair(
        self,
    ) -> None:
        body = eventbridge_body_with_key("part-PAIR.parquet")

        decoded = decode(body.replace("PAIR", r"\ud83d\ude00"))

        assert [event.key for event in decoded] == [
            ObjectKey(BUCKET, "part-\U0001f600.parquet")
        ]


class TestKeyRoundTrips:
    @settings(max_examples=50, deadline=None)
    @given(key=NON_BLANK_KEYS)
    def test_direct_notification_decodes_back_to_the_original_key(
        self, key: str
    ) -> None:
        body = notification(
            s3_record(object_fields={**S3_OBJECT_FIELDS, "key": quote_plus(key)})
        )

        decoded = decode(body)

        assert [event.key for event in decoded] == [ObjectKey(BUCKET, key)]
        assert [event.version for event in decoded] == [
            ObjectVersion(ObjectKey(BUCKET, key), 52428, PUT_ETAG)
        ]

    @settings(max_examples=50, deadline=None)
    @given(key=NON_BLANK_KEYS)
    def test_eventbridge_event_carries_the_key_verbatim(self, key: str) -> None:
        detail = {
            **EVENTBRIDGE_DETAIL,
            "object": {**EVENTBRIDGE_OBJECT_FIELDS, "key": key},
        }

        decoded = decode(json.dumps(eventbridge_event(detail=detail)))

        assert [event.key for event in decoded] == [ObjectKey(BUCKET, key)]
        assert [event.version for event in decoded] == [
            ObjectVersion(ObjectKey(BUCKET, key), 6144, EVENTBRIDGE_ETAG)
        ]


def direct_body_with_object_fields(object_fields: Mapping[str, object]) -> str:
    return notification(s3_record(object_fields=object_fields))


def sns_body_with_object_fields(object_fields: Mapping[str, object]) -> str:
    return sns_envelope(direct_body_with_object_fields(object_fields))


def eventbridge_body_with_object_fields(object_fields: Mapping[str, object]) -> str:
    detail = {**EVENTBRIDGE_DETAIL, "object": object_fields}

    return json.dumps(eventbridge_event(detail=detail))


@dataclass(frozen=True, slots=True)
class VersionIdShape:
    section: str
    attribute: str
    etag: str
    object_fields: Mapping[str, object]
    build_body: Callable[[Mapping[str, object]], str]

    @property
    def path(self) -> str:
        return f"{self.section}.object.{self.attribute}"

    def body_with(self, version_id: object) -> str:
        return self.build_body({**self.object_fields, self.attribute: version_id})

    def body_without_version_id(self) -> str:
        return self.build_body(self.object_fields)


DIRECT_VERSION_ID = "096fKKXTRTtl3on89fVO.nfljtsv6qko"
SNS_VERSION_ID = "3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrH"
VERSIONED_FIXTURES = [
    pytest.param(
        "s3_notification_object_created_versioned.json",
        DIRECT_VERSION_ID,
        id="direct",
    ),
    pytest.param(
        "sns_notification_s3_created_versioned.json", SNS_VERSION_ID, id="sns-wrapped"
    ),
    pytest.param(
        "eventbridge_s3_object_created.json", EVENTBRIDGE_VERSION_ID, id="eventbridge"
    ),
]
VERSION_ID_SHAPES = [
    pytest.param(
        VersionIdShape(
            "s3",
            "versionId",
            PUT_ETAG,
            S3_OBJECT_FIELDS,
            direct_body_with_object_fields,
        ),
        id="direct",
    ),
    pytest.param(
        VersionIdShape(
            "s3",
            "versionId",
            PUT_ETAG,
            S3_OBJECT_FIELDS,
            sns_body_with_object_fields,
        ),
        id="sns-wrapped",
    ),
    pytest.param(
        VersionIdShape(
            "detail",
            "version-id",
            EVENTBRIDGE_ETAG,
            EVENTBRIDGE_OBJECT_FIELDS,
            eventbridge_body_with_object_fields,
        ),
        id="eventbridge",
    ),
]
BLANK_OR_NON_TEXT_VERSION_IDS = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param(7, id="number"),
    pytest.param(True, id="boolean"),
    pytest.param(["id"], id="list"),
    pytest.param({"id": "abc"}, id="object"),
]
NULL_VERSION_IDS = [
    pytest.param("null", id="null-text"),
    pytest.param(None, id="json-null"),
]


class TestVersionIds:
    @pytest.mark.parametrize(("fixture", "version_id"), VERSIONED_FIXTURES)
    def test_keeps_the_version_id_so_the_generation_is_the_version(
        self, fixture: str, version_id: str
    ) -> None:
        decoded = decode_fixture(fixture)

        assert version_ids_of(decoded) == (version_id,)
        assert generations_of(decoded) == (f"v:{version_id}",)

    @pytest.mark.parametrize("shape", VERSION_ID_SHAPES)
    @pytest.mark.parametrize("null_version_id", NULL_VERSION_IDS)
    def test_treats_a_null_version_id_as_unversioned_so_the_generation_is_the_etag(
        self, shape: VersionIdShape, null_version_id: str | None
    ) -> None:
        decoded = decode(shape.body_with(null_version_id))

        assert version_ids_of(decoded) == (None,)
        assert generations_of(decoded) == (f"e:{shape.etag}",)

    @pytest.mark.parametrize("shape", VERSION_ID_SHAPES)
    def test_has_no_version_id_when_the_notification_carries_none(
        self, shape: VersionIdShape
    ) -> None:
        decoded = decode(shape.body_without_version_id())

        assert version_ids_of(decoded) == (None,)
        assert generations_of(decoded) == (f"e:{shape.etag}",)

    @pytest.mark.parametrize("shape", VERSION_ID_SHAPES)
    @pytest.mark.parametrize("version_id", BLANK_OR_NON_TEXT_VERSION_IDS)
    def test_rejects_a_blank_or_non_text_version_id_naming_the_attribute(
        self, shape: VersionIdShape, version_id: object
    ) -> None:
        with pytest.raises(NotificationDecodeError, match=re.escape(shape.path)):
            decode(shape.body_with(version_id))
