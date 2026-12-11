from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta

import pytest
from crawlio.application.versions import (
    VersionPruneError,
    VersionPrunePlan,
    VersionPruner,
)
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.ports.archive import Archive, ArchivedObjectNotFound
from crawlio.ports.table_versions import TableVersions

from .application_fixtures import (
    ARCHIVE_LOCATION,
    DATABASE,
    NOW,
    SHADOW_DATABASE,
    Lake,
)

INVENTORY = TableRef(DATABASE, "inventory")
RATES = TableRef(DATABASE, "rates")
SHADOW_RATES = TableRef(SHADOW_DATABASE, "rates")
ONE_MINUTE = timedelta(minutes=1)
ONE_HOUR = timedelta(hours=1)

PrunerOperation = Callable[[VersionPruner, TableRef, int], VersionPrunePlan]


def plan_versions(
    pruner: VersionPruner, table: TableRef, keep: int
) -> VersionPrunePlan:
    return pruner.plan(table, keep)


def apply_versions(
    pruner: VersionPruner, table: TableRef, keep: int
) -> VersionPrunePlan:
    return pruner.apply(table, keep)


class ArchiveUnavailable(Exception):
    pass


class RecordingArchive:
    def __init__(self, delegate: Archive) -> None:
        self.delegate = delegate
        self.names: list[str] = []

    def put(self, name: str, payload: bytes) -> str:
        self.names.append(name)

        return self.delegate.put(name, payload)

    def get(self, uri: str) -> bytes:
        return self.delegate.get(uri)


class FlakyArchive:
    def __init__(self, delegate: Archive, failing_call: int) -> None:
        self.delegate = delegate
        self.failing_call = failing_call
        self.calls = 0

    def put(self, name: str, payload: bytes) -> str:
        self.calls += 1
        if self.calls == self.failing_call:
            raise ArchiveUnavailable(name)

        return self.delegate.put(name, payload)

    def get(self, uri: str) -> bytes:
        return self.delegate.get(uri)


class DeleteUnavailable(Exception):
    pass


class RejectingDeletes:
    def __init__(self, delegate: TableVersions) -> None:
        self.delegate = delegate

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        return self.delegate.list_versions(ref)

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        raise DeleteUnavailable(ref.qualified_name)


class DeletionAuditor:
    def __init__(self, delegate: TableVersions, archive: Archive) -> None:
        self.delegate = delegate
        self.archive = archive
        self.deletions: list[tuple[str, ...]] = []
        self.archived_when_deleted: list[bool] = []

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        return self.delegate.list_versions(ref)

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        self.deletions.append(tuple(version_ids))
        self.archived_when_deleted.extend(
            self._is_archived(ref, version_id) for version_id in version_ids
        )
        self.delegate.delete_versions(ref, version_ids)

    def _is_archived(self, ref: TableRef, version_id: str) -> bool:
        try:
            self.archive.get(archived_uri(ref, version_id))
        except ArchivedObjectNotFound:
            return False

        return True


class FixedVersions:
    def __init__(self, versions: Sequence[TableVersion]) -> None:
        self.versions = list(versions)

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        yield from tuple(self.versions)

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        self.versions = [
            version
            for version in self.versions
            if version.version_id not in version_ids
        ]


def archived_uri(ref: TableRef, version_id: str) -> str:
    name = f"versions/{ref.database}/{ref.name}/{version_id}.json"

    return ObjectKey(ARCHIVE_LOCATION.bucket, ARCHIVE_LOCATION.key_for(name)).uri


def add_versions(
    lake: Lake, count: int, ref: TableRef = INVENTORY
) -> list[TableVersion]:
    versions: list[TableVersion] = []
    for number in range(1, count + 1):
        versions.append(lake.table_versions.add(ref, f"snapshot of revision {number}"))
        lake.clock.advance(ONE_MINUTE)

    return versions


def add_version_at(
    lake: Lake, moment: datetime, ref: TableRef = INVENTORY
) -> TableVersion:
    lake.clock.set(moment)

    return lake.table_versions.add(ref, f"snapshot written at {moment.isoformat()}")


def listed_ids(lake: Lake, ref: TableRef = INVENTORY) -> set[str]:
    return {version.version_id for version in lake.table_versions.list_versions(ref)}


