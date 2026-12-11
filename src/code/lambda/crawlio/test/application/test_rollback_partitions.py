import pytest
from crawlio.application.rollback import RollbackPlan
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.layout import S3Location
from crawlio.domain.state import ChangeRecord, PartitionStatus

from .application_fixtures import BUCKET
from .rollback_fixtures import (
    CONTRACT,
    FIVE_MINUTES,
    ONE_MICROSECOND,
    RATES_CONTRACT,
    RollbackScene,
)

FIRST_HOUR = ("2026", "10", "28", "16")
SECOND_HOUR = ("2026", "10", "28", "17")
NEXT_DAY = ("2026", "10", "29", "09")
SKIPPED_STATUSES = (PartitionStatus.QUARANTINED, PartitionStatus.REMOVED)


def legacy_lines(change: ChangeRecord, table: CatalogTable) -> tuple[str, ...]:
    return (
        f"change {change.id} ({change.status.value})",
        *(f"  {resolved.change.describe()}" for resolved in change.changes),
        f"current table version {table.version_id or '-'}",
    )


def moved_to(name: str) -> S3Location:
    return S3Location(BUCKET, f"moved/{name}/")


class TestPlanPartitions:
    def test_lists_a_registered_partition_created_after_the_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        created = scene.add_partition(FIRST_HOUR)

        plan = scene.plan(change.id)

        assert plan.partitions == (created,)

    def test_lists_an_empty_candidate_partition_created_after_the_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        candidate = scene.add_partition(FIRST_HOUR, PartitionStatus.EMPTY_CANDIDATE)

        plan = scene.plan(change.id)

        assert plan.partitions == (candidate,)

    def test_lists_a_partition_updated_at_the_instant_of_the_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        simultaneous = scene.add_partition(FIRST_HOUR, at=change.created_at)

        plan = scene.plan(change.id)

        assert plan.partitions == (simultaneous,)

    def test_skips_a_partition_updated_just_before_the_change(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.add_partition(FIRST_HOUR, at=change.created_at - ONE_MICROSECOND)

        plan = scene.plan(change.id)

        assert plan.partitions == ()

    @pytest.mark.parametrize("status", SKIPPED_STATUSES)
    def test_skips_partitions_that_are_not_in_the_catalog(
        self, status: PartitionStatus
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(FIRST_HOUR, status)

        plan = scene.plan(change.id)

        assert plan.partitions == ()

    def test_skips_the_partitions_of_other_tables(self) -> None:
        scene = RollbackScene(configured=(CONTRACT, RATES_CONTRACT))
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        own = scene.add_partition(FIRST_HOUR)
        scene.add_partition(SECOND_HOUR, contract=RATES_CONTRACT)

        plan = scene.plan(change.id)

        assert plan.partitions == (own,)

    def test_sorts_the_partitions_by_their_values(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(NEXT_DAY)
        scene.add_partition(FIRST_HOUR, PartitionStatus.EMPTY_CANDIDATE)
        scene.add_partition(SECOND_HOUR)

        plan = scene.plan(change.id)

        assert [state.partition.values for state in plan.partitions] == [
            FIRST_HOUR,
            SECOND_HOUR,
            NEXT_DAY,
        ]

    def test_has_no_partitions_when_none_were_created(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        plan = scene.plan(change.id)

        assert plan.partitions == ()


class TestApplyPartitions:
    def test_returns_the_partitions_that_the_plan_listed(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(SECOND_HOUR)
        scene.add_partition(FIRST_HOUR, PartitionStatus.EMPTY_CANDIDATE)
        planned = scene.plan(change.id)

        applied = scene.apply(change.id)

        assert applied.partitions == planned.partitions
        assert len(applied.partitions) == 2

    def test_leaves_the_partitions_of_the_table_as_they_were(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(FIRST_HOUR)
        scene.add_partition(SECOND_HOUR, PartitionStatus.EMPTY_CANDIDATE)
        scene.add_partition(NEXT_DAY, PartitionStatus.QUARANTINED)
        scene.lake.add_catalog_partition(CONTRACT, FIRST_HOUR)
        states_before = scene.partition_states()
        catalog_before = scene.lake.catalog_partition_values(CONTRACT)

        scene.apply(change.id)

        assert scene.partition_states() == states_before
        assert scene.lake.catalog_partition_values(CONTRACT) == catalog_before


class TestPlanLinesWithPartitions:
    def test_keeps_the_change_and_version_lines_before_the_partitions(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(FIRST_HOUR)

        plan = scene.plan(change.id)

        legacy = legacy_lines(change, plan.table)
        assert plan.lines()[: len(legacy)] == legacy

    def test_adds_a_heading_and_a_line_per_partition(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(FIRST_HOUR)
        scene.add_partition(SECOND_HOUR, PartitionStatus.EMPTY_CANDIDATE)

        plan = scene.plan(change.id)

        extra = plan.lines()[len(legacy_lines(change, plan.table)) :]
        assert len(extra) == 3
        assert "s3://" not in extra[0]

    def test_names_the_values_and_location_of_each_partition_in_order(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(NEXT_DAY, location=moved_to("c"))
        scene.add_partition(FIRST_HOUR, location=moved_to("a"))
        scene.add_partition(SECOND_HOUR, location=moved_to("b"))

        plan = scene.plan(change.id)

        partition_lines = plan.lines()[-3:]
        for line, values, location in zip(
            partition_lines,
            (FIRST_HOUR, SECOND_HOUR, NEXT_DAY),
            ("a", "b", "c"),
            strict=True,
        ):
            assert all(value in line for value in values)
            assert moved_to(location).uri in line

    def test_each_line_names_only_its_own_partition(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        scene.clock.advance(FIVE_MINUTES)
        scene.add_partition(FIRST_HOUR, location=moved_to("a"))
        scene.add_partition(SECOND_HOUR, location=moved_to("b"))

        plan = scene.plan(change.id)

        first_line, second_line = plan.lines()[-2:]
        assert moved_to("b").uri not in first_line
        assert moved_to("a").uri not in second_line
        assert SECOND_HOUR[-1] not in first_line
        assert FIRST_HOUR[-1] not in second_line


class TestPlanLinesWithoutPartitions:
    def test_keeps_the_change_and_version_lines(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        plan = scene.plan(change.id)

        legacy = legacy_lines(change, plan.table)
        assert plan.lines()[: len(legacy)] == legacy

    def test_says_that_there_are_no_partitions_in_one_line(self) -> None:
        scene = RollbackScene()
        change = scene.evolve()

        plan = scene.plan(change.id)

        extra = plan.lines()[len(legacy_lines(change, plan.table)) :]
        assert 1 <= len(extra) <= 2
        assert all("s3://" not in line for line in extra)

    def test_a_plan_built_without_partitions_still_prints_the_change_lines(
        self,
    ) -> None:
        scene = RollbackScene()
        change = scene.evolve()
        planned = scene.plan(change.id)

        bare = RollbackPlan(change, planned.table, planned.snapshot, ())

        legacy = legacy_lines(change, planned.table)
        assert bare.lines()[: len(legacy)] == legacy
