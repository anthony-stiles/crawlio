import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import count
from threading import Event

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.object_store import (
    UNCLOCKED_LAST_MODIFIED,
    InMemoryObjectStore,
    StoredObject,
    StoredObjectSource,
    sha256_checksum_of,
)
from crawlio.domain.identity import (
    ETAG_GENERATION_PREFIX,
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
from hypothesis import given
from hypothesis import strategies as st

from ...contracts.object_store_contract import (
    CONTENT,
    DIRECT_KEY,
    INVENTORY,
    JANUARY_2025_KEY,
    LONGER_CONTENT,
    NOVEMBER_2026_KEY,
    OCTOBER_2026_IN_OTHER_BUCKET_KEY,
    OCTOBER_2026_KEY,
    REWRITTEN_CONTENT,
    SEQUENCER,
    UNKNOWN_VERSION_ID,
    YEAR_2025,
    YEAR_2026,
    ObjectStoreContract,
    full_object_checksum_of,
    is_whole_second_utc,
)

EMPTY_CONTENT_ETAG = "d41d8cd98f00b204e9800998ecf8427e"
HELLO_CONTENT = b"hello"
HELLO_CONTENT_ETAG = "5d41402abc4b2a76b9719d911017c592"
HELLO_SHA256 = "LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ="
MISSING_KEY = ObjectKey("example-lake", "lake/inventory/year=2024/part-0.parquet")
STORE_MODES = [
    pytest.param(False, id="unversioned"),
    pytest.param(True, id="versioned"),
]
CHECKSUM = full_object_checksum_of(CONTENT)
OTHER_CHECKSUM = full_object_checksum_of(REWRITTEN_CONTENT)
COMPOSITE_CHECKSUM = ObjectChecksum(f"{CHECKSUM.sha256}-2", ChecksumType.COMPOSITE)
OVERSTATED_SIZE = len(CONTENT) + 5
UNDERSTATED_SIZE = 4
CLAIMED_SIZES = [
    pytest.param(OVERSTATED_SIZE, id="overstated"),
    pytest.param(UNDERSTATED_SIZE, id="understated"),
]
START = datetime(2026, 3, 14, 9, 26, 53, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_SECOND = timedelta(seconds=1)
HALF_A_SECOND = timedelta(milliseconds=500)
ONE_HOUR = timedelta(hours=1)
FIVE_HOURS_EAST = timezone(timedelta(hours=5))
PAUSE_LIMIT_SECONDS = 10.0
CONTENDER_GRACE_SECONDS = 0.2
MICROSECONDS_WITHIN_A_SECOND = [
    pytest.param(0, id="on-the-second"),
    pytest.param(1, id="one-microsecond-in"),
    pytest.param(500_000, id="half-way"),
    pytest.param(999_999, id="one-microsecond-before-the-next-second"),
]
CLOCK_MOMENTS = st.datetimes(
    min_value=datetime(1971, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.integers(min_value=-23 * 60, max_value=23 * 60).map(
        lambda minutes: timezone(timedelta(minutes=minutes))
    ),
)


def memory_store(object_store: ObjectStore) -> InMemoryObjectStore:
    assert isinstance(object_store, InMemoryObjectStore)

    return object_store


def delete_pinned_version(store: InMemoryObjectStore, pinned: ObjectVersion) -> None:
    assert pinned.version_id is not None
    store.delete_version(pinned.key, pinned.version_id)


def only_listed(store: InMemoryObjectStore) -> ObjectVersion:
    (listed,) = store.list_objects(INVENTORY)

    return listed


class Checkpoint:
    def __init__(self) -> None:
        self._reached = Event()
        self._resumed = Event()

    def pause(self) -> None:
        self._reached.set()
        self._resumed.wait(PAUSE_LIMIT_SECONDS)

    def wait_until_reached(self) -> None:
        assert self._reached.wait(PAUSE_LIMIT_SECONDS)

    def resume(self) -> None:
        self._resumed.set()


class StoredObjectDatedAfterPause(StoredObject):
    _checkpoint: Checkpoint
    _dated_at: datetime

    def __init__(self, stored: StoredObject, checkpoint: Checkpoint) -> None:
        object.__setattr__(self, "_checkpoint", checkpoint)
        StoredObject.__init__(
            self,
            stored.key,
            stored.data,
            stored.version_id,
            stored.checksum,
            stored.last_modified,
        )

    @property
    def last_modified(self) -> datetime:
        self._checkpoint.pause()

        return self._dated_at

    @last_modified.setter
    def last_modified(self, moment: datetime) -> None:
        object.__setattr__(self, "_dated_at", moment)


class LookupRewrittenAfterTheFirstCall:
    def __init__(self, first: StoredObject, rewritten: StoredObject) -> None:
        self._first = first
        self._rewritten = rewritten
        self._calls = count()

    def __call__(self, _version: ObjectVersion) -> StoredObject:
        if next(self._calls) == 0:
            return self._first

        return self._rewritten


def stored_at(moment: datetime) -> StoredObject:
    return StoredObject(OCTOBER_2026_KEY, CONTENT, None, None, moment)


def read_then_report_last_modified(source: StoredObjectSource) -> datetime | None:
    source.read_range(0, 4)

    return source.last_modified


class TestInMemoryObjectStore(ObjectStoreContract):
    def setup_method(self) -> None:
        self.clock = ManualClock(START)

    @pytest.fixture
    def object_store(self) -> ObjectStore:
        return InMemoryObjectStore(clock=self.clock)

    @pytest.fixture
    def versioned_object_store(self) -> ObjectStore:
        return InMemoryObjectStore(versioned=True, clock=self.clock)

    def let_a_second_pass(self) -> None:
        self.clock.advance(ONE_SECOND)

    def put_object(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        memory_store(object_store).put(key, data)

    def put_object_with_sha256(
        self, object_store: ObjectStore, key: ObjectKey, data: bytes
    ) -> None:
        memory_store(object_store).put(key, data, checksum=sha256_checksum_of(data))

    def delete_object(self, object_store: ObjectStore, key: ObjectKey) -> None:
        memory_store(object_store).delete(key)

    def delete_object_version(
        self, object_store: ObjectStore, key: ObjectKey, version_id: str
    ) -> None:
        memory_store(object_store).delete_version(key, version_id)


class TestInMemoryObjectStorePut:
    def setup_method(self) -> None:
        self.store = InMemoryObjectStore()

    def test_returns_the_version_it_stored(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.key == OCTOBER_2026_KEY
        assert version.size == len(CONTENT)
        assert version.sequencer is None

    def test_returns_the_version_that_listing_reports_later(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)

        assert list(self.store.list_objects(INVENTORY)) == [version]

    def test_returns_the_latest_version_after_an_overwrite(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)

        latest = self.store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        assert list(self.store.list_objects(INVENTORY)) == [latest]

    @pytest.mark.parametrize(
        ("content", "expected_etag"),
        [(b"", EMPTY_CONTENT_ETAG), (HELLO_CONTENT, HELLO_CONTENT_ETAG)],
    )
    def test_uses_the_hex_md5_of_the_content_as_the_etag(
        self, content: bytes, expected_etag: str
    ) -> None:
        version = self.store.put(OCTOBER_2026_KEY, content)

        assert version.etag == expected_etag

    def test_gives_equal_content_at_different_keys_the_same_etag(self) -> None:
        first = self.store.put(OCTOBER_2026_KEY, CONTENT)
        second = self.store.put(NOVEMBER_2026_KEY, CONTENT)

        assert first.etag == second.etag

    @given(st.binary(min_size=1, max_size=256))
    def test_stored_bytes_read_back_unchanged(self, content: bytes) -> None:
        store = InMemoryObjectStore()
        version = store.put(OCTOBER_2026_KEY, content)

        data = store.open(version).read_range(0, len(content))

        assert data == content


class TestInMemoryObjectStoreDelete:
    def setup_method(self) -> None:
        self.store = InMemoryObjectStore()

    def test_removes_only_the_given_key(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)
        remaining = self.store.put(JANUARY_2025_KEY, CONTENT)

        self.store.delete(OCTOBER_2026_KEY)

        assert list(self.store.list_objects(INVENTORY)) == [remaining]

    def test_removes_the_key_of_its_own_bucket_only(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)
        remaining = self.store.put(OCTOBER_2026_IN_OTHER_BUCKET_KEY, CONTENT)

        self.store.delete(OCTOBER_2026_KEY)

        other_location = S3Location(remaining.key.bucket, INVENTORY.prefix)
        assert list(self.store.list_objects(INVENTORY)) == []
        assert list(self.store.list_objects(other_location)) == [remaining]

    def test_of_a_missing_key_changes_nothing(self) -> None:
        stored = self.store.put(OCTOBER_2026_KEY, CONTENT)

        self.store.delete(MISSING_KEY)

        assert list(self.store.list_objects(INVENTORY)) == [stored]

    def test_of_a_missing_key_in_an_empty_store_is_a_no_op(self) -> None:
        self.store.delete(MISSING_KEY)

        assert list(self.store.list_objects(INVENTORY)) == []

    def test_of_a_key_that_was_already_deleted_is_a_no_op(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.delete(OCTOBER_2026_KEY)

        self.store.delete(OCTOBER_2026_KEY)

        assert list(self.store.list_objects(INVENTORY)) == []

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_of_a_missing_key_does_not_hide_a_later_write(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.delete(OCTOBER_2026_KEY)

        written = store.put(OCTOBER_2026_KEY, CONTENT)

        (listed,) = store.list_objects(INVENTORY)
        assert listed.etag == written.etag
        assert list(store.list_prefixes(INVENTORY)) == [YEAR_2026]

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_of_a_missing_key_lists_no_prefix(self, is_versioned: bool) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)

        store.delete(OCTOBER_2026_KEY)

        assert list(store.list_prefixes(INVENTORY)) == []
        assert list(store.list_objects(INVENTORY)) == []


class TestInMemoryObjectStoreDeleteVersion:
    def test_of_an_unknown_version_changes_nothing(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        listed = list(store.list_objects(INVENTORY))

        store.delete_version(OCTOBER_2026_KEY, UNKNOWN_VERSION_ID)

        assert list(store.list_objects(INVENTORY)) == listed
        assert store.open(stored).read_range(0, len(CONTENT)) == CONTENT

    def test_of_the_version_id_of_another_key_changes_nothing(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        first = store.put(OCTOBER_2026_KEY, CONTENT)
        second = store.put(NOVEMBER_2026_KEY, REWRITTEN_CONTENT)
        assert second.version_id is not None

        store.delete_version(OCTOBER_2026_KEY, second.version_id)

        assert store.open(first).read_range(0, len(CONTENT)) == CONTENT
        assert (
            store.open(second).read_range(0, len(REWRITTEN_CONTENT))
            == REWRITTEN_CONTENT
        )

    def test_of_a_version_that_was_already_deleted_changes_nothing(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        deleted = store.put(OCTOBER_2026_KEY, CONTENT)
        kept = store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)
        delete_pinned_version(store, deleted)

        delete_pinned_version(store, deleted)

        (listed,) = store.list_objects(INVENTORY)
        assert listed.etag == kept.etag

    def test_never_issues_a_deleted_version_id_again(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        deleted = store.put(OCTOBER_2026_KEY, CONTENT)
        delete_pinned_version(store, deleted)

        rewritten = store.put(OCTOBER_2026_KEY, CONTENT)

        assert rewritten.version_id != deleted.version_id
        with pytest.raises(ObjectRemoved):
            store.open(deleted).read_range(0, 4)

    def test_of_the_only_version_leaves_the_key_writable(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        deleted = store.put(OCTOBER_2026_KEY, CONTENT)
        delete_pinned_version(store, deleted)

        written = store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        (listed,) = store.list_objects(INVENTORY)
        assert listed.etag == written.etag
        assert store.open(written).read_range(0, 4) == REWRITTEN_CONTENT[:4]

    def test_on_an_unversioned_store_changes_nothing(self) -> None:
        store = InMemoryObjectStore()
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        listed = list(store.list_objects(INVENTORY))

        store.delete_version(OCTOBER_2026_KEY, UNKNOWN_VERSION_ID)

        assert list(store.list_objects(INVENTORY)) == listed
        assert store.open(stored).read_range(0, len(CONTENT)) == CONTENT


class TestInMemoryObjectStoreOrdering:
    def setup_method(self) -> None:
        self.store = InMemoryObjectStore()

    def test_lists_objects_sorted_by_key(self) -> None:
        keys = (OCTOBER_2026_KEY, DIRECT_KEY, JANUARY_2025_KEY, NOVEMBER_2026_KEY)
        for key in keys:
            self.store.put(key, CONTENT)

        listed = [version.key.key for version in self.store.list_objects(INVENTORY)]

        assert listed == sorted(key.key for key in keys)

    def test_lists_prefixes_sorted(self) -> None:
        for key in (OCTOBER_2026_KEY, JANUARY_2025_KEY):
            self.store.put(key, CONTENT)

        listed = list(self.store.list_prefixes(INVENTORY))

        assert listed == [YEAR_2025, YEAR_2026]


class TestInMemoryObjectStoreIsolation:
    def test_stores_do_not_share_their_objects(self) -> None:
        writer = InMemoryObjectStore()
        reader = InMemoryObjectStore()

        writer.put(OCTOBER_2026_KEY, CONTENT)

        assert list(reader.list_objects(INVENTORY)) == []


class TestInMemoryObjectStoreWithoutVersioning:
    def setup_method(self) -> None:
        self.store = InMemoryObjectStore()

    def test_put_returns_a_version_without_a_version_id(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.version_id is None
        assert version.generation == f"e:{version.etag}"

    def test_an_overwritten_object_cannot_be_read_by_its_earlier_etag(self) -> None:
        first = self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            self.store.open(first).read_range(0, 4)


class TestInMemoryObjectStoreVersionIds:
    def setup_method(self) -> None:
        self.store = InMemoryObjectStore(versioned=True)

    def test_put_returns_a_version_with_a_version_id(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.version_id is not None
        assert version.version_id.strip()
        assert version.generation == f"v:{version.version_id}"

    def test_put_describes_the_stored_object(self) -> None:
        unversioned = InMemoryObjectStore().put(OCTOBER_2026_KEY, CONTENT)

        version = self.store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.key == OCTOBER_2026_KEY
        assert version.size == len(CONTENT)
        assert version.etag == unversioned.etag
        assert version.sequencer is None

    def test_every_write_of_a_key_gets_a_distinct_version_id(self) -> None:
        first = self.store.put(OCTOBER_2026_KEY, CONTENT)
        second = self.store.put(OCTOBER_2026_KEY, CONTENT)
        third = self.store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        version_ids = {first.version_id, second.version_id, third.version_id}

        assert len(version_ids) == 3

    def test_writes_of_different_keys_get_distinct_version_ids(self) -> None:
        first = self.store.put(OCTOBER_2026_KEY, CONTENT)
        second = self.store.put(NOVEMBER_2026_KEY, CONTENT)

        assert first.version_id != second.version_id

    def test_the_version_returned_by_put_is_pinned_to_what_was_written(self) -> None:
        first = self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        source = self.store.open(first)
        described = self.store.head(first)

        assert source.read_range(0, len(CONTENT)) == CONTENT
        assert described.version_id == first.version_id
        assert described.size == len(CONTENT)

    def test_the_version_returned_by_put_stays_readable_after_a_deletion(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.delete(OCTOBER_2026_KEY)

        data = self.store.open(version).read_range(0, len(CONTENT))

        assert data == CONTENT

    def test_a_deletion_hides_the_object_prefix_from_listings(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)

        self.store.delete(OCTOBER_2026_KEY)

        assert list(self.store.list_prefixes(INVENTORY)) == []

    def test_a_rewrite_after_a_deletion_lists_the_object_prefix_again(self) -> None:
        self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.delete(OCTOBER_2026_KEY)

        self.store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        assert list(self.store.list_prefixes(INVENTORY)) == [YEAR_2026]

    def test_deleting_a_missing_key_changes_nothing(self) -> None:
        stored = self.store.put(OCTOBER_2026_KEY, CONTENT)

        self.store.delete(MISSING_KEY)

        listed_keys = [version.key for version in self.store.list_objects(INVENTORY)]
        assert listed_keys == [stored.key]

    def test_deleting_a_key_twice_keeps_its_earlier_versions_readable(self) -> None:
        version = self.store.put(OCTOBER_2026_KEY, CONTENT)
        self.store.delete(OCTOBER_2026_KEY)

        self.store.delete(OCTOBER_2026_KEY)

        assert self.store.open(version).read_range(0, 4) == b"0123"


class TestInMemoryObjectStoreNullVersionId:
    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_a_null_version_id_pins_nothing(self, is_versioned: bool) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        unpinned = ObjectVersion(
            OCTOBER_2026_KEY, len(CONTENT), stored.etag, version_id="null"
        )

        described = store.head(unpinned)

        assert described.etag == stored.etag
        assert described.size == len(CONTENT)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_a_null_version_id_is_fenced_by_the_etag_after_an_overwrite(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        unpinned = ObjectVersion(
            OCTOBER_2026_KEY, len(CONTENT), stored.etag, version_id="null"
        )
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            store.head(unpinned)

        with pytest.raises(ObjectGenerationChanged):
            store.open(unpinned).read_range(0, 4)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_a_null_version_id_reports_the_etag_generation_and_not_a_version_id(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        unpinned = ObjectVersion(
            OCTOBER_2026_KEY, len(CONTENT), stored.etag, version_id="null"
        )
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged) as head_raised:
            store.head(unpinned)
        with pytest.raises(ObjectGenerationChanged) as open_raised:
            store.open(unpinned).read_range(0, 4)

        expected = f"{ETAG_GENERATION_PREFIX}{stored.etag}"
        assert head_raised.value.expected_generation == expected
        assert open_raised.value.expected_generation == expected


class TestInMemoryObjectStoreIdenticalRewrite:
    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_rewriting_identical_content_keeps_the_etag(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        first = store.put(OCTOBER_2026_KEY, CONTENT)

        second = store.put(OCTOBER_2026_KEY, CONTENT)

        assert second.etag == first.etag

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_a_source_keeps_reading_after_identical_content_is_rewritten(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.put(OCTOBER_2026_KEY, CONTENT)

        data = source.read_range(2, 3)

        assert data == b"234"

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_head_describes_an_object_after_identical_content_is_rewritten(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        store.put(OCTOBER_2026_KEY, CONTENT)

        described = store.head(listed)

        assert described.etag == listed.etag
        assert described.size == len(CONTENT)


class TestInMemoryObjectStorePinnedSize:
    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize(
        ("offset", "length"),
        [
            (0, len(CONTENT) + 1),
            (len(CONTENT) - 1, 2),
            (len(CONTENT), 1),
            (OVERSTATED_SIZE - 1, 1),
        ],
    )
    def test_a_version_claiming_a_larger_size_cannot_read_past_the_stored_end(
        self, is_versioned: bool, offset: int, length: int
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        overstated = replace(stored, size=OVERSTATED_SIZE)

        with pytest.raises(InvalidByteRange):
            store.open(overstated).read_range(offset, length)

    def test_a_pinned_version_claiming_the_size_of_a_later_write_cannot_read_the_later_bytes(
        self,
    ) -> None:
        store = InMemoryObjectStore(versioned=True)
        first = store.put(OCTOBER_2026_KEY, CONTENT)
        later = store.put(OCTOBER_2026_KEY, LONGER_CONTENT)
        overstated = replace(first, size=later.size)
        source = store.open(overstated)

        with pytest.raises(InvalidByteRange):
            source.read_range(len(CONTENT), 1)

        assert source.read_range(0, len(CONTENT)) == CONTENT

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize(
        ("offset", "length"),
        [(0, len(CONTENT)), (UNDERSTATED_SIZE, 3), (len(CONTENT) - 1, 1)],
    )
    def test_a_version_claiming_a_smaller_size_still_reads_within_the_stored_size(
        self, is_versioned: bool, offset: int, length: int
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)
        understated = replace(stored, size=UNDERSTATED_SIZE)

        data = store.open(understated).read_range(offset, length)

        assert data == CONTENT[offset : offset + length]

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize("claimed_size", CLAIMED_SIZES)
    def test_the_source_reports_the_stored_size_whatever_size_the_version_claims(
        self, is_versioned: bool, claimed_size: int
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)

        source = store.open(replace(stored, size=claimed_size))

        assert source.size == len(CONTENT)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize("claimed_size", CLAIMED_SIZES)
    def test_the_source_keeps_the_etag_of_the_version_it_was_opened_for(
        self, is_versioned: bool, claimed_size: int
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT)

        source = store.open(replace(stored, size=claimed_size))

        assert source.etag == stored.etag

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_the_source_size_of_an_overwritten_etag_pinned_version_reports_a_generation_change(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            assert source.size == len(CONTENT)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_the_source_size_of_a_deleted_etag_pinned_version_reports_a_removal(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved):
            assert source.size == len(CONTENT)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_an_out_of_range_read_of_an_overwritten_etag_pinned_version_reports_a_generation_change(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            source.read_range(len(CONTENT), 1)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_the_source_size_of_a_deleted_etag_pinned_version_reports_its_etag_generation(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved) as raised:
            assert source.size == len(CONTENT)

        assert raised.value.expected_generation == (
            f"{ETAG_GENERATION_PREFIX}{listed.etag}"
        )

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_an_out_of_range_read_of_a_deleted_etag_pinned_version_reports_a_removal(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        (listed,) = store.list_objects(INVENTORY)
        source = store.open(listed)
        store.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved):
            source.read_range(len(CONTENT), 1)

    def test_the_source_size_of_a_permanently_deleted_pinned_version_reports_a_removal(
        self,
    ) -> None:
        store = InMemoryObjectStore(versioned=True)
        pinned = store.put(OCTOBER_2026_KEY, CONTENT)
        source = store.open(pinned)
        delete_pinned_version(store, pinned)

        with pytest.raises(ObjectRemoved) as raised:
            assert source.size == len(CONTENT)

        assert raised.value.expected_generation == pinned.generation

    def test_the_source_size_of_a_pinned_version_survives_a_delete_marker(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        pinned = store.put(OCTOBER_2026_KEY, CONTENT)
        source = store.open(pinned)
        store.delete(OCTOBER_2026_KEY)

        assert source.size == len(CONTENT)

    def test_a_checksum_pinned_version_with_a_stale_etag_reports_its_checksum_generation(
        self,
    ) -> None:
        store = InMemoryObjectStore()
        store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)
        stale = ObjectVersion(
            OCTOBER_2026_KEY, len(CONTENT), "0" * 32, checksum=CHECKSUM
        )

        with pytest.raises(ObjectGenerationChanged) as raised:
            store.head(stale, with_checksum=True)

        assert raised.value.expected_generation == (f"s:sha256:{CHECKSUM.sha256}")


class TestInMemoryObjectStoreChecksums:
    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_put_returns_the_checksum_it_was_given(self, is_versioned: bool) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)

        version = store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)

        assert version.checksum == CHECKSUM

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_put_without_a_checksum_returns_none(self, is_versioned: bool) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)

        version = store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.checksum is None

    def test_put_on_an_unversioned_store_describes_the_object_by_its_checksum(
        self,
    ) -> None:
        store = InMemoryObjectStore()

        version = store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)

        assert version.generation == f"s:sha256:{CHECKSUM.sha256}"

    def test_put_on_a_versioned_store_describes_the_object_by_its_version_id(
        self,
    ) -> None:
        store = InMemoryObjectStore(versioned=True)

        version = store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)

        assert version.generation == f"v:{version.version_id}"

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_head_reports_the_checksum_it_was_stored_with_only_when_asked(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)

        without = store.head(stored)
        with_checksum = store.head(stored, with_checksum=True)

        assert without.checksum is None
        assert with_checksum.checksum == CHECKSUM

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_head_reports_a_composite_checksum_verbatim(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        stored = store.put(OCTOBER_2026_KEY, CONTENT, checksum=COMPOSITE_CHECKSUM)

        described = store.head(stored, with_checksum=True)

        assert described.checksum == COMPOSITE_CHECKSUM
        assert described.checksum is not None
        assert described.checksum.sha256 == f"{CHECKSUM.sha256}-2"
        assert described.checksum.checksum_type is ChecksumType.COMPOSITE

    def test_head_of_a_composite_checksum_describes_the_object_by_the_whole_text(
        self,
    ) -> None:
        store = InMemoryObjectStore()
        stored = store.put(OCTOBER_2026_KEY, CONTENT, checksum=COMPOSITE_CHECKSUM)

        described = store.head(stored, with_checksum=True)

        assert described.generation == f"s:sha256:{CHECKSUM.sha256}-2"

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_overwriting_without_a_checksum_drops_the_earlier_checksum(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)
        (listed,) = store.list_objects(INVENTORY)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)
        (rewritten,) = store.list_objects(INVENTORY)

        described = store.head(rewritten, with_checksum=True)

        assert listed.etag != rewritten.etag
        assert described.checksum is None

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_overwriting_with_a_checksum_replaces_the_earlier_checksum(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT, checksum=OTHER_CHECKSUM)
        (listed,) = store.list_objects(INVENTORY)

        described = store.head(listed, with_checksum=True)

        assert described.checksum == OTHER_CHECKSUM

    def test_a_pinned_version_keeps_the_checksum_it_was_written_with(self) -> None:
        store = InMemoryObjectStore(versioned=True)
        first = store.put(OCTOBER_2026_KEY, CONTENT, checksum=CHECKSUM)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT, checksum=OTHER_CHECKSUM)

        described = store.head(first, with_checksum=True)

        assert described.checksum == CHECKSUM


class TestInMemoryObjectStoreArguments:
    def test_versioned_stays_the_first_positional_argument(self) -> None:
        store = InMemoryObjectStore(True)

        version = store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.version_id is not None


class TestInMemoryObjectStoreLastModified:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)

    def clocked_store(self, is_versioned: bool = False) -> InMemoryObjectStore:
        return InMemoryObjectStore(versioned=is_versioned, clock=self.clock)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_put_returns_the_time_of_the_clock(self, is_versioned: bool) -> None:
        store = self.clocked_store(is_versioned)

        version = store.put(OCTOBER_2026_KEY, CONTENT)

        assert version.last_modified == START

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_listing_and_head_report_the_time_of_the_write(
        self, is_versioned: bool
    ) -> None:
        store = self.clocked_store(is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        listed = only_listed(store)

        described = store.head(listed)

        assert listed.last_modified == START
        assert described.last_modified == START

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize("microsecond", MICROSECONDS_WITHIN_A_SECOND)
    def test_truncates_the_clock_to_whole_seconds(
        self, is_versioned: bool, microsecond: int
    ) -> None:
        self.clock.set(START.replace(microsecond=microsecond))
        store = self.clocked_store(is_versioned)

        store.put(OCTOBER_2026_KEY, CONTENT)

        assert only_listed(store).last_modified == START

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_stamps_the_instant_of_a_clock_that_is_not_in_utc(
        self, is_versioned: bool
    ) -> None:
        self.clock.set(START.astimezone(FIVE_HOURS_EAST))
        store = self.clocked_store(is_versioned)

        store.put(OCTOBER_2026_KEY, CONTENT)

        assert only_listed(store).last_modified == START

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @given(CLOCK_MOMENTS)
    def test_stamps_any_clock_moment_truncated_to_whole_seconds_in_utc(
        self, is_versioned: bool, moment: datetime
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned, clock=ManualClock(moment))

        store.put(OCTOBER_2026_KEY, CONTENT)

        expected = moment.astimezone(UTC).replace(microsecond=0)
        assert only_listed(store).last_modified == expected

    def test_writes_within_the_same_second_report_the_same_last_modified(self) -> None:
        store = self.clocked_store()
        store.put(OCTOBER_2026_KEY, CONTENT)
        first = only_listed(store)
        self.clock.advance(HALF_A_SECOND)
        store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        second = only_listed(store)

        assert second.last_modified == first.last_modified

    def test_a_write_in_a_later_second_reports_a_later_last_modified(self) -> None:
        store = self.clocked_store()
        store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        latest = only_listed(store)

        assert latest.last_modified == START + ONE_SECOND

    def test_an_object_keeps_the_time_of_its_write_when_the_clock_moves_on(
        self,
    ) -> None:
        store = self.clocked_store()
        store.put(OCTOBER_2026_KEY, CONTENT)

        self.clock.advance(ONE_HOUR)

        assert only_listed(store).last_modified == START

    def test_head_keeps_the_sequencer_it_was_given_and_reports_the_rewrite_time(
        self,
    ) -> None:
        store = self.clocked_store()
        version = store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        store.put(OCTOBER_2026_KEY, CONTENT)

        described = store.head(replace(version, sequencer=SEQUENCER))

        assert described.sequencer == SEQUENCER
        assert described.last_modified == START + ONE_SECOND

    def test_every_retained_version_keeps_the_time_of_its_own_write(self) -> None:
        store = self.clocked_store(is_versioned=True)
        first = store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        second = store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        assert store.head(first).last_modified == START
        assert store.head(second).last_modified == START + ONE_SECOND

    def test_versioned_listing_reports_the_time_of_the_newest_version(self) -> None:
        store = self.clocked_store(is_versioned=True)
        store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        listed = only_listed(store)

        assert listed.last_modified == START + ONE_SECOND

    def test_versioned_listing_reports_the_time_of_the_previous_version_once_the_newest_is_permanently_deleted(
        self,
    ) -> None:
        store = self.clocked_store(is_versioned=True)
        store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        newest = store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)
        delete_pinned_version(store, newest)

        listed = only_listed(store)

        assert listed.last_modified == START


class TestInMemoryObjectStoreWithoutClock:
    def test_the_unclocked_last_modified_is_the_epoch_in_utc(self) -> None:
        assert UNCLOCKED_LAST_MODIFIED == EPOCH
        assert UNCLOCKED_LAST_MODIFIED.tzinfo is UTC

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_listing_and_head_report_the_unclocked_last_modified(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)
        listed = only_listed(store)

        described = store.head(listed)

        assert listed.last_modified == UNCLOCKED_LAST_MODIFIED
        assert described.last_modified == UNCLOCKED_LAST_MODIFIED

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_a_rewrite_is_stamped_with_the_unclocked_last_modified_too(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        store.put(OCTOBER_2026_KEY, CONTENT)

        store.put(OCTOBER_2026_KEY, LONGER_CONTENT)

        assert only_listed(store).last_modified == UNCLOCKED_LAST_MODIFIED


class TestInMemoryStoredObjectSourceLastModified:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    @pytest.mark.parametrize("microsecond", MICROSECONDS_WITHIN_A_SECOND)
    def test_reports_the_whole_second_of_the_write_in_utc_after_the_first_read(
        self, is_versioned: bool, microsecond: int
    ) -> None:
        moment = START.replace(microsecond=microsecond)
        self.clock.set(moment.astimezone(FIVE_HOURS_EAST))
        store = InMemoryObjectStore(versioned=is_versioned, clock=self.clock)
        source = store.open(store.put(OCTOBER_2026_KEY, CONTENT))

        source.read_range(0, 4)

        last_modified = source.last_modified
        assert last_modified is not None
        assert is_whole_second_utc(last_modified)
        assert last_modified == START

    def test_stays_unknown_when_only_the_size_is_asked(self) -> None:
        store = InMemoryObjectStore(clock=self.clock)
        source = store.open(store.put(OCTOBER_2026_KEY, CONTENT))

        size = source.size

        assert size == len(CONTENT)
        assert source.last_modified is None

    def test_reports_the_time_of_the_generation_that_served_the_first_read(
        self,
    ) -> None:
        store = InMemoryObjectStore(clock=self.clock)
        source = store.open(store.put(OCTOBER_2026_KEY, CONTENT))
        self.clock.advance(ONE_SECOND)
        store.put(OCTOBER_2026_KEY, CONTENT)

        source.read_range(0, 4)

        assert source.last_modified == START + ONE_SECOND

    def test_reports_the_time_of_the_version_a_versioned_source_is_pinned_to(
        self,
    ) -> None:
        store = InMemoryObjectStore(versioned=True, clock=self.clock)
        first = store.put(OCTOBER_2026_KEY, CONTENT)
        self.clock.advance(ONE_SECOND)
        second = store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)
        first_source = store.open(first)
        second_source = store.open(second)

        first_source.read_range(0, 4)
        second_source.read_range(0, 4)

        assert first_source.last_modified == START
        assert second_source.last_modified == START + ONE_SECOND

    @pytest.mark.parametrize("is_versioned", STORE_MODES)
    def test_reports_the_unclocked_last_modified_when_the_store_has_no_clock(
        self, is_versioned: bool
    ) -> None:
        store = InMemoryObjectStore(versioned=is_versioned)
        source = store.open(store.put(OCTOBER_2026_KEY, CONTENT))

        source.read_range(0, 4)

        assert source.last_modified == UNCLOCKED_LAST_MODIFIED


class TestInMemoryStoredObjectSourceFailedReads:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.store = InMemoryObjectStore(clock=self.clock)
        self.source = self.store.open(self.store.put(OCTOBER_2026_KEY, CONTENT))

    @pytest.mark.parametrize(
        ("offset", "length"),
        [(-1, 1), (0, 0), (0, -1), (len(CONTENT), 1), (0, len(CONTENT) + 1)],
    )
    def test_a_rejected_range_leaves_the_time_unknown(
        self, offset: int, length: int
    ) -> None:
        with pytest.raises(InvalidByteRange):
            self.source.read_range(offset, length)

        assert self.source.last_modified is None

    def test_a_rejected_range_does_not_decide_the_time_the_next_read_reports(
        self,
    ) -> None:
        with pytest.raises(InvalidByteRange):
            self.source.read_range(len(CONTENT), 1)
        self.clock.advance(ONE_SECOND)
        self.store.put(OCTOBER_2026_KEY, CONTENT)

        self.source.read_range(0, 4)

        assert self.source.last_modified == START + ONE_SECOND

    def test_a_read_of_a_removed_object_leaves_the_time_unknown(self) -> None:
        self.store.delete(OCTOBER_2026_KEY)

        with pytest.raises(ObjectRemoved):
            self.source.read_range(0, 4)

        assert self.source.last_modified is None

    def test_a_read_of_a_rewritten_object_leaves_the_time_unknown(self) -> None:
        self.store.put(OCTOBER_2026_KEY, REWRITTEN_CONTENT)

        with pytest.raises(ObjectGenerationChanged):
            self.source.read_range(0, 4)

        assert self.source.last_modified is None


class TestInMemoryStoredObjectSourceConcurrentReads:
    def test_a_late_first_read_does_not_replace_the_time_a_later_read_already_reported(
        self,
    ) -> None:
        pause = Checkpoint()
        rewritten = stored_at(START + ONE_SECOND)
        lookup = LookupRewrittenAfterTheFirstCall(
            StoredObjectDatedAfterPause(stored_at(START), pause), rewritten
        )
        source = StoredObjectSource(lookup, rewritten.as_listed())

        with ThreadPoolExecutor(max_workers=2) as pool:
            pool.submit(source.read_range, 0, 4)
            pause.wait_until_reached()
            later_read = pool.submit(read_then_report_last_modified, source)
            wait([later_read], timeout=CONTENDER_GRACE_SECONDS)
            pause.resume()

        assert later_read.result() == source.last_modified

    def test_a_rejected_read_finishing_first_does_not_latch_the_time_a_pending_read_reports(
        self,
    ) -> None:
        pause = Checkpoint()
        pending = stored_at(START)
        lookup = LookupRewrittenAfterTheFirstCall(
            StoredObjectDatedAfterPause(pending, pause), stored_at(START + ONE_SECOND)
        )
        source = StoredObjectSource(lookup, pending.as_listed())

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_read = pool.submit(source.read_range, 0, 4)
            pause.wait_until_reached()
            rejected_read = pool.submit(source.read_range, len(CONTENT), 1)
            wait([rejected_read], timeout=CONTENDER_GRACE_SECONDS)
            pause.resume()

        with pytest.raises(InvalidByteRange):
            rejected_read.result()
        assert pending_read.result() == CONTENT[:4]
        assert source.last_modified == START


class TestSha256ChecksumOf:
    def test_is_the_base64_sha256_digest_of_the_data(self) -> None:
        checksum = sha256_checksum_of(HELLO_CONTENT)

        assert checksum == ObjectChecksum(HELLO_SHA256, ChecksumType.FULL_OBJECT)

    def test_is_a_full_object_checksum(self) -> None:
        checksum = sha256_checksum_of(CONTENT)

        assert checksum.checksum_type is ChecksumType.FULL_OBJECT

    def test_differs_for_different_data(self) -> None:
        assert sha256_checksum_of(CONTENT) != sha256_checksum_of(REWRITTEN_CONTENT)

    @given(st.binary(max_size=256))
    def test_encodes_the_sha256_digest_of_any_data_in_base64(self, data: bytes) -> None:
        checksum = sha256_checksum_of(data)

        assert base64.b64decode(checksum.sha256) == hashlib.sha256(data).digest()
        assert checksum.checksum_type is ChecksumType.FULL_OBJECT