def listed_versions(lake: Lake, ref: TableRef = INVENTORY) -> set[TableVersion]:
    return set(lake.table_versions.list_versions(ref))


def ids_of(versions: Sequence[TableVersion]) -> tuple[str, ...]:
    return tuple(version.version_id for version in versions)


class TestVersionPrunerKeepLimit:
    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param(plan_versions, id="plan"),
            pytest.param(apply_versions, id="apply"),
        ],
    )
    @pytest.mark.parametrize("keep", [-1, 0, 1])
    def test_rejects_keeping_fewer_than_two_versions(
        self, operation: PrunerOperation, keep: int
    ) -> None:
        lake = Lake.create()
        add_versions(lake, 3)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        with pytest.raises(ValueError) as rejected:
            operation(pruner, INVENTORY, keep)

        assert isinstance(rejected.value, VersionPruneError)

    @pytest.mark.parametrize("keep", [-1, 0, 1])
    def test_a_rejected_apply_neither_archives_nor_deletes_anything(
        self, keep: int
    ) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 3)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        with pytest.raises(VersionPruneError):
            pruner.apply(INVENTORY, keep=keep)

        assert archive.names == []
        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_rejects_a_keep_below_the_minimum_even_for_a_table_without_versions(
        self,
    ) -> None:
        lake = Lake.create()
        pruner = VersionPruner(lake.table_versions, lake.archive)

        with pytest.raises(VersionPruneError):
            pruner.plan(INVENTORY, keep=1)

    def test_accepts_keeping_exactly_two_versions(self) -> None:
        lake = Lake.create()
        oldest, middle, newest = add_versions(lake, 3)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == (newest.version_id, middle.version_id)
        assert plan.prune == (oldest.version_id,)


class TestVersionPrunerPlan:
    def test_keeps_the_newest_versions_and_prunes_the_older_ones_newest_first(
        self,
    ) -> None:
        lake = Lake.create()
        v1, v2, v3, v4, v5 = add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=3)

        assert plan.table == INVENTORY
        assert plan.keep == ids_of([v5, v4, v3])
        assert plan.prune == ids_of([v2, v1])

    def test_renders_one_line_per_version_listing_the_kept_ones_first(self) -> None:
        lake = Lake.create()
        v1, v2, v3, v4, v5 = add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=3)

        assert plan.lines() == (
            f"keep {v5.version_id}",
            f"keep {v4.version_id}",
            f"keep {v3.version_id}",
            f"prune {v2.version_id}",
            f"prune {v1.version_id}",
        )

    def test_planning_archives_nothing_and_deletes_nothing(self) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 5)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        pruner.plan(INVENTORY, keep=2)

        assert archive.names == []
        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_planning_twice_gives_the_same_plan(self) -> None:
        lake = Lake.create()
        add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        first = pruner.plan(INVENTORY, keep=2)
        second = pruner.plan(INVENTORY, keep=2)

        assert first == second

    def test_prunes_nothing_when_there_are_fewer_versions_than_the_keep_count(
        self,
    ) -> None:
        lake = Lake.create()
        oldest, newest = add_versions(lake, 2)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=10)

        assert plan.keep == (newest.version_id, oldest.version_id)
        assert plan.prune == ()
        assert plan.lines() == (
            f"keep {newest.version_id}",
            f"keep {oldest.version_id}",
        )

    def test_prunes_nothing_when_the_keep_count_equals_the_number_of_versions(
        self,
    ) -> None:
        lake = Lake.create()
        oldest, middle, newest = add_versions(lake, 3)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=3)

        assert plan.keep == ids_of([newest, middle, oldest])
        assert plan.prune == ()

    def test_prunes_nothing_when_keeping_exactly_two_of_exactly_two_versions(
        self,
    ) -> None:
        lake = Lake.create()
        oldest, newest = add_versions(lake, 2)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan == VersionPrunePlan(INVENTORY, ids_of([newest, oldest]), ())
        assert plan.lines() == (
            f"keep {newest.version_id}",
            f"keep {oldest.version_id}",
        )

    def test_plans_nothing_for_a_table_without_versions(self) -> None:
        lake = Lake.create()
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan == VersionPrunePlan(INVENTORY, (), ())
        assert plan.lines() == ()

    def test_only_considers_the_versions_of_the_requested_table(self) -> None:
        lake = Lake.create()
        inventory_oldest, inventory_newest = add_versions(lake, 2, INVENTORY)
        add_versions(lake, 4, RATES)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == (inventory_newest.version_id, inventory_oldest.version_id)
        assert plan.prune == ()


