from dataclasses import dataclass

from crawlio.adapters.faults.crash_plan import CrashTiming
from crawlio.domain.identity import ObjectKey

from ...formats.test_parquet_inspector import parquet_file_bytes, wide_table
from .e2e_notifications import S3Write, SqsMessage
from .e2e_observation import ByteSourceCall
from .e2e_orders_arrivals import SUBJECT_KEY, bootstrapped
from .e2e_orders_flavours import Flavour
from .e2e_orders_observed import Delivery, IngestLog, ObservedWorld
from .e2e_orders_rewrites import EVOLVED_BODY, ORIGINAL_BODY
from .e2e_snapshots import CatalogSnapshot
from .e2e_world import CrawlioWorld

MULTI_READ_BODY = parquet_file_bytes(wide_table(1000))


@dataclass(frozen=True, slots=True)
class Overwritten:
    observed: ObservedWorld
    key: ObjectKey
    older: SqsMessage
    older_generation: str
    newest: SqsMessage
    aborted: Delivery
    reads_before_the_overwrite: int

    @property
    def world(self) -> CrawlioWorld:
        return self.observed.world


@dataclass(frozen=True, slots=True)
class Late:
    observed: ObservedWorld
    key: ObjectKey
    catalog_before: CatalogSnapshot
    delivery: Delivery

    @property
    def world(self) -> CrawlioWorld:
        return self.observed.world


def overwritten_during_inspection(flavour: Flavour, log: IngestLog) -> Overwritten:
    observed = bootstrapped(flavour, log)
    world = observed.world
    older_write = flavour.put(world, SUBJECT_KEY, MULTI_READ_BODY)
    newest_writes: list[S3Write] = []
    reads_before_overwrite: list[int] = []
    reads_so_far = world.byte_range_reads()

    def overwrite() -> None:
        reads_before_overwrite.append(world.byte_range_reads() - reads_so_far)
        newest_writes.append(flavour.put(world, SUBJECT_KEY, EVOLVED_BODY))

    world.when(ByteSourceCall.READ_RANGE, overwrite, timing=CrashTiming.AFTER)
    older = world.message(older_write)
    aborted = observed.deliver(older)
    [newest_write] = newest_writes
    [reads_at_overwrite] = reads_before_overwrite

    return Overwritten(
        observed,
        SUBJECT_KEY,
        older,
        older_write.notified_version.generation,
        world.message(newest_write),
        aborted,
        reads_at_overwrite,
    )


def reads_to_inspect_in_full(flavour: Flavour, log: IngestLog) -> int:
    observed = bootstrapped(flavour, log)
    write = flavour.put(observed.world, SUBJECT_KEY, MULTI_READ_BODY)

    return observed.deliver(write).spent.inspections


def old_generation_delivered_late(flavour: Flavour, log: IngestLog) -> Late:
    observed = bootstrapped(flavour, log)
    world = observed.world
    older = world.message(flavour.put(world, SUBJECT_KEY, ORIGINAL_BODY))
    observed.deliver(flavour.put(world, SUBJECT_KEY, EVOLVED_BODY))
    catalog_before = world.catalog_snapshot()

    return Late(observed, SUBJECT_KEY, catalog_before, observed.deliver(older))


def only_the_newest(flavour: Flavour, log: IngestLog) -> ObservedWorld:
    observed = bootstrapped(flavour, log)
    world = observed.world
    observed.deliver(flavour.put(world, SUBJECT_KEY, EVOLVED_BODY))

    return observed
