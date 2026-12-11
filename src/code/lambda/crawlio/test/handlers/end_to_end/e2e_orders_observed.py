import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import pytest
from crawlio.handlers.ingest import BATCH_HANDLED_MESSAGE

from .e2e_notifications import Deliverable
from .e2e_observation import GLUE_CALLS
from .e2e_reconcile_driver import ReconcileRun
from .e2e_world import CrawlioWorld

INGEST_LOGGER = "crawlio.handlers.ingest"
REGISTERED = "registered"
RETRY = "retry"
DUPLICATE = "duplicate"
BUSY = "busy"
SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class Spent:
    catalog_writes: int
    s3_reads: int
    glue_calls: int
    published: int
    inspections: int


IDLE = Spent(catalog_writes=0, s3_reads=0, glue_calls=0, published=0, inspections=0)


@dataclass(frozen=True, slots=True)
class Delivery:
    failed_ids: tuple[str, ...]
    outcomes: Mapping[str, int]
    spent: Spent

    @property
    def registered(self) -> bool:
        return self.outcomes.get(REGISTERED, 0) > 0

    @property
    def declined(self) -> bool:
        return bool(self.outcomes) and set(self.outcomes) <= {DUPLICATE, BUSY}


@dataclass(frozen=True, slots=True)
class Reconciled:
    run: ReconcileRun
    spent: Spent

    @property
    def outcomes(self) -> Counter[str]:
        return self.run.outcomes

    @property
    def registered(self) -> bool:
        return self.outcomes[REGISTERED] > 0

    @property
    def declined(self) -> bool:
        return bool(self.run.tables) and all(
            table.summary["status"] == "succeeded" and not table.failures
            for table in self.run.tables
        )


class IngestLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=INGEST_LOGGER)
        self._caplog = caplog

    @property
    def batch_count(self) -> int:
        return len(self._batches())

    def outcomes_after(self, batch_count: int) -> Mapping[str, int]:
        handled = self._batches()[batch_count:]
        if not handled:
            return {}

        return self._outcomes_of(handled[-1])

    def _batches(self) -> list[logging.LogRecord]:
        return [
            record
            for record in self._caplog.records
            if record.name == INGEST_LOGGER
            and record.getMessage() == BATCH_HANDLED_MESSAGE
        ]

    @staticmethod
    def _outcomes_of(record: logging.LogRecord) -> Mapping[str, int]:
        counts = vars(record)["outcomes"]
        assert isinstance(counts, dict)

        return {str(outcome): int(count) for outcome, count in counts.items()}


class _Meter:
    def __init__(self, world: CrawlioWorld) -> None:
        self._world = world
        self._calls = len(world.calls())
        self._catalog_writes = world.catalog_writes()
        self._s3_reads = world.s3_reads()
        self._published = len(world.publications())
        self._byte_range_reads = world.byte_range_reads()

    def spent(self) -> Spent:
        glue_calls = sum(
            call in GLUE_CALLS for call in self._world.calls()[self._calls :]
        )

        return Spent(
            catalog_writes=self._world.catalog_writes() - self._catalog_writes,
            s3_reads=self._world.s3_reads() - self._s3_reads,
            glue_calls=glue_calls,
            published=len(self._world.publications()) - self._published,
            inspections=self._world.byte_range_reads() - self._byte_range_reads,
        )


class ObservedWorld:
    def __init__(self, world: CrawlioWorld, log: IngestLog) -> None:
        self._world = world
        self._log = log

    @property
    def world(self) -> CrawlioWorld:
        return self._world

    def deliver(self, *items: Deliverable) -> Delivery:
        batches_before = self._log.batch_count
        meter = _Meter(self._world)
        response = self._world.deliver(*items)
        failed = tuple(
            failure["itemIdentifier"] for failure in response["batchItemFailures"]
        )

        return Delivery(failed, self._log.outcomes_after(batches_before), meter.spent())

    def reconcile(self, scope: str = "recent") -> Reconciled:
        meter = _Meter(self._world)
        run = self._world.reconcile(scope=scope)

        return Reconciled(run, meter.spent())


class Nested[T]:
    def __init__(self) -> None:
        self._results: list[T] = []

    def capture(self, produce: Callable[[], T]) -> Callable[[], None]:
        def run() -> None:
            self._results.append(produce())

        return run

    @property
    def ran(self) -> bool:
        return bool(self._results)

    @property
    def single(self) -> T:
        assert self._results, "the second path never ran inside the first path's claim"
        [result] = self._results

        return result