class TestVersionPrunerOrdering:
    def test_orders_versions_by_update_time_rather_than_by_id(self) -> None:
        lake = Lake.create()
        newest_by_time = add_version_at(lake, NOW + 2 * ONE_HOUR)
        oldest_by_time = add_version_at(lake, NOW)
        middle_by_time = add_version_at(lake, NOW + ONE_HOUR)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == (newest_by_time.version_id, middle_by_time.version_id)
        assert plan.prune == (oldest_by_time.version_id,)

    def test_breaks_update_time_ties_by_numeric_id_so_ten_is_newer_than_nine(
        self,
    ) -> None:
        lake = Lake.create()
        for number in range(1, 11):
            lake.table_versions.add(INVENTORY, f"snapshot {number}")
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == ("10", "9")
        assert plan.prune == ("8", "7", "6", "5", "4", "3", "2", "1")

    def test_breaks_ties_by_id_only_between_versions_updated_at_the_same_moment(
        self,
    ) -> None:
        lake = Lake.create()
        first = lake.table_versions.add(INVENTORY, "first at the shared moment")
        second = lake.table_versions.add(INVENTORY, "second at the shared moment")
        lake.clock.advance(ONE_MINUTE)
        latest = lake.table_versions.add(INVENTORY, "written later")
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == (latest.version_id, second.version_id)
        assert plan.prune == (first.version_id,)

    def test_breaks_update_time_ties_by_text_when_ids_are_not_numeric(self) -> None:
        lake = Lake.create()
        versions = FixedVersions(
            [
                TableVersion("beta", NOW, "snapshot beta"),
                TableVersion("gamma", NOW, "snapshot gamma"),
                TableVersion("alpha", NOW, "snapshot alpha"),
            ]
        )
        pruner = VersionPruner(versions, lake.archive)

        plan = pruner.plan(INVENTORY, keep=2)

        assert plan.keep == ("gamma", "beta")
        assert plan.prune == ("alpha",)

    def test_apply_prunes_the_versions_that_are_oldest_by_update_time(self) -> None:
        lake = Lake.create()
        newest_by_time = add_version_at(lake, NOW + 2 * ONE_HOUR)
        oldest_by_time = add_version_at(lake, NOW)
        middle_by_time = add_version_at(lake, NOW + ONE_HOUR)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        pruner.apply(INVENTORY, keep=2)

        assert listed_versions(lake) == {newest_by_time, middle_by_time}
        archived = lake.archive.get(archived_uri(INVENTORY, oldest_by_time.version_id))
        assert archived == oldest_by_time.snapshot.encode()


