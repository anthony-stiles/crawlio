import base64
import hashlib
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from crawlio.domain.identity import (
    ETAG_GENERATION_PREFIX,
    VERSION_ID_GENERATION_PREFIX,
    ChecksumType,
    ObjectChecksum,
    ObjectKey,
    ObjectVersion,
)
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import (
    InvalidByteRange,
    ObjectGenerationChanged,
    ObjectRemoved,
)
from crawlio.ports.object_store import ObjectStore

BUCKET = "example-lake"
OTHER_BUCKET = "example-archive"
INVENTORY = S3Location(BUCKET, "lake/inventory/")
WHOLE_BUCKET = S3Location(BUCKET, "")
PAGE_OVERFLOW = 1001
CONTENT = b"0123456789"
REWRITTEN_CONTENT = b"abcdefghij"
LONGER_CONTENT = b"0123456789-and-more"
STALE_ETAG = "0" * 32
SEQUENCER = "0055AED6DCD90281E5"
GIVEN_LAST_MODIFIED = datetime(2001, 9, 9, 1, 46, 40, tzinfo=UTC)
UNKNOWN_VERSION_ID = "3HL4kqtJlcpXroDTDmJ.rmSpXd3dIFRO"
OBJECT_REMOVED_HELD_REASON = "object stores raise ObjectRemoved once ingest maps it"
OBJECT_REMOVED_HELD_XFAIL = pytest.mark.xfail(
    strict=True, raises=ObjectGenerationChanged, reason=OBJECT_REMOVED_HELD_REASON
)
CHECKSUM_REQUESTS = [
    pytest.param(False, id="without-checksum"),
    pytest.param(True, id="with-checksum"),
]
CONTENTS_WITH_DIFFERENT_CHECKSUMS = [
    pytest.param(CONTENT, id="content"),
    pytest.param(REWRITTEN_CONTENT, id="rewritten-content"),
    pytest.param(LONGER_CONTENT, id="longer-content"),
]


def full_object_checksum_of(data: bytes) -> ObjectChecksum:
    digest = base64.b64encode(hashlib.sha256(data).digest()).decode()

    return ObjectChecksum(digest, ChecksumType.FULL_OBJECT)


def inventory_key(relative: str, bucket: str = BUCKET) -> ObjectKey:
    return ObjectKey(bucket, INVENTORY.key_for(relative))


def inventory_prefix(relative: str) -> S3Location:
    return S3Location(BUCKET, INVENTORY.key_for(relative))


DIRECT_KEY = inventory_key("part-0.parquet")
OCTOBER_2026_KEY = inventory_key("year=2026/month=10/part-0.parquet")
OCTOBER_2026_OTHER_KEY = inventory_key("year=2026/month=10/part-1.parquet")
NOVEMBER_2026_KEY = inventory_key("year=2026/month=11/part-0.parquet")
JANUARY_2025_KEY = inventory_key("year=2025/month=01/part-0.parquet")
DEEP_KEY = inventory_key("year=2026/month=10/day=01/hour=00/part-0.parquet")
SIBLING_KEY = ObjectKey(
    BUCKET, "lake/inventory_archive/year=2020/month=01/part-0.parquet"
)
OUTSIDE_INVENTORY_KEY = ObjectKey(BUCKET, "lake/rates/year=2026/part-0.parquet")
OTHER_BUCKET_KEY = inventory_key("year=2030/month=01/part-0.parquet", OTHER_BUCKET)
OCTOBER_2026_IN_OTHER_BUCKET_KEY = ObjectKey(OTHER_BUCKET, OCTOBER_2026_KEY.key)
LOCATION_MARKER_KEY = ObjectKey(BUCKET, INVENTORY.prefix)
YEAR_2026_MARKER_KEY = inventory_key("year=2026/")
ZURICH_KEY = inventory_key("city=Zürich/part 1+2%.parquet")
EMPTY_SEGMENT_KEY = inventory_key("year=2026//part-0.parquet")

YEAR_2025 = inventory_prefix("year=2025/")
YEAR_2026 = inventory_prefix("year=2026/")
OCTOBER_2026 = inventory_prefix("year=2026/month=10/")
NOVEMBER_2026 = inventory_prefix("year=2026/month=11/")
ZURICH = inventory_prefix("city=Zürich/")
EMPTY_SEGMENT = inventory_prefix("year=2026//")
LAKE_ROOT = S3Location(BUCKET, "lake/")


def uris(items: Iterable[ObjectKey | S3Location]) -> list[str]:
    return sorted(item.uri for item in items)


def listed_object_uris(object_store: ObjectStore, location: S3Location) -> list[str]:
    return uris(version.key for version in object_store.list_objects(location))


def listed_prefix_uris(object_store: ObjectStore, location: S3Location) -> list[str]:
    return uris(object_store.list_prefixes(location))


def listed_version(object_store: ObjectStore, key: ObjectKey) -> ObjectVersion:
    listing = object_store.list_objects(S3Location(key.bucket, INVENTORY.prefix))

    return next(version for version in listing if version.key == key)


def last_modified_of(version: ObjectVersion) -> datetime:
    assert version.last_modified is not None

    return version.last_modified


def is_whole_second_utc(moment: datetime) -> bool:
    return moment.tzinfo is UTC and moment.microsecond == 0


