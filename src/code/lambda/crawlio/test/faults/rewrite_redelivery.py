from collections.abc import Callable
from dataclasses import dataclass

from crawlio.adapters.faults.crash_plan import CrashPlan
from crawlio.domain.object_events import ObjectEvent

from .crash_harness import Worker, settle
from .rewrite_fault_matrix import RewrittenLake

Batches = tuple[tuple[ObjectEvent, ...], ...]


@dataclass(frozen=True, slots=True)
class Redelivery:
    name: str
    batches: Callable[[ObjectEvent, ObjectEvent], Batches]
    stale_notification_settles_first: bool = False


REDELIVERIES = (
    Redelivery("stale-with-rewrite", lambda stale, rewrite: ((stale, rewrite),)),
    Redelivery("rewrite-with-stale", lambda stale, rewrite: ((rewrite, stale),)),
    Redelivery(
        "stale-then-rewrite", lambda stale, rewrite: ((stale,), (rewrite,)), True
    ),
    Redelivery("rewrite-then-stale", lambda stale, rewrite: ((rewrite,), (stale,))),
)
REWRITE_THEN_STALE = REDELIVERIES[3]


def redeliver_after_crash(
    run: RewrittenLake, plan: CrashPlan, redelivery: Redelivery
) -> None:
    Worker.over(run.lake, run.contract, plan).run(run.events)
    for batch in redelivery.batches(run.stale, run.events[0]):
        settle(run.lake, run.contract, batch, CrashPlan())