class TestVersionPrunerApply:
    def test_exports_the_exact_snapshot_of_every_pruned_version_under_its_id(
        self,
    ) -> None:
        lake = Lake.create()
        v1, v2, v3, *_ = add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        pruner.apply(INVENTORY, keep=2)

        for pruned in (v1, v2, v3):
            uri = archived_uri(INVENTORY, pruned.version_id)
            assert lake.archive.get(uri) == pruned.snapshot.encode()

    def test_does_not_export_the_versions_it_keeps(self) -> None:
        lake = Lake.create()
        v1, v2, v3, v4, v5 = add_versions(lake, 5)
        archive = RecordingArchive(lake.archive)
        pruner = VersionPruner(lake.table_versions, archive)

        pruner.apply(INVENTORY, keep=2)

        assert sorted(archive.names) == sorted(
            f"versions/example_db/inventory/{pruned.version_id}.json"
            for pruned in (v1, v2, v3)
        )
        for kept in (v4, v5):
            with pytest.raises(ArchivedObjectNotFound):
                lake.archive.get(archived_uri(INVENTORY, kept.version_id))

    def test_exports_snapshot_text_as_utf8(self) -> None:
        lake = Lake.create()
        accented = lake.table_versions.add(INVENTORY, '{"comment": "caf\u00e9 \u2603"}')
        lake.clock.advance(ONE_MINUTE)
        add_versions(lake, 2)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        pruner.apply(INVENTORY, keep=2)

        payload = lake.archive.get(archived_uri(INVENTORY, accented.version_id))
        assert payload == b'{"comment": "caf\xc3\xa9 \xe2\x98\x83"}'
        assert payload.decode() == accented.snapshot

    def test_every_pruned_snapshot_is_in_the_archive_when_the_delete_happens(
        self,
    ) -> None:
        lake = Lake.create()
        add_versions(lake, 5)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, lake.archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert auditor.archived_when_deleted == [True] * len(plan.prune)
        assert len(plan.prune) == 3

    def test_deletes_all_pruned_versions_with_a_single_call(self) -> None:
        lake = Lake.create()
        add_versions(lake, 5)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, lake.archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert len(auditor.deletions) == 1
        assert sorted(auditor.deletions[0]) == sorted(plan.prune)

    def test_leaves_only_the_kept_versions_listed_and_untouched(self) -> None:
        lake = Lake.create()
        *_, v4, v5 = add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert listed_ids(lake) == set(plan.keep)
        assert listed_versions(lake) == {v4, v5}

    def test_returns_the_plan_that_was_applied(self) -> None:
        lake = Lake.create()
        v1, v2, v3, v4, v5 = add_versions(lake, 5)
        pruner = VersionPruner(lake.table_versions, lake.archive)
        planned = pruner.plan(INVENTORY, keep=2)

        applied = pruner.apply(INVENTORY, keep=2)

        assert applied == planned
        assert applied.keep == ids_of([v5, v4])
        assert applied.prune == ids_of([v3, v2, v1])

    def test_exports_and_prunes_under_the_database_and_table_of_the_reference(
        self,
    ) -> None:
        lake = Lake.create()
        v1, v2, v3 = add_versions(lake, 3, SHADOW_RATES)
        archive = RecordingArchive(lake.archive)
        pruner = VersionPruner(lake.table_versions, archive)

        pruner.apply(SHADOW_RATES, keep=2)

        assert archive.names == [
            f"versions/example_db_shadow/rates/{v1.version_id}.json"
        ]
        assert lake.archive.get(archived_uri(SHADOW_RATES, v1.version_id)) == (
            v1.snapshot.encode()
        )
        assert listed_versions(lake, SHADOW_RATES) == {v2, v3}

    def test_exports_and_deletes_a_single_version_when_exactly_one_exceeds_the_keep_count(
        self,
    ) -> None:
        lake = Lake.create()
        oldest, middle, newest = add_versions(lake, 3)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert plan.keep == ids_of([newest, middle])
        assert plan.prune == ids_of([oldest])
        assert archive.names == [
            f"versions/example_db/inventory/{oldest.version_id}.json"
        ]
        assert auditor.deletions == [(oldest.version_id,)]
        assert listed_versions(lake) == {middle, newest}

    def test_keeps_same_named_tables_of_the_active_and_shadow_databases_apart(
        self,
    ) -> None:
        lake = Lake.create()
        active = [
            lake.table_versions.add(RATES, f"active snapshot {number}")
            for number in range(3)
        ]
        shadow = [
            lake.table_versions.add(SHADOW_RATES, f"shadow snapshot {number}")
            for number in range(3)
        ]
        archive = RecordingArchive(lake.archive)
        pruner = VersionPruner(lake.table_versions, archive)

        pruner.apply(RATES, keep=2)
        pruner.apply(SHADOW_RATES, keep=2)

        assert archive.names == [
            f"versions/example_db/rates/{active[0].version_id}.json",
            f"versions/example_db_shadow/rates/{shadow[0].version_id}.json",
        ]
        assert lake.archive.get(archived_uri(RATES, active[0].version_id)) == (
            b"active snapshot 0"
        )
        assert lake.archive.get(archived_uri(SHADOW_RATES, shadow[0].version_id)) == (
            b"shadow snapshot 0"
        )
        assert listed_versions(lake, RATES) == set(active[1:])
        assert listed_versions(lake, SHADOW_RATES) == set(shadow[1:])

    def test_leaves_the_versions_of_other_tables_alone(self) -> None:
        lake = Lake.create()
        add_versions(lake, 4, INVENTORY)
        rates = add_versions(lake, 4, RATES)
        archive = RecordingArchive(lake.archive)
        pruner = VersionPruner(lake.table_versions, archive)

        pruner.apply(INVENTORY, keep=2)

        assert listed_versions(lake, RATES) == set(rates)
        assert all(
            name.startswith("versions/example_db/inventory/") for name in archive.names
        )

    def test_applying_twice_does_no_further_work(self) -> None:
        lake = Lake.create()
        add_versions(lake, 5)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)
        first = pruner.apply(INVENTORY, keep=2)

        second = pruner.apply(INVENTORY, keep=2)

        assert second.keep == first.keep
        assert second.prune == ()
        assert len(archive.names) == 3
        assert len(auditor.deletions) == 1
        assert listed_ids(lake) == set(first.keep)


