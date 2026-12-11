import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashTiming,
    Point,
    PortCall,
    SimulatedCrash,
)
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.object_store import sha256_checksum_of
from crawlio.config.document import CrawlioConfig
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.state import ChangeRecord, ObjectReceipts, RunRecord
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.reconcile import ReconcileHandlers
from crawlio.handlers.runtime import INGEST_LEASE, CrawlioRuntime, RuntimePorts

from ..runtime_fixtures import BUCKET, CRAWLIO_VERSION, NOW, parse_config
from .e2e_cli import CliResult, WorldCliEnvironment, run_cli
from .e2e_notifications import (
    Deliverable,
    MessageIds,
    S3Write,
    SequencerClock,
    SqsMessage,
    Wrap,
    notification_body,
    sqs_event_of,
)
from .e2e_observation import (
    ObservedCall,
    PortHook,
    PortObserver,
    PublishedEnvelope,
    PublishJournal,
)
from .e2e_ports import journaled, observed, with_faults
from .e2e_reconcile_driver import ExecutionNumbers, ReconcileDriver, ReconcileRun
from .e2e_snapshots import (
    CatalogSnapshot,
    catalog_snapshot,
    change_records,
    partition_available_ids_for,
    partition_available_publications_for,
    receipts_for,
    run_record,
    table_version_count,
)

CONFIG_OBJECT_KEY = ObjectKey(BUCKET, "config/crawlio.config.json")
DEFAULT_MAX_DELIVERIES = 10
DEFAULT_REDELIVERY_DELAY = INGEST_LEASE + timedelta(minutes=1)

ConfigInput = Mapping[str, object] | CrawlioConfig


@dataclass(frozen=True, slots=True)
class Settlement:
    crashes: int
    responses: tuple[BatchResponse, ...]

    @property
    def deliveries(self) -> int:
        return self.crashes + len(self.responses)


@dataclass(frozen=True, slots=True)
class WorldFamily:
    memory: InMemoryPorts
    observer: PortObserver
    journal: PublishJournal
    sequencers: SequencerClock
    message_ids: MessageIds
    executions: ExecutionNumbers

    @classmethod
    def fresh(cls, versioned: bool) -> WorldFamily:
        memory = InMemoryPorts(ManualClock(NOW), versioned_objects=versioned)

        return cls(
            memory,
            PortObserver(),
            PublishJournal(),
            SequencerClock(),
            MessageIds(),
            ExecutionNumbers(),
        )


def config_of(config: ConfigInput) -> CrawlioConfig:
    return config if isinstance(config, CrawlioConfig) else parse_config(config)


