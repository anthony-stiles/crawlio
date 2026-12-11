from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.object_events import ObjectEvent, ObjectEventError, ObjectEventKind

INVENTORY_KEY = ObjectKey(
    "example-lake", "lake/inventory/year=2026/month=10/part-0.parquet"
)
RATES_KEY = ObjectKey("example-lake", "lake/rates/year=2026/month=10/part-0.parquet")
INVENTORY_KEY_IN_OTHER_BUCKET = ObjectKey("other-lake", INVENTORY_KEY.key)
OCCURRED_AT = datetime(2026, 10, 27, 19, 5, tzinfo=UTC)
CORRELATION_ID = "message-1"
KINDS_WITHOUT_REQUIRED_VERSION = [
    ObjectEventKind.REMOVED,
    ObjectEventKind.LIFECYCLE_EXPIRED,
]


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


class ZoneWithoutOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


def version_of(key: ObjectKey = INVENTORY_KEY, etag: str = "abc123") -> ObjectVersion:
    return ObjectVersion(key, 1024, etag)


def event(
    kind: ObjectEventKind,
    version: ObjectVersion | None,
    key: ObjectKey = INVENTORY_KEY,
    occurred_at: datetime = OCCURRED_AT,
    correlation_id: str = CORRELATION_ID,
) -> ObjectEvent:
    return ObjectEvent(kind, key, version, occurred_at, correlation_id)


def created_event() -> ObjectEvent:
    return event(ObjectEventKind.CREATED, version_of())


class TestObjectEventKind:
    @pytest.mark.parametrize(
        ("kind", "text"),
        [
            (ObjectEventKind.CREATED, "created"),
            (ObjectEventKind.REMOVED, "removed"),
            (ObjectEventKind.LIFECYCLE_EXPIRED, "lifecycle_expired"),
        ],
    )
    def test_serialises_to_its_string_value(
        self, kind: ObjectEventKind, text: str
    ) -> None:
        assert kind == text
        assert str(kind) == text
        assert ObjectEventKind(text) is kind

    def test_is_a_closed_set_of_three_kinds(self) -> None:
        assert {kind.value for kind in ObjectEventKind} == {
            "created",
            "removed",
            "lifecycle_expired",
        }


class TestObjectEventConstruction:
    def test_created_event_carries_every_field(self) -> None:
        version = version_of()

        created = ObjectEvent(
            ObjectEventKind.CREATED, INVENTORY_KEY, version, OCCURRED_AT, "message-1"
        )

        assert created.kind is ObjectEventKind.CREATED
        assert created.key == INVENTORY_KEY
        assert created.version == version
        assert created.occurred_at == OCCURRED_AT
        assert created.correlation_id == "message-1"

    @pytest.mark.parametrize("kind", KINDS_WITHOUT_REQUIRED_VERSION)
    def test_accepts_a_missing_version_when_the_object_is_gone(
        self, kind: ObjectEventKind
    ) -> None:
        gone = event(kind, None)

        assert gone.version is None

    @pytest.mark.parametrize("kind", KINDS_WITHOUT_REQUIRED_VERSION)
    def test_accepts_a_matching_version_when_the_object_is_gone(
        self, kind: ObjectEventKind
    ) -> None:
        last_version = version_of()

        gone = event(kind, last_version)

        assert gone.version == last_version

    @pytest.mark.parametrize(
        "zone",
        [UTC, timezone(timedelta(hours=-5)), timezone(timedelta(hours=9, minutes=30))],
    )
    def test_keeps_aware_timestamps_unchanged_in_any_offset(self, zone: tzinfo) -> None:
        occurred_at = datetime(2026, 10, 27, 14, 5, tzinfo=zone)

        created = event(ObjectEventKind.CREATED, version_of(), occurred_at=occurred_at)

        assert created.occurred_at == occurred_at
        assert created.occurred_at.utcoffset() == zone.utcoffset(None)
        assert created.occurred_at.hour == 14


class TestObjectEventValidation:
    def test_rejects_a_created_event_without_a_version(self) -> None:
        with pytest.raises(ObjectEventError):
            event(ObjectEventKind.CREATED, None)

    @pytest.mark.parametrize("kind", list(ObjectEventKind))
    @pytest.mark.parametrize("other_key", [RATES_KEY, INVENTORY_KEY_IN_OTHER_BUCKET])
    def test_rejects_a_version_that_belongs_to_a_different_key(
        self, kind: ObjectEventKind, other_key: ObjectKey
    ) -> None:
        with pytest.raises(ObjectEventError):
            event(kind, version_of(other_key))

    @pytest.mark.parametrize("kind", list(ObjectEventKind))
    def test_rejects_a_naive_timestamp(self, kind: ObjectEventKind) -> None:
        naive = datetime(2026, 10, 27, 19, 5)

        with pytest.raises(ObjectEventError):
            event(kind, version_of(), occurred_at=naive)

    def test_rejects_a_timestamp_whose_zone_reports_no_utc_offset(self) -> None:
        unknown_offset = datetime(2026, 10, 27, 19, 5, tzinfo=ZoneWithoutOffset())

        with pytest.raises(ObjectEventError):
            event(ObjectEventKind.CREATED, version_of(), occurred_at=unknown_offset)

    @pytest.mark.parametrize("correlation_id", ["", " ", "\t\n"])
    def test_rejects_a_blank_correlation_id(self, correlation_id: str) -> None:
        with pytest.raises(ObjectEventError):
            event(ObjectEventKind.CREATED, version_of(), correlation_id=correlation_id)


class TestObjectEventValueSemantics:
    def test_equal_events_hash_equal_and_share_one_dict_slot(self) -> None:
        first = created_event()
        second = created_event()

        assert first == second
        assert hash(first) == hash(second)
        assert {first: "recorded"}[second] == "recorded"

    @pytest.mark.parametrize(
        "different",
        [
            pytest.param(event(ObjectEventKind.REMOVED, version_of()), id="kind"),
            pytest.param(
                event(ObjectEventKind.CREATED, version_of(RATES_KEY), RATES_KEY),
                id="key",
            ),
            pytest.param(
                event(ObjectEventKind.CREATED, version_of(etag="def456")),
                id="version",
            ),
            pytest.param(
                event(
                    ObjectEventKind.CREATED,
                    version_of(),
                    occurred_at=OCCURRED_AT + timedelta(minutes=1),
                ),
                id="occurred-at",
            ),
            pytest.param(
                event(
                    ObjectEventKind.CREATED, version_of(), correlation_id="message-2"
                ),
                id="correlation-id",
            ),
        ],
    )
    def test_events_differ_in_any_single_field(self, different: ObjectEvent) -> None:
        assert created_event() != different

    @pytest.mark.parametrize(
        "field_name",
        ["kind", "key", "version", "occurred_at", "correlation_id"],
    )
    def test_cannot_be_modified(self, field_name: str) -> None:
        created = created_event()

        with pytest.raises(FrozenInstanceError):
            assign(created, field_name, None)

    def test_carries_no_instance_dictionary(self) -> None:
        assert not hasattr(created_event(), "__dict__")
