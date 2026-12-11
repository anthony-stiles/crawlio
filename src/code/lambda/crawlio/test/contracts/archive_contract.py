import pytest
from crawlio.domain.layout import S3Location
from crawlio.ports.archive import Archive, ArchivedObjectNotFound

ARCHIVE_LOCATION = S3Location("example-lake", "crawlio/archive/")
SNAPSHOT_NAME = "snapshots/example_db/inventory/change-1.json.gz"
SNAPSHOT_URI = (
    "s3://example-lake/crawlio/archive/snapshots/example_db/inventory/change-1.json.gz"
)
FLAT_NAME = "change-1.json.gz"
FLAT_URI = "s3://example-lake/crawlio/archive/change-1.json.gz"
PLAN_NAME = "reconcile/plan-1.jsonl"
UNKNOWN_URI = (
    "s3://example-lake/crawlio/archive/snapshots/example_db/inventory/missing.json.gz"
)
OTHER_PREFIX_URI = (
    "s3://example-lake/crawlio/other/snapshots/example_db/inventory/change-1.json.gz"
)
RESERVED_NAME = "snapshots/example_db/zürich inventory/change 1+2%.json.gz"
RESERVED_URI = (
    "s3://example-lake/crawlio/archive/snapshots/example_db/zürich inventory/"
    "change 1+2%.json.gz"
)
FIRST_PAYLOAD = b"first payload"
SECOND_PAYLOAD = b"second payload"
EVERY_BYTE_VALUE = bytes(range(256))
HALF_A_MEBIBYTE = EVERY_BYTE_VALUE * 2048


class ArchiveContract:
    @pytest.fixture
    def archive(self) -> Archive:
        raise NotImplementedError

    @pytest.mark.parametrize(
        ("name", "expected_uri"),
        [(SNAPSHOT_NAME, SNAPSHOT_URI), (FLAT_NAME, FLAT_URI)],
    )
    def test_put_returns_the_uri_of_the_archive_prefix_and_name(
        self, archive: Archive, name: str, expected_uri: str
    ) -> None:
        uri = archive.put(name, FIRST_PAYLOAD)

        assert uri == expected_uri

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(b"", id="empty"),
            pytest.param(EVERY_BYTE_VALUE, id="every-byte-value"),
            pytest.param(HALF_A_MEBIBYTE, id="half-a-mebibyte"),
        ],
    )
    def test_get_returns_exactly_the_bytes_that_were_put(
        self, archive: Archive, payload: bytes
    ) -> None:
        uri = archive.put(SNAPSHOT_NAME, payload)

        assert archive.get(uri) == payload

    def test_get_keeps_differently_named_payloads_apart(self, archive: Archive) -> None:
        snapshot_uri = archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)
        plan_uri = archive.put(PLAN_NAME, SECOND_PAYLOAD)

        assert archive.get(snapshot_uri) == FIRST_PAYLOAD
        assert archive.get(plan_uri) == SECOND_PAYLOAD

    def test_put_of_the_same_name_again_overwrites_and_returns_the_same_uri(
        self, archive: Archive
    ) -> None:
        first_uri = archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        second_uri = archive.put(SNAPSHOT_NAME, SECOND_PAYLOAD)

        assert second_uri == first_uri
        assert archive.get(second_uri) == SECOND_PAYLOAD

    def test_put_and_get_keep_names_with_unicode_and_reserved_characters(
        self, archive: Archive
    ) -> None:
        uri = archive.put(RESERVED_NAME, FIRST_PAYLOAD)

        assert uri == RESERVED_URI
        assert archive.get(uri) == FIRST_PAYLOAD

    def test_get_does_not_find_the_same_name_under_another_prefix(
        self, archive: Archive
    ) -> None:
        archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(OTHER_PREFIX_URI)

        assert raised.value.uri == OTHER_PREFIX_URI

    def test_get_of_an_unknown_uri_raises_not_found_carrying_the_uri(
        self, archive: Archive
    ) -> None:
        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(UNKNOWN_URI)

        assert raised.value.uri == UNKNOWN_URI

    def test_get_of_an_unknown_uri_raises_not_found_when_other_payloads_exist(
        self, archive: Archive
    ) -> None:
        archive.put(SNAPSHOT_NAME, FIRST_PAYLOAD)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            archive.get(UNKNOWN_URI)

        assert raised.value.uri == UNKNOWN_URI