class CrawlioWorld:
    def __init__(
        self,
        family: WorldFamily,
        config: CrawlioConfig,
        has_config_object: bool,
        crash_plan: CrashPlan | None = None,
    ) -> None:
        self._family = family
        self._config = config
        self._has_config_object = has_config_object
        self._crash_plan = crash_plan

    @classmethod
    def memory(
        cls,
        config: ConfigInput,
        *,
        versioned: bool = False,
        crash_plan: CrashPlan | None = None,
    ) -> CrawlioWorld:
        family = WorldFamily.fresh(versioned)
        world = cls(family, config_of(config), False, crash_plan)

        return world.with_config(config)

    def with_config(self, config: ConfigInput) -> CrawlioWorld:
        if isinstance(config, CrawlioConfig):
            return CrawlioWorld(self._family, config, False, self._crash_plan)
        self._family.memory.objects.put(CONFIG_OBJECT_KEY, json.dumps(config).encode())

        return CrawlioWorld(self._family, parse_config(config), True, self._crash_plan)

    def with_crashes(self, *points: Point) -> CrawlioWorld:
        return CrawlioWorld(
            self._family, self._config, self._has_config_object, CrashPlan(*points)
        )

    @property
    def crash_plan(self) -> CrashPlan | None:
        return self._crash_plan

    @property
    def stores(self) -> InMemoryPorts:
        return self._family.memory

    @property
    def config(self) -> CrawlioConfig:
        return self._config

    @property
    def config_uri(self) -> str:
        if not self._has_config_object:
            raise ValueError(
                "this world was built from a parsed config, not a document"
            )

        return CONFIG_OBJECT_KEY.uri

    def put(
        self, key: ObjectKey, body: bytes, *, checksum_sha256: bool = False
    ) -> S3Write:
        checksum = sha256_checksum_of(body) if checksum_sha256 else None
        version = self._family.memory.objects.put(key, body, checksum)

        return S3Write(key, version, self._family.sequencers.next_sequencer())

    def delete(self, key: ObjectKey) -> S3Write:
        self._family.memory.objects.delete(key)

        return S3Write(key, None, self._family.sequencers.next_sequencer())

    def advance(self, delta: timedelta) -> None:
        self._family.memory.clock.advance(delta)

    def message(self, write: S3Write, wrap: Wrap | str = Wrap.DIRECT) -> SqsMessage:
        body = notification_body(write, Wrap(wrap))

        return SqsMessage(self._family.message_ids.next_id(), body)

    def deliver(
        self, *items: Deliverable, wrap: Wrap | str = Wrap.DIRECT
    ) -> BatchResponse:
        return self._handle(self._messages_of(items, wrap))

    def deliver_until_settled(
        self,
        *items: Deliverable,
        wrap: Wrap | str = Wrap.DIRECT,
        max_deliveries: int = DEFAULT_MAX_DELIVERIES,
        redelivery_delay: timedelta = DEFAULT_REDELIVERY_DELAY,
    ) -> Settlement:
        pending = self._messages_of(items, wrap)
        log = _SettlementLog()
        while pending:
            log.require_below(max_deliveries, len(pending))
            pending = self._attempt(pending, log)
            self.advance(redelivery_delay)

        return log.finished()

    def reconcile(
        self,
        *,
        apply: bool = True,
        scope: str = "recent",
        tables: Collection[str] | None = None,
        tolerated_failure_percentage: int = 0,
    ) -> ReconcileRun:
        family = self._family
        driver = ReconcileDriver(
            lambda: ReconcileHandlers(self.runtime()),
            family.memory.archive,
            family.memory.clock,
            family.executions,
            tolerated_failure_percentage,
        )

        return driver.run(apply=apply, scope=scope, tables=tables)

    def cli(self, *argv: str) -> CliResult:
        return run_cli(WorldCliEnvironment(self._family.memory, self.ports), *argv)

    def when(
        self,
        call: ObservedCall,
        run: PortHook,
        *,
        timing: CrashTiming = CrashTiming.BEFORE,
        occurrence: int = 1,
    ) -> None:
        self._family.observer.when(call, run, timing, occurrence)

    def ports(self) -> RuntimePorts:
        ports = journaled(self._family.memory.ports(), self._family.journal)
        if self._crash_plan is not None:
            ports = with_faults(ports, self._crash_plan)

        return observed(ports, self._family.observer)

    def runtime(self, dry_run: bool = False) -> CrawlioRuntime:
        return CrawlioRuntime(self._config, self.ports(), dry_run, CRAWLIO_VERSION)

    def reset_counters(self) -> None:
        self._family.observer.reset()

    def calls(self) -> tuple[PortCall, ...]:
        return self._family.observer.calls

    def calls_to(self, call: PortCall) -> int:
        return self._family.observer.calls_to(call)

    def catalog_writes(self) -> int:
        return self._family.observer.catalog_writes

    def s3_reads(self) -> int:
        return self._family.observer.s3_reads

    def byte_range_reads(self) -> int:
        return self._family.observer.byte_range_reads

    def catalog_snapshot(self) -> CatalogSnapshot:
        return catalog_snapshot(self._family.memory.catalog, self.table_refs())

    def table_refs(self) -> tuple[TableRef, ...]:
        contracts = self.runtime().registry.contracts

        return tuple(TableRef(item.database, item.name) for item in contracts)

    def table_version_count(self, table: TableRef) -> int:
        return table_version_count(self._family.memory.catalog, table)

    def publications(self) -> tuple[PublishedEnvelope, ...]:
        return self._family.journal.entries

    def published(self) -> tuple[Envelope, ...]:
        return tuple(entry.envelope for entry in self.publications())

    def partition_available_ids_for(self, key: ObjectKey) -> tuple[str, ...]:
        return partition_available_ids_for(self.publications(), key)

    def partition_available_publications_for(self, key: ObjectKey) -> tuple[str, ...]:
        return partition_available_publications_for(self.publications(), key)

    def receipts_for(self, key: ObjectKey) -> ObjectReceipts:
        return receipts_for(self._family.memory.receipts, key)

    def change_records(self, table: TableRef) -> tuple[ChangeRecord, ...]:
        return change_records(self._family.memory.state, table)

    def run_record(self, run_id: str) -> RunRecord | None:
        return run_record(self._family.memory.state, run_id)

    def _messages_of(
        self, items: Sequence[Deliverable], wrap: Wrap | str
    ) -> list[SqsMessage]:
        return [
            self.message(item, wrap) if isinstance(item, S3Write) else item
            for item in items
        ]

    def _handle(self, messages: Sequence[SqsMessage]) -> BatchResponse:
        return SqsBatchIngest(self.runtime()).handle(sqs_event_of(messages))

    def _attempt(
        self, messages: Sequence[SqsMessage], log: _SettlementLog
    ) -> list[SqsMessage]:
        try:
            response = self._handle(messages)
        except SimulatedCrash:
            log.crashes += 1

            return [message.redelivered for message in messages]
        log.responses.append(response)
        failed = {item["itemIdentifier"] for item in response["batchItemFailures"]}

        return [m.redelivered for m in messages if m.message_id in failed]


@dataclass(slots=True)
class _SettlementLog:
    crashes: int = 0
    responses: list[BatchResponse] = field(default_factory=list)

    @property
    def deliveries(self) -> int:
        return self.crashes + len(self.responses)

    def require_below(self, limit: int, pending: int) -> None:
        if self.deliveries >= limit:
            raise AssertionError(
                f"{pending} messages unsettled after {limit} deliveries"
            )

    def finished(self) -> Settlement:
        return Settlement(self.crashes, tuple(self.responses))