class ObjectStoreContract:
    @pytest.fixture
    def object_store(self) -> ObjectStore:
        raise NotImplementedError

    def put_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        raise NotImplementedError

    def delete_object(self, object_store: ObjectStore, key: ObjectKey) -> None:
        raise NotImplementedError

    def delete_object_version(
        self, object_store: ObjectStore, key: ObjectKey, version_id: str
    ) -> None:
        raise NotImplementedError

    @pytest.fixture
    def versioned_object_store(self) -> ObjectStore:
        raise NotImplementedError

    def put_object_with_sha256(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        raise NotImplementedError

    def let_a_second_pass(self) -> None:
        raise NotImplementedError

    def put_all(
        self,
        object_store: ObjectStore,
        keys: Iterable[ObjectKey],
        data: bytes = CONTENT,
    ) -> None:
        for key in keys:
            self.put_object(object_store, key, data)

    def store_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes = CONTENT
    ) -> ObjectVersion:
        self.put_object(object_store, key, data)

        return listed_version(object_store, key)

    def store_pinned_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes = CONTENT
    ) -> ObjectVersion:
        return object_store.head(self.store_object(object_store, key, data))

    def delete_pinned_version(
        self, object_store: ObjectStore, pinned: ObjectVersion
    ) -> None:
        assert pinned.version_id is not None
        self.delete_object_version(object_store, pinned.key, pinned.version_id)

    def test_list_objects_returns_an_iterator(self, object_store: ObjectStore) -> None:
        listing = object_store.list_objects(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_list_objects_yields_every_object_under_the_location_at_any_depth(
        self, object_store: ObjectStore
    ) -> None:
        keys = [DIRECT_KEY, OCTOBER_2026_KEY, JANUARY_2025_KEY, DEEP_KEY]
        self.put_all(object_store, keys)

        listed = listed_object_uris(object_store, INVENTORY)

        assert listed == uris(keys)

    def test_list_objects_describes_each_object(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)

        (version,) = object_store.list_objects(INVENTORY)

        assert version.key == OCTOBER_2026_KEY
        assert version.size == len(CONTENT)
        assert version.etag.strip()
        assert version.sequencer is None

    def test_list_objects_reports_etag_generations_even_for_checksummed_objects(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)

        (version,) = object_store.list_objects(INVENTORY)

        assert version.version_id is None
        assert version.checksum is None
        assert version.generation == f"e:{version.etag}"

    def test_list_objects_of_a_child_location_yields_only_its_objects_at_any_depth(
        self, object_store: ObjectStore
    ) -> None:
        keys = [OCTOBER_2026_KEY, DEEP_KEY]
        self.put_all(
            object_store, [*keys, NOVEMBER_2026_KEY, JANUARY_2025_KEY, DIRECT_KEY]
        )

        listed = listed_object_uris(object_store, OCTOBER_2026)

        assert listed == uris(keys)

    def test_list_objects_skips_keys_that_only_share_a_string_prefix(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, SIBLING_KEY])

        listed = listed_object_uris(object_store, INVENTORY)

        assert listed == uris([OCTOBER_2026_KEY])

    def test_list_objects_skips_objects_of_other_prefixes(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, OUTSIDE_INVENTORY_KEY])

        listed = listed_object_uris(object_store, INVENTORY)

        assert listed == uris([OCTOBER_2026_KEY])

    def test_list_objects_skips_objects_of_other_buckets(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, OTHER_BUCKET_KEY])

        listed = listed_object_uris(object_store, INVENTORY)

        assert listed == uris([OCTOBER_2026_KEY])

    def test_list_objects_yields_nothing_for_a_location_without_objects(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OUTSIDE_INVENTORY_KEY, SIBLING_KEY])

        listed = list(object_store.list_objects(INVENTORY))

        assert listed == []

    def test_list_objects_yields_nothing_for_an_empty_store(
        self, object_store: ObjectStore
    ) -> None:
        listed = list(object_store.list_objects(INVENTORY))

        assert listed == []

    def test_list_objects_of_a_bucket_root_yields_every_object_of_that_bucket(
        self, object_store: ObjectStore
    ) -> None:
        keys = [OCTOBER_2026_KEY, OUTSIDE_INVENTORY_KEY]
        self.put_all(object_store, [*keys, OTHER_BUCKET_KEY])

        listed = listed_object_uris(object_store, WHOLE_BUCKET)

        assert listed == uris(keys)

    def test_list_objects_reports_empty_objects_with_size_zero(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, b"")

        (version,) = object_store.list_objects(INVENTORY)

        assert version.size == 0

    def test_list_objects_yields_directory_marker_objects_including_the_location_marker(
        self, object_store: ObjectStore
    ) -> None:
        markers = [LOCATION_MARKER_KEY, YEAR_2026_MARKER_KEY]
        self.put_all(object_store, markers, b"")

        listed = list(object_store.list_objects(INVENTORY))

        assert uris(version.key for version in listed) == uris(markers)
        assert {version.size for version in listed} == {0}

    def test_list_objects_and_open_handle_unicode_and_reserved_characters_in_keys(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, ZURICH_KEY, CONTENT)

        (version,) = object_store.list_objects(INVENTORY)

        assert version.key == ZURICH_KEY
        assert object_store.open(version).read_range(0, 4) == b"0123"

    def test_every_listed_version_opens_to_the_content_stored_under_its_key(
        self, object_store: ObjectStore
    ) -> None:
        contents = {
            DIRECT_KEY: CONTENT,
            OCTOBER_2026_KEY: REWRITTEN_CONTENT,
            DEEP_KEY: LONGER_CONTENT,
        }
        for key, data in contents.items():
            self.put_object(object_store, key, data)

        read_back = {
            version.key: object_store.open(version).read_range(0, version.size)
            for version in object_store.list_objects(INVENTORY)
        }

        assert read_back == contents

    def test_list_objects_reports_an_overwritten_object_once_with_its_latest_content(
        self, object_store: ObjectStore
    ) -> None:
        first = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        (latest,) = object_store.list_objects(INVENTORY)

        assert latest.key == OCTOBER_2026_KEY
        assert latest.size == len(LONGER_CONTENT)
        assert latest.etag != first.etag

    def test_list_objects_reports_the_last_modified_of_each_object_in_whole_seconds_utc(
        self, object_store: ObjectStore
    ) -> None:
        keys = [DIRECT_KEY, OCTOBER_2026_KEY]
        self.put_all(object_store, keys)

        listed = list(object_store.list_objects(INVENTORY))

        assert len(listed) == len(keys)
        assert all(is_whole_second_utc(last_modified_of(version)) for version in listed)

    def test_list_objects_reports_a_later_last_modified_for_an_overwritten_object(
        self, object_store: ObjectStore
    ) -> None:
        first = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.let_a_second_pass()
        self.put_object(object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        (latest,) = object_store.list_objects(INVENTORY)

        assert last_modified_of(latest) > last_modified_of(first)

    def test_list_objects_stops_listing_a_deleted_object(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, JANUARY_2025_KEY])
        self.delete_object(object_store, OCTOBER_2026_KEY)

        listed = listed_object_uris(object_store, INVENTORY)

        assert listed == uris([JANUARY_2025_KEY])

    def test_list_objects_continues_past_one_page_of_results(
        self, object_store: ObjectStore
    ) -> None:
        keys = [
            inventory_key(f"part-{number:04d}.parquet")
            for number in range(PAGE_OVERFLOW)
        ]
        self.put_all(object_store, keys)

        listed = listed_object_uris(object_store, INVENTORY)

        assert len(listed) == PAGE_OVERFLOW
        assert listed == uris(keys)

    def test_list_prefixes_returns_an_iterator(self, object_store: ObjectStore) -> None:
        listing = object_store.list_prefixes(INVENTORY)

        assert isinstance(listing, Iterator)

    def test_list_prefixes_yields_each_child_prefix_one_level_down(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, JANUARY_2025_KEY])

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2025, YEAR_2026])

    def test_list_prefixes_yields_a_prefix_once_however_many_objects_it_holds(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(
            object_store,
            [OCTOBER_2026_KEY, OCTOBER_2026_OTHER_KEY, NOVEMBER_2026_KEY, DEEP_KEY],
        )

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_ignores_objects_directly_under_the_location(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [DIRECT_KEY, OCTOBER_2026_KEY])

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_yields_nothing_when_the_location_only_holds_objects(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, DIRECT_KEY, CONTENT)

        listed = list(object_store.list_prefixes(INVENTORY))

        assert listed == []

    def test_list_prefixes_walks_one_level_further_from_a_child_prefix(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(
            object_store, [OCTOBER_2026_KEY, NOVEMBER_2026_KEY, JANUARY_2025_KEY]
        )

        listed = listed_prefix_uris(object_store, YEAR_2026)

        assert listed == uris([OCTOBER_2026, NOVEMBER_2026])

    def test_list_prefixes_skips_prefixes_that_only_share_a_string_prefix(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, SIBLING_KEY])

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_skips_prefixes_of_other_buckets(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, OTHER_BUCKET_KEY])

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_yields_nothing_for_a_location_without_objects(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OUTSIDE_INVENTORY_KEY, SIBLING_KEY])

        listed = list(object_store.list_prefixes(INVENTORY))

        assert listed == []

    def test_list_prefixes_of_a_bucket_root_yields_the_top_level_prefixes(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, OTHER_BUCKET_KEY])

        listed = listed_prefix_uris(object_store, WHOLE_BUCKET)

        assert listed == uris([LAKE_ROOT])

    def test_list_prefixes_yields_the_prefix_of_a_directory_marker_object(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [LOCATION_MARKER_KEY, YEAR_2026_MARKER_KEY], b"")

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_yields_prefixes_with_unicode_and_reserved_characters(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, ZURICH_KEY, CONTENT)

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([ZURICH])

    def test_list_prefixes_yields_the_empty_named_prefix_of_consecutive_delimiters(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, EMPTY_SEGMENT_KEY, CONTENT)

        listed = listed_prefix_uris(object_store, YEAR_2026)

        assert listed == uris([EMPTY_SEGMENT])
        assert list(object_store.list_prefixes(EMPTY_SEGMENT)) == []

    def test_list_prefixes_stops_listing_a_prefix_whose_objects_were_all_deleted(
        self, object_store: ObjectStore
    ) -> None:
        self.put_all(object_store, [OCTOBER_2026_KEY, JANUARY_2025_KEY])
        self.delete_object(object_store, JANUARY_2025_KEY)

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_list_prefixes_continues_past_one_page_of_results(
        self, object_store: ObjectStore
    ) -> None:
        days = [f"day={number:04d}/" for number in range(PAGE_OVERFLOW)]
        self.put_all(
            object_store, [inventory_key(f"{day}part-0.parquet") for day in days]
        )

        listed = listed_prefix_uris(object_store, INVENTORY)

        assert len(listed) == PAGE_OVERFLOW
        assert listed == uris(inventory_prefix(day) for day in days)

    def test_open_describes_the_version_it_was_opened_for(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY)

        source = object_store.open(version)

        assert source.key == OCTOBER_2026_KEY.key
        assert source.size == version.size
        assert source.etag == version.etag

    @pytest.mark.parametrize(
        ("offset", "length", "expected"),
        [
            (0, 10, b"0123456789"),
            (0, 1, b"0"),
            (2, 3, b"234"),
            (9, 1, b"9"),
            (5, 5, b"56789"),
        ],
    )
    def test_open_reads_the_requested_bytes(
        self, object_store: ObjectStore, offset: int, length: int, expected: bytes
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        data = object_store.open(version).read_range(offset, length)

        assert data == expected

    def test_open_reads_the_bucket_of_the_version_when_another_bucket_has_the_same_key(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        other_version = self.store_object(
            object_store, OCTOBER_2026_IN_OTHER_BUCKET_KEY, REWRITTEN_CONTENT
        )

        data = object_store.open(version).read_range(0, 4)
        other_data = object_store.open(other_version).read_range(0, 4)

        assert data == b"0123"
        assert other_data == b"abcd"

    @pytest.mark.parametrize(
        ("offset", "length"),
        [(-1, 1), (0, 0), (0, -1), (5, 6), (10, 1), (0, 11), (11, 1)],
    )
    def test_open_rejects_ranges_outside_the_object(
        self, object_store: ObjectStore, offset: int, length: int
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        with pytest.raises(InvalidByteRange):
            object_store.open(version).read_range(offset, length)

    @pytest.mark.parametrize(("offset", "length"), [(0, 1), (1, 1), (0, 0)])
    def test_open_rejects_every_range_of_an_empty_object(
        self, object_store: ObjectStore, offset: int, length: int
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, b"")

        with pytest.raises(InvalidByteRange):
            object_store.open(version).read_range(offset, length)

    def test_open_reports_a_generation_change_when_the_object_was_overwritten(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(version).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    def test_open_reports_a_removal_when_the_object_was_deleted(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.open(version).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    def test_a_source_opened_before_an_overwrite_refuses_to_read_afterwards(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            source.read_range(0, 4)

    def test_a_source_opened_before_a_deletion_reports_a_removal_when_read_afterwards(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            source.read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    def test_open_refuses_a_version_whose_etag_is_not_the_stored_etag(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)
        stale = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(stale).read_range(0, 4)

        assert raised.value.expected_generation == stale.generation

    def test_open_reports_a_removal_of_an_object_that_was_never_stored(
        self, object_store: ObjectStore
    ) -> None:
        unknown = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.open(unknown).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == unknown.generation

    def test_rewriting_different_content_of_the_same_size_changes_the_etag(
        self, object_store: ObjectStore
    ) -> None:
        first = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        second = self.store_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        assert second.etag != first.etag

    def test_open_reads_a_version_that_carries_a_sequencer_by_its_etag(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        notified = replace(version, sequencer=SEQUENCER)

        source = object_store.open(notified)

        assert source.etag == version.etag
        assert source.read_range(2, 3) == b"234"

    def test_open_reports_the_etag_and_not_the_sequencer_as_the_expected_generation(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)
        stale = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG, SEQUENCER)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(stale).read_range(0, 4)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{STALE_ETAG}"
        )

    def test_open_reports_no_last_modified_before_the_first_read(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        source = object_store.open(version)

        assert source.last_modified is None

    def test_open_reports_the_last_modified_of_the_stored_object_after_the_first_read(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)

        source.read_range(0, 4)

        last_modified = source.last_modified
        assert last_modified is not None
        assert is_whole_second_utc(last_modified)
        assert last_modified == last_modified_of(object_store.head(version))

    def test_open_reports_no_last_modified_after_a_read_outside_the_object(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)

        with pytest.raises(InvalidByteRange):
            source.read_range(0, len(CONTENT) + 1)

        assert source.last_modified is None

    def test_open_reports_no_last_modified_after_a_read_of_an_overwritten_object(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            source.read_range(0, 4)

        assert source.last_modified is None

    def test_open_reports_no_last_modified_after_a_read_of_a_deleted_object(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved):
            source.read_range(0, 4)

        assert source.last_modified is None

    def test_open_reports_the_last_modified_once_a_read_succeeds_after_a_failed_one(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        with pytest.raises(InvalidByteRange):
            source.read_range(0, len(CONTENT) + 1)

        source.read_range(0, 4)

        assert source.last_modified == last_modified_of(version)

    def test_open_keeps_the_first_last_modified_when_a_later_read_follows_an_identical_rewrite(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        source = object_store.open(version)
        source.read_range(0, 4)
        self.let_a_second_pass()
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)

        source.read_range(4, 4)

        rewritten = object_store.head(version)
        assert last_modified_of(rewritten) > last_modified_of(version)
        assert source.last_modified == last_modified_of(version)

    def test_head_describes_the_listed_version(self, object_store: ObjectStore) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(listed)

        assert described.key == OCTOBER_2026_KEY
        assert described.size == len(CONTENT)
        assert described.etag == listed.etag
        assert described.version_id is None
        assert described.checksum is None
        assert described.sequencer is None

    def test_head_keeps_the_sequencer_of_the_version_it_was_given(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(replace(listed, sequencer=SEQUENCER))

        assert described.sequencer == SEQUENCER
        assert described.etag == listed.etag

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_the_last_modified_of_the_listed_version(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(listed, with_checksum=with_checksum)

        assert is_whole_second_utc(last_modified_of(described))
        assert last_modified_of(described) == last_modified_of(listed)

    def test_head_reports_the_stored_last_modified_whatever_last_modified_it_was_given(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(
            replace(listed, last_modified=GIVEN_LAST_MODIFIED)
        )

        assert last_modified_of(described) == last_modified_of(listed)

    def test_head_keeps_the_sequencer_it_was_given_and_reports_the_stored_last_modified(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(replace(listed, sequencer=SEQUENCER))

        assert described.sequencer == SEQUENCER
        assert last_modified_of(described) == last_modified_of(listed)

    def test_head_reports_a_later_last_modified_when_the_object_was_rewritten_identically(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.let_a_second_pass()
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(version)

        assert described.etag == version.etag
        assert last_modified_of(described) > last_modified_of(version)

    def test_head_reports_the_stored_size_whatever_size_it_was_given(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(replace(listed, size=len(CONTENT) + 1))

        assert described.size == len(CONTENT)

    def test_head_describes_the_bucket_of_the_version_when_another_bucket_has_the_same_key(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        other_listed = self.store_object(
            object_store, OCTOBER_2026_IN_OTHER_BUCKET_KEY, LONGER_CONTENT
        )

        described = object_store.head(listed)
        other_described = object_store.head(other_listed)

        assert described.size == len(CONTENT)
        assert other_described.size == len(LONGER_CONTENT)
        assert other_described.key == OCTOBER_2026_IN_OTHER_BUCKET_KEY

    def test_head_reports_no_checksum_for_an_object_stored_without_one_even_when_asked(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(listed, with_checksum=True)

        assert described.checksum is None
        assert described.generation == f"e:{listed.etag}"

    def test_head_does_not_report_the_checksum_unless_asked(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)
        listed = listed_version(object_store, OCTOBER_2026_KEY)

        described = object_store.head(listed)

        assert described.checksum is None
        assert described.generation == f"e:{listed.etag}"

    @pytest.mark.parametrize("data", CONTENTS_WITH_DIFFERENT_CHECKSUMS)
    def test_head_reports_the_sha256_checksum_of_the_stored_content_when_asked(
        self, object_store: ObjectStore, data: bytes
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, data)
        listed = listed_version(object_store, OCTOBER_2026_KEY)

        described = object_store.head(listed, with_checksum=True)

        assert described.checksum == full_object_checksum_of(data)

    def test_head_reports_the_stored_checksum_whatever_checksum_it_was_given(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)
        listed = listed_version(object_store, OCTOBER_2026_KEY)
        claimed = replace(listed, checksum=full_object_checksum_of(REWRITTEN_CONTENT))

        described = object_store.head(claimed, with_checksum=True)

        assert described.checksum == full_object_checksum_of(CONTENT)

    def test_head_reports_no_checksum_for_an_object_stored_without_one_whatever_checksum_it_was_given(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        claimed = replace(listed, checksum=full_object_checksum_of(CONTENT))

        described = object_store.head(claimed, with_checksum=True)

        assert described.checksum is None
        assert described.generation == f"e:{listed.etag}"

    def test_head_describes_a_checksummed_object_by_its_checksum_generation(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)
        listed = listed_version(object_store, OCTOBER_2026_KEY)

        described = object_store.head(listed, with_checksum=True)

        assert described.generation == (
            f"s:sha256:{full_object_checksum_of(CONTENT).sha256}"
        )
        assert described.etag == listed.etag
        assert described.size == len(CONTENT)

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_generation_change_when_the_object_was_overwritten(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.head(version, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_removal_when_the_object_was_deleted(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.head(version, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_refuses_a_version_whose_etag_is_not_the_stored_etag(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)
        stale = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.head(stale, with_checksum=with_checksum)

        assert raised.value.expected_generation == stale.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_removal_of_an_object_that_was_never_stored(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        unknown = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.head(unknown, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == unknown.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_refuses_a_version_id_on_a_store_without_versioning(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        unknown = replace(listed, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectGenerationChanged):
            object_store.head(unknown, with_checksum=with_checksum)

    def test_open_refuses_a_version_id_on_a_store_without_versioning(
        self, object_store: ObjectStore
    ) -> None:
        listed = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        unknown = replace(listed, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectGenerationChanged):
            object_store.open(unknown).read_range(0, 4)

    def test_head_reports_the_etag_and_not_the_sequencer_as_the_expected_generation(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)
        stale = ObjectVersion(OCTOBER_2026_KEY, len(CONTENT), STALE_ETAG, SEQUENCER)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.head(stale)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{STALE_ETAG}"
        )

    def test_versioned_list_objects_reports_etag_generations_even_for_checksummed_objects(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)

        (version,) = versioned_object_store.list_objects(INVENTORY)

        assert version.version_id is None
        assert version.checksum is None
        assert version.generation == f"e:{version.etag}"

    def test_versioned_list_objects_reports_an_overwritten_object_once_with_its_latest_content(
        self, versioned_object_store: ObjectStore
    ) -> None:
        first = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        (latest,) = versioned_object_store.list_objects(INVENTORY)

        assert latest.key == OCTOBER_2026_KEY
        assert latest.size == len(LONGER_CONTENT)
        assert latest.etag != first.etag

    def test_versioned_list_objects_stops_listing_a_deleted_object(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_all(versioned_object_store, [OCTOBER_2026_KEY, JANUARY_2025_KEY])
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        listed = listed_object_uris(versioned_object_store, INVENTORY)

        assert listed == uris([JANUARY_2025_KEY])

    def test_versioned_list_objects_lists_a_deleted_object_again_once_it_is_rewritten(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        (listed,) = versioned_object_store.list_objects(INVENTORY)

        assert listed.key == OCTOBER_2026_KEY
        assert listed.size == len(LONGER_CONTENT)

    def test_versioned_head_describes_the_listed_version_with_its_version_id(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)

        described = versioned_object_store.head(listed)

        assert described.key == OCTOBER_2026_KEY
        assert described.size == len(CONTENT)
        assert described.etag == listed.etag
        assert described.checksum is None
        assert described.version_id is not None
        assert described.version_id.strip()
        assert described.generation == f"v:{described.version_id}"

    def test_versioned_head_keeps_the_version_id_generation_when_the_checksum_is_asked(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        listed = listed_version(versioned_object_store, OCTOBER_2026_KEY)

        described = versioned_object_store.head(listed, with_checksum=True)

        assert described.checksum == full_object_checksum_of(CONTENT)
        assert described.version_id is not None
        assert described.generation == f"v:{described.version_id}"

    def test_versioned_head_does_not_report_the_checksum_unless_asked(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        listed = listed_version(versioned_object_store, OCTOBER_2026_KEY)

        described = versioned_object_store.head(listed)

        assert described.checksum is None

    def test_versioned_head_keeps_the_sequencer_of_the_version_it_was_given(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)

        described = versioned_object_store.head(replace(pinned, sequencer=SEQUENCER))

        assert described.sequencer == SEQUENCER
        assert described.version_id == pinned.version_id

    def test_versioned_list_objects_reports_the_last_modified_of_the_current_version(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)

        listed = listed_version(versioned_object_store, OCTOBER_2026_KEY)

        assert is_whole_second_utc(last_modified_of(listed))
        assert last_modified_of(listed) == last_modified_of(pinned)

    def test_versioned_head_pinned_to_a_version_id_keeps_the_last_modified_of_that_version_after_an_overwrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        first = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.let_a_second_pass()
        second = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )

        described = versioned_object_store.head(first)

        assert last_modified_of(second) > last_modified_of(first)
        assert last_modified_of(described) == last_modified_of(first)

    def test_versioned_open_pinned_to_a_version_id_reports_the_last_modified_of_that_version_after_the_first_read(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)
        source = versioned_object_store.open(pinned)

        source.read_range(0, 4)

        assert source.last_modified == last_modified_of(pinned)

    def test_versioned_writes_of_identical_content_get_distinct_version_ids(
        self, versioned_object_store: ObjectStore
    ) -> None:
        first = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        second = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)

        assert second.version_id != first.version_id

    def test_versioned_open_pinned_to_a_version_id_reads_the_original_bytes_after_an_overwrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        source = versioned_object_store.open(pinned)

        assert source.read_range(0, len(CONTENT)) == CONTENT
        assert source.size == len(CONTENT)
        assert source.etag == pinned.etag

    def test_versioned_open_pinned_to_a_version_id_reads_the_original_bytes_after_a_deletion(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        source = versioned_object_store.open(pinned)

        assert source.read_range(0, len(CONTENT)) == CONTENT
        assert source.size == len(CONTENT)
        assert source.etag == pinned.etag

    def test_versioned_source_opened_before_an_overwrite_keeps_reading_the_original_bytes(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        source = versioned_object_store.open(pinned)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        data = source.read_range(2, 3)

        assert data == b"234"

    def test_versioned_source_opened_before_a_deletion_keeps_reading_the_original_bytes(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        source = versioned_object_store.open(pinned)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        data = source.read_range(2, 3)

        assert data == b"234"

    def test_versioned_every_pinned_version_reads_its_own_content(
        self, versioned_object_store: ObjectStore
    ) -> None:
        first = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        second = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )

        first_data = versioned_object_store.open(first).read_range(0, len(CONTENT))
        second_data = versioned_object_store.open(second).read_range(
            0, len(REWRITTEN_CONTENT)
        )

        assert first_data == CONTENT
        assert second_data == REWRITTEN_CONTENT

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_pinned_to_a_version_id_describes_the_original_after_an_overwrite(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        described = versioned_object_store.head(pinned, with_checksum=with_checksum)

        assert described.version_id == pinned.version_id
        assert described.size == len(CONTENT)
        assert described.etag == pinned.etag

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_pinned_to_a_version_id_describes_the_original_after_a_deletion(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        described = versioned_object_store.head(pinned, with_checksum=with_checksum)

        assert described.version_id == pinned.version_id
        assert described.size == len(CONTENT)
        assert described.etag == pinned.etag

    def test_versioned_head_pinned_to_a_version_id_reports_the_original_checksum_after_an_overwrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = versioned_object_store.head(
            listed_version(versioned_object_store, OCTOBER_2026_KEY)
        )
        self.put_object_with_sha256(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )

        described = versioned_object_store.head(pinned, with_checksum=True)

        assert described.checksum == full_object_checksum_of(CONTENT)

    def test_versioned_head_pinned_to_a_version_id_reports_the_stored_etag_whatever_etag_it_was_given(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        claimed = replace(pinned, etag=STALE_ETAG)

        described = versioned_object_store.head(claimed)

        assert described.version_id == pinned.version_id
        assert described.etag == pinned.etag

    def test_versioned_open_pinned_to_a_version_id_reads_the_bytes_whatever_etag_it_was_given(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        claimed = replace(pinned, etag=STALE_ETAG)

        data = versioned_object_store.open(claimed).read_range(0, len(CONTENT))

        assert data == CONTENT

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_reports_a_removal_for_an_unknown_version_id(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        unknown = replace(pinned, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(unknown, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == unknown.generation

    def test_versioned_open_reports_a_removal_for_an_unknown_version_id(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        unknown = replace(pinned, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(unknown).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == unknown.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(pinned, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == pinned.generation

    def test_versioned_open_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(pinned).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == pinned.generation

    def test_versioned_permanently_deleting_a_version_keeps_the_other_versions_readable(
        self, versioned_object_store: ObjectStore
    ) -> None:
        first = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        second = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, first)

        data = versioned_object_store.open(second).read_range(0, len(REWRITTEN_CONTENT))

        assert data == REWRITTEN_CONTENT

    def test_versioned_list_objects_reports_the_previous_version_once_the_current_one_is_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        previous = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        current = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, current)

        (listed,) = versioned_object_store.list_objects(INVENTORY)

        assert listed.key == OCTOBER_2026_KEY
        assert listed.etag == previous.etag
        assert listed.size == len(CONTENT)

    def test_versioned_list_objects_keeps_the_current_version_once_an_older_one_is_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        older = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        current = self.store_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, older)

        (listed,) = versioned_object_store.list_objects(INVENTORY)

        assert listed.etag == current.etag

    def test_versioned_list_objects_stops_listing_an_object_once_its_only_version_is_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)

        listed = listed_object_uris(versioned_object_store, INVENTORY)

        assert listed == []

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_of_a_vanished_version_id_reports_the_version_id_generation(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = versioned_object_store.head(
            listed_version(versioned_object_store, OCTOBER_2026_KEY),
            with_checksum=True,
        )
        vanished = replace(pinned, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(vanished, with_checksum=with_checksum)

        assert raised.value.expected_generation == (
            f"{VERSION_ID_GENERATION_PREFIX}{UNKNOWN_VERSION_ID}"
        )

    def test_versioned_open_of_a_vanished_version_id_reports_the_version_id_generation(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = versioned_object_store.head(
            listed_version(versioned_object_store, OCTOBER_2026_KEY),
            with_checksum=True,
        )
        vanished = replace(pinned, version_id=UNKNOWN_VERSION_ID)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(vanished).read_range(0, 4)

        assert raised.value.expected_generation == (
            f"{VERSION_ID_GENERATION_PREFIX}{UNKNOWN_VERSION_ID}"
        )

    def test_open_of_a_checksum_pinned_version_reports_the_checksum_generation_after_an_overwrite(
        self, object_store: ObjectStore
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = object_store.head(
            listed_version(object_store, OCTOBER_2026_KEY), with_checksum=True
        )
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(pinned).read_range(0, 4)

        assert raised.value.expected_generation == (
            f"s:sha256:{full_object_checksum_of(CONTENT).sha256}"
        )

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_of_a_checksum_pinned_version_reports_the_checksum_generation_after_a_deletion(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        self.put_object_with_sha256(object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = object_store.head(
            listed_version(object_store, OCTOBER_2026_KEY), with_checksum=True
        )
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.head(pinned, with_checksum=with_checksum)

        assert raised.value.expected_generation == (
            f"s:sha256:{full_object_checksum_of(CONTENT).sha256}"
        )

    def test_open_of_an_etag_pinned_version_reports_the_etag_generation_after_an_overwrite(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(version).read_range(0, 4)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{version.etag}"
        )

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_of_an_etag_pinned_version_reports_the_etag_generation_after_a_deletion(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            object_store.head(version, with_checksum=with_checksum)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{version.etag}"
        )

    def test_versioned_open_of_an_etag_pinned_version_reports_the_etag_generation_after_an_overwrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        version = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            versioned_object_store.open(version).read_range(0, 4)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{version.etag}"
        )

    def test_versioned_head_of_the_version_id_of_another_object_reports_the_crossed_version_id_generation(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        other_pinned = self.store_pinned_object(
            versioned_object_store, NOVEMBER_2026_KEY
        )
        crossed = replace(other_pinned, version_id=pinned.version_id)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(crossed)

        assert raised.value.key == NOVEMBER_2026_KEY.key
        assert raised.value.expected_generation == (
            f"{VERSION_ID_GENERATION_PREFIX}{pinned.version_id}"
        )

    def test_versioned_head_reports_a_removal_for_the_version_id_of_another_object(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        other_pinned = self.store_pinned_object(
            versioned_object_store, NOVEMBER_2026_KEY
        )
        crossed = replace(other_pinned, version_id=pinned.version_id)

        with pytest.raises(ObjectRemoved):
            versioned_object_store.head(crossed)

    def test_versioned_open_reports_a_removal_for_the_version_id_of_another_object(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        other_pinned = self.store_pinned_object(
            versioned_object_store, NOVEMBER_2026_KEY
        )
        crossed = replace(other_pinned, version_id=pinned.version_id)

        with pytest.raises(ObjectRemoved):
            versioned_object_store.open(crossed).read_range(0, 4)

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_by_etag_only_reports_a_generation_change_after_an_overwrite(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            versioned_object_store.head(listed, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_by_etag_only_reports_a_removal_after_a_deletion(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(listed, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed.generation

    def test_versioned_open_by_etag_only_reports_a_generation_change_after_an_overwrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            versioned_object_store.open(listed).read_range(0, 4)

        assert raised.value.expected_generation == listed.generation

    def test_versioned_open_by_etag_only_reports_a_removal_after_a_deletion(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(listed).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed.generation

    def test_open_reports_a_generation_change_when_the_object_was_deleted_and_rewritten_with_other_content(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.open(version).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_generation_change_when_the_object_was_deleted_and_rewritten_with_other_content(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)
        self.put_object(object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            object_store.head(version, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == version.generation

    def test_open_reads_an_etag_pinned_version_when_the_object_was_deleted_and_rewritten_identically(
        self, object_store: ObjectStore
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)

        data = object_store.open(version).read_range(0, len(CONTENT))

        assert data == CONTENT

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_describes_an_etag_pinned_version_when_the_object_was_deleted_and_rewritten_identically(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        version = self.store_object(object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(object_store, OCTOBER_2026_KEY)
        self.put_object(object_store, OCTOBER_2026_KEY, CONTENT)

        described = object_store.head(version, with_checksum=with_checksum)

        assert described.etag == version.etag
        assert described.size == len(CONTENT)

    def test_versioned_open_by_etag_only_reports_a_generation_change_after_a_deletion_and_a_rewrite_with_other_content(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as raised:
            versioned_object_store.open(listed).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed.generation

    def test_versioned_open_by_etag_only_reads_after_a_deletion_and_an_identical_rewrite(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)

        data = versioned_object_store.open(listed).read_range(0, len(CONTENT))

        assert data == CONTENT

    def test_versioned_open_by_etag_only_reports_a_generation_change_once_the_current_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        current = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, current)
        listed_by_etag = replace(current, version_id=None)

        with pytest.raises(ObjectGenerationChanged) as raised:
            versioned_object_store.open(listed_by_etag).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed_by_etag.generation

    def test_versioned_list_objects_keeps_hiding_a_deleted_object_once_its_pinned_version_is_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)

        listed = listed_object_uris(versioned_object_store, INVENTORY)

        assert listed == []

    def test_versioned_list_objects_hides_an_object_whose_delete_marker_is_exposed_by_permanently_deleting_the_newer_version(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        rewritten = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, rewritten)

        listed = listed_object_uris(versioned_object_store, INVENTORY)

        assert listed == []

    def test_versioned_list_prefixes_stops_listing_a_prefix_once_its_only_version_is_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        pinned = self.store_pinned_object(
            versioned_object_store, JANUARY_2025_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, pinned)

        listed = listed_prefix_uris(versioned_object_store, INVENTORY)

        assert listed == uris([YEAR_2026])

    def test_versioned_list_objects_lists_a_deleted_and_rewritten_object_in_key_order(
        self, versioned_object_store: ObjectStore
    ) -> None:
        self.put_all(versioned_object_store, [OCTOBER_2026_KEY, JANUARY_2025_KEY])
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, LONGER_CONTENT)

        listed = listed_object_uris(versioned_object_store, INVENTORY)

        assert listed == uris([JANUARY_2025_KEY, OCTOBER_2026_KEY])

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(pinned, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == pinned.generation

    def test_versioned_open_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)
        self.put_object(versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(pinned).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == pinned.generation

    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)
        by_etag_only = replace(pinned, version_id=None)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.head(by_etag_only, with_checksum=with_checksum)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == by_etag_only.generation

    def test_versioned_open_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        pinned = self.store_pinned_object(versioned_object_store, OCTOBER_2026_KEY)
        self.delete_pinned_version(versioned_object_store, pinned)
        by_etag_only = replace(pinned, version_id=None)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(by_etag_only).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == by_etag_only.generation

    def test_versioned_open_by_etag_only_reports_a_removal_when_a_delete_marker_is_exposed_by_permanently_deleting_the_newer_version(
        self, versioned_object_store: ObjectStore
    ) -> None:
        listed = self.store_object(versioned_object_store, OCTOBER_2026_KEY, CONTENT)
        self.delete_object(versioned_object_store, OCTOBER_2026_KEY)
        rewritten = self.store_pinned_object(
            versioned_object_store, OCTOBER_2026_KEY, REWRITTEN_CONTENT
        )
        self.delete_pinned_version(versioned_object_store, rewritten)

        with pytest.raises(ObjectRemoved) as raised:
            versioned_object_store.open(listed).read_range(0, 4)

        assert raised.value.key == OCTOBER_2026_KEY.key
        assert raised.value.expected_generation == listed.generation


class RemovalHeldObjectStoreContract(ObjectStoreContract):
    @OBJECT_REMOVED_HELD_XFAIL
    def test_open_reports_no_last_modified_after_a_read_of_a_deleted_object(
        self, object_store: ObjectStore
    ) -> None:
        super().test_open_reports_no_last_modified_after_a_read_of_a_deleted_object(
            object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_open_reports_a_removal_when_the_object_was_deleted(
        self, object_store: ObjectStore
    ) -> None:
        super().test_open_reports_a_removal_when_the_object_was_deleted(object_store)

    @OBJECT_REMOVED_HELD_XFAIL
    def test_a_source_opened_before_a_deletion_reports_a_removal_when_read_afterwards(
        self, object_store: ObjectStore
    ) -> None:
        super().test_a_source_opened_before_a_deletion_reports_a_removal_when_read_afterwards(
            object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_open_reports_a_removal_of_an_object_that_was_never_stored(
        self, object_store: ObjectStore
    ) -> None:
        super().test_open_reports_a_removal_of_an_object_that_was_never_stored(
            object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_removal_when_the_object_was_deleted(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_head_reports_a_removal_when_the_object_was_deleted(
            object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_reports_a_removal_of_an_object_that_was_never_stored(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_head_reports_a_removal_of_an_object_that_was_never_stored(
            object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_of_a_checksum_pinned_version_reports_the_checksum_generation_after_a_deletion(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_head_of_a_checksum_pinned_version_reports_the_checksum_generation_after_a_deletion(
            object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_head_of_an_etag_pinned_version_reports_the_etag_generation_after_a_deletion(
        self, object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_head_of_an_etag_pinned_version_reports_the_etag_generation_after_a_deletion(
            object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_reports_a_removal_for_an_unknown_version_id(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_reports_a_removal_for_an_unknown_version_id(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_reports_a_removal_for_an_unknown_version_id(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_reports_a_removal_for_an_unknown_version_id(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_reports_a_removal_when_the_pinned_version_was_permanently_deleted(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_of_a_vanished_version_id_reports_the_version_id_generation(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_of_a_vanished_version_id_reports_the_version_id_generation(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_of_a_vanished_version_id_reports_the_version_id_generation(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_of_a_vanished_version_id_reports_the_version_id_generation(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_head_of_the_version_id_of_another_object_reports_the_crossed_version_id_generation(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_head_of_the_version_id_of_another_object_reports_the_crossed_version_id_generation(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_head_reports_a_removal_for_the_version_id_of_another_object(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_head_reports_a_removal_for_the_version_id_of_another_object(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_reports_a_removal_for_the_version_id_of_another_object(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_reports_a_removal_for_the_version_id_of_another_object(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_by_etag_only_reports_a_removal_after_a_deletion(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_by_etag_only_reports_a_removal_after_a_deletion(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_by_etag_only_reports_a_removal_after_a_deletion(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_by_etag_only_reports_a_removal_after_a_deletion(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_keeps_reporting_a_removal_for_a_permanently_deleted_version_once_the_object_is_rewritten(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    @pytest.mark.parametrize("with_checksum", CHECKSUM_REQUESTS)
    def test_versioned_head_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore, with_checksum: bool
    ) -> None:
        super().test_versioned_head_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
            versioned_object_store, with_checksum
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_by_etag_only_reports_a_removal_once_the_only_version_was_permanently_deleted(
            versioned_object_store
        )

    @OBJECT_REMOVED_HELD_XFAIL
    def test_versioned_open_by_etag_only_reports_a_removal_when_a_delete_marker_is_exposed_by_permanently_deleting_the_newer_version(
        self, versioned_object_store: ObjectStore
    ) -> None:
        super().test_versioned_open_by_etag_only_reports_a_removal_when_a_delete_marker_is_exposed_by_permanently_deleting_the_newer_version(
            versioned_object_store
        )