class TestVersionPrunerApplyWithNothingToPrune:
    def test_writes_nothing_and_deletes_nothing_when_there_are_fewer_versions_than_keep(
        self,
    ) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 3)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        plan = pruner.apply(INVENTORY, keep=5)

        assert plan.prune == ()
        assert plan.keep == ids_of(list(reversed(versions)))
        assert archive.names == []
        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_writes_nothing_and_deletes_nothing_when_keep_equals_the_version_count(
        self,
    ) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 3)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        plan = pruner.apply(INVENTORY, keep=3)

        assert plan.prune == ()
        assert archive.names == []
        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_writes_nothing_and_deletes_nothing_when_keeping_exactly_two_of_exactly_two_versions(
        self,
    ) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 2)
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert plan.prune == ()
        assert plan.keep == ids_of(list(reversed(versions)))
        assert archive.names == []
        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_writes_nothing_and_deletes_nothing_for_a_table_without_versions(
        self,
    ) -> None:
        lake = Lake.create()
        archive = RecordingArchive(lake.archive)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        pruner = VersionPruner(auditor, archive)

        plan = pruner.apply(INVENTORY, keep=2)

        assert plan == VersionPrunePlan(INVENTORY, (), ())
        assert archive.names == []
        assert auditor.deletions == []


class TestVersionPrunerApplyWithFailingArchive:
    @pytest.mark.parametrize("failing_call", [1, 2, 3])
    def test_deletes_nothing_when_an_export_fails(self, failing_call: int) -> None:
        lake = Lake.create()
        versions = add_versions(lake, 5)
        auditor = DeletionAuditor(lake.table_versions, lake.archive)
        archive = FlakyArchive(lake.archive, failing_call)
        pruner = VersionPruner(auditor, archive)

        with pytest.raises(ArchiveUnavailable):
            pruner.apply(INVENTORY, keep=2)

        assert auditor.deletions == []
        assert listed_versions(lake) == set(versions)

    def test_a_failing_delete_propagates_and_a_retry_prunes_what_was_already_exported(
        self,
    ) -> None:
        lake = Lake.create()
        v1, v2, v3, v4 = add_versions(lake, 4)
        failing = VersionPruner(RejectingDeletes(lake.table_versions), lake.archive)
        with pytest.raises(DeleteUnavailable):
            failing.apply(INVENTORY, keep=2)
        healthy = VersionPruner(lake.table_versions, lake.archive)

        plan = healthy.apply(INVENTORY, keep=2)

        assert plan.prune == ids_of([v2, v1])
        assert listed_versions(lake) == {v3, v4}
        for pruned in (v1, v2):
            uri = archived_uri(INVENTORY, pruned.version_id)
            assert lake.archive.get(uri) == pruned.snapshot.encode()

    def test_a_retry_with_a_healthy_archive_exports_and_prunes_everything(
        self,
    ) -> None:
        lake = Lake.create()
        v1, v2, v3, v4, v5 = add_versions(lake, 5)
        failing = VersionPruner(lake.table_versions, FlakyArchive(lake.archive, 2))
        with pytest.raises(ArchiveUnavailable):
            failing.apply(INVENTORY, keep=2)
        healthy = VersionPruner(lake.table_versions, lake.archive)

        plan = healthy.apply(INVENTORY, keep=2)

        assert plan.prune == ids_of([v3, v2, v1])
        assert listed_versions(lake) == {v4, v5}
        for pruned in (v1, v2, v3):
            uri = archived_uri(INVENTORY, pruned.version_id)
            assert lake.archive.get(uri) == pruned.snapshot.encode()
