import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.domain.layout import S3Location
from crawlio.ports.archive import Archive, ArchivedObjectNotFound, ArchiveUnavailable

from ...contracts.archive_contract import (
    ARCHIVE_LOCATION,
    SNAPSHOT_NAME,
    SNAPSHOT_URI,
    ArchiveContract,
)

PAYLOAD = b"archived payload"


class TestArchiveUnavailable:
    def test_keeps_the_uri_of_the_unavailable_archive(self) -> None:
        unavailable = ArchiveUnavailable(SNAPSHOT_URI)

        assert unavailable.uri == SNAPSHOT_URI

    def test_names_the_uri_it_could_not_reach(self) -> None:
        unavailable = ArchiveUnavailable(SNAPSHOT_URI)

        assert str(unavailable) == f"the archive holding {SNAPSHOT_URI} does not exist"

    def test_is_not_mistaken_for_an_object_missing_from_a_present_archive(
        self,
    ) -> None:
        unavailable = ArchiveUnavailable(SNAPSHOT_URI)

        assert isinstance(unavailable, Exception)
        assert not isinstance(unavailable, ArchivedObjectNotFound)


class TestInMemoryArchive(ArchiveContract):
    @pytest.fixture
    def archive(self) -> Archive:
        return InMemoryArchive(ARCHIVE_LOCATION)


class TestInMemoryArchiveLocation:
    @pytest.mark.parametrize(
        ("location", "expected_prefix"),
        [
            (
                S3Location("example-archive", "crawlio/archive/"),
                "s3://example-archive/crawlio/archive/",
            ),
            (S3Location("example-archive", ""), "s3://example-archive/"),
        ],
    )
    def test_puts_under_the_configured_location(
        self, location: S3Location, expected_prefix: str
    ) -> None:
        archive: Archive = InMemoryArchive(location)

        uri = archive.put(SNAPSHOT_NAME, PAYLOAD)

        assert uri == expected_prefix + SNAPSHOT_NAME


class TestInMemoryArchiveIsolation:
    def test_archives_do_not_share_their_objects(self) -> None:
        writer: Archive = InMemoryArchive(ARCHIVE_LOCATION)
        reader: Archive = InMemoryArchive(ARCHIVE_LOCATION)
        uri = writer.put(SNAPSHOT_NAME, PAYLOAD)

        with pytest.raises(ArchivedObjectNotFound) as raised:
            reader.get(uri)

        assert raised.value.uri == uri
