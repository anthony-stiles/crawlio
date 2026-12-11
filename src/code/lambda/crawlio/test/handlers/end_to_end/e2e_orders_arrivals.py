from dataclasses import dataclass
from enum import StrEnum

from crawlio.adapters.faults.crash_plan import (
    CrashTiming,
    FailurePoint,
    PortCall,
)
from crawlio.domain.identity import ObjectKey
from crawlio.ports.errors import TransientError

from ..runtime_fixtures import inventory_key, inventory_parquet
from .e2e_notifications import SqsMessage
from .e2e_orders_flavours import Flavour
from .e2e_orders_observed import (
    Delivery,
    IngestLog,
    Nested,
    ObservedWorld,
    Reconciled,
)
from .e2e_world import CrawlioWorld

BOOTSTRAP_KEY = inventory_key("part-0.parquet", "us")
SUBJECT_KEY = inventory_key("part-0.parquet", "eu")


class Order(StrEnum):
    NOTIFICATION_FIRST = "notification-first"
    RECONCILE_FIRST = "reconcile-first"
    AT_ONCE_NOTIFICATION_OWNS = "at-once-notification-owns"
    AT_ONCE_RECONCILE_OWNS = "at-once-reconcile-owns"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class Arrival:
    world: CrawlioWorld
    key: ObjectKey
    message: SqsMessage
    first: Delivery | Reconciled
    second: Delivery | Reconciled
    replayed: Delivery | None = None

    @property
    def first_delivery(self) -> Delivery:
        assert isinstance(self.first, Delivery)

        return self.first

    @property
    def second_delivery(self) -> Delivery:
        assert isinstance(self.second, Delivery)

        return self.second


def sink_refusing_once() -> FailurePoint:
    return FailurePoint(
        PortCall.SINK_PUBLISH,
        CrashTiming.BEFORE,
        TransientError("publish", "SlowDown"),
    )


def versions_of_the_table(world: CrawlioWorld) -> int:
    [table] = world.table_refs()

    return world.table_version_count(table)


def bootstrapped(flavour: Flavour, log: IngestLog) -> ObservedWorld:
    world = flavour.world()
    observed = ObservedWorld(world, log)
    observed.deliver(flavour.put(world, BOOTSTRAP_KEY, inventory_parquet()))

    return observed


def arrive(
    flavour: Flavour,
    order: Order,
    log: IngestLog,
    *,
    first_path_sink_fails: bool = False,
) -> Arrival:
    observed = bootstrapped(flavour, log)
    world = observed.world
    message = world.message(flavour.put(world, SUBJECT_KEY, inventory_parquet()))
    first_path = observed
    if first_path_sink_fails:
        first_path = ObservedWorld(world.with_crashes(sink_refusing_once()), log)
    first, second = interleave(order, observed, first_path, message)
    replayed = observed.deliver(message.redelivered) if first_path_sink_fails else None

    return Arrival(world, SUBJECT_KEY, message, first, second, replayed)


def interleave(
    order: Order,
    observed: ObservedWorld,
    first_path: ObservedWorld,
    message: SqsMessage,
    claim_occurrence: int = 1,
) -> tuple[Delivery | Reconciled, Delivery | Reconciled]:
    match order:
        case Order.NOTIFICATION_FIRST:
            delivered = first_path.deliver(message)

            return delivered, observed.reconcile()
        case Order.RECONCILE_FIRST:
            reconciled = first_path.reconcile()

            return reconciled, observed.deliver(message)
        case Order.AT_ONCE_NOTIFICATION_OWNS:
            return _reconcile_inside_notification(
                observed, first_path, message, claim_occurrence
            )
        case Order.AT_ONCE_RECONCILE_OWNS:
            return _notification_inside_reconcile(
                observed, first_path, message, claim_occurrence
            )


def _reconcile_inside_notification(
    observed: ObservedWorld,
    first_path: ObservedWorld,
    message: SqsMessage,
    claim_occurrence: int,
) -> tuple[Delivery, Reconciled]:
    nested = Nested[Reconciled]()
    observed.world.when(
        PortCall.RECEIPTS_CLAIM,
        nested.capture(observed.reconcile),
        timing=CrashTiming.AFTER,
        occurrence=claim_occurrence,
    )
    first = first_path.deliver(message)

    return first, nested.single


def _notification_inside_reconcile(
    observed: ObservedWorld,
    first_path: ObservedWorld,
    message: SqsMessage,
    claim_occurrence: int,
) -> tuple[Reconciled, Delivery]:
    nested = Nested[Delivery]()
    observed.world.when(
        PortCall.RECEIPTS_CLAIM,
        nested.capture(lambda: observed.deliver(message)),
        timing=CrashTiming.AFTER,
        occurrence=claim_occurrence,
    )
    first = first_path.reconcile()

    return first, nested.single
