from dataclasses import dataclass

from crawlio.domain.identity import ObjectKey

from .e2e_notifications import S3Write, SqsMessage
from .e2e_orders_arrivals import SUBJECT_KEY, bootstrapped, sink_refusing_once
from .e2e_orders_flavours import Flavour
from .e2e_orders_observed import Delivery, IngestLog, ObservedWorld
from .e2e_orders_rewrites import ORIGINAL_BODY, Change
from .e2e_world import CrawlioWorld


@dataclass(frozen=True, slots=True)
class ChangedAfterStaging:
    observed: ObservedWorld
    key: ObjectKey
    message: SqsMessage
    generation: str
    change: S3Write
    refused: Delivery

    @property
    def world(self) -> CrawlioWorld:
        return self.observed.world


def changed_after_staging(
    flavour: Flavour, log: IngestLog, change: Change
) -> ChangedAfterStaging:
    observed = bootstrapped(flavour, log)
    world = observed.world
    write = flavour.put(world, SUBJECT_KEY, ORIGINAL_BODY)
    message = world.message(write)
    refused = ObservedWorld(world.with_crashes(sink_refusing_once()), log).deliver(
        message
    )
    changed = change.apply(flavour, world, SUBJECT_KEY)

    return ChangedAfterStaging(
        observed,
        SUBJECT_KEY,
        message,
        write.notified_version.generation,
        changed,
        refused,
    )
