import json
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from crawlio.domain.identity import ObjectKey

from ..runtime_fixtures import inventory_parquet, inventory_with_quantity_parquet
from .e2e_notifications import S3Write, SqsMessage
from .e2e_orders_arrivals import (
    SUBJECT_KEY,
    Arrival,
    Order,
    bootstrapped,
    interleave,
)
from .e2e_orders_flavours import Flavour
from .e2e_orders_observed import IngestLog, ObservedWorld
from .e2e_world import CrawlioWorld

REWRITE_GAP = timedelta(minutes=1)
ORIGINAL_BODY = inventory_parquet(3)
OTHER_BODY = inventory_parquet(5)
EVOLVED_BODY = inventory_with_quantity_parquet()

type Announcement = tuple[str, str, str, str, str]


class Change(StrEnum):
    OVERWRITE = "overwrite"
    DELETE = "delete"

    def __str__(self) -> str:
        return self.value

    def apply(self, flavour: Flavour, world: CrawlioWorld, key: ObjectKey) -> S3Write:
        match self:
            case Change.OVERWRITE:
                return flavour.put(world, key, OTHER_BODY)
            case Change.DELETE:
                return world.delete(key)


class Rewrite(StrEnum):
    BACK_AND_FORTH = "a-b-a"
    DELETE_AND_RESTORE = "delete-and-restore"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class Rewritten:
    observed: ObservedWorld
    key: ObjectKey
    original: SqsMessage
    restored: SqsMessage
    generation: str
    ids_before: tuple[str, ...]

    @property
    def world(self) -> CrawlioWorld:
        return self.observed.world


def announcements(world: CrawlioWorld) -> tuple[Announcement, ...]:
    return tuple(
        (
            envelope.id,
            envelope.type.value,
            envelope.origin.value,
            envelope.occurred_at.isoformat(),
            json.dumps(envelope.detail, sort_keys=True, default=str),
        )
        for envelope in world.published()
    )


def delivered_cleanly(flavour: Flavour, log: IngestLog) -> ObservedWorld:
    observed = bootstrapped(flavour, log)
    observed.deliver(flavour.put(observed.world, SUBJECT_KEY, ORIGINAL_BODY))

    return observed


def rewritten(
    flavour: Flavour, log: IngestLog, rewrite: Rewrite, *, within_a_second: bool = False
) -> Rewritten:
    observed = bootstrapped(flavour, log)
    world = observed.world
    original_write = flavour.put(world, SUBJECT_KEY, ORIGINAL_BODY)
    original = world.message(original_write)
    observed.deliver(original)
    _pause(world, within_a_second)
    _interlude(rewrite, flavour, observed)
    _pause(world, within_a_second)
    ids_before = world.partition_available_publications_for(SUBJECT_KEY)
    restored = world.message(flavour.put(world, SUBJECT_KEY, ORIGINAL_BODY))

    return Rewritten(
        observed,
        SUBJECT_KEY,
        original,
        restored,
        original_write.notified_version.generation,
        ids_before,
    )


def rewritten_by_notification(
    flavour: Flavour, log: IngestLog, rewrite: Rewrite
) -> Rewritten:
    scenario = rewritten(flavour, log, rewrite)
    scenario.observed.deliver(scenario.restored)

    return scenario


def rewrite_arrival(flavour: Flavour, order: Order, log: IngestLog) -> Arrival:
    scenario = rewritten(flavour, log, Rewrite.BACK_AND_FORTH)
    first, second = interleave(
        order,
        scenario.observed,
        scenario.observed,
        scenario.restored,
        claim_occurrence=2,
    )

    return Arrival(scenario.world, scenario.key, scenario.restored, first, second)


def _pause(world: CrawlioWorld, within_a_second: bool) -> None:
    if not within_a_second:
        world.advance(REWRITE_GAP)


def _interlude(rewrite: Rewrite, flavour: Flavour, observed: ObservedWorld) -> None:
    world = observed.world
    match rewrite:
        case Rewrite.BACK_AND_FORTH:
            observed.deliver(flavour.put(world, SUBJECT_KEY, OTHER_BODY))
        case Rewrite.DELETE_AND_RESTORE:
            observed.deliver(world.delete(SUBJECT_KEY))
