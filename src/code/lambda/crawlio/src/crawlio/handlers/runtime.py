import logging
from dataclasses import dataclass
from datetime import timedelta

from crawlio.application.event_delivery import EventDelivery
from crawlio.application.explain import Explainer
from crawlio.application.ingest import DEFAULT_LEASE, IngestService
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_registrar import PartitionRegistrar
from crawlio.application.partition_removal import PartitionRemoval
from crawlio.application.partition_repair import PartitionRepair
from crawlio.application.readmission import Readmission
from crawlio.application.reconcile import ReconcilePlanner
from crawlio.application.rollback import RollbackService
from crawlio.application.schema_committer import SchemaCommitter
from crawlio.application.schema_refresh import SchemaRefresh
from crawlio.application.sink_router import SinkRouter
from crawlio.application.sinks_from_config import (
    EventBridgeSinkFactory,
    LogSinkFactory,
    SinkRoutesFromConfig,
)
from crawlio.application.state_comparison import StateCatalogComparison
from crawlio.application.table_cache import TableCache
from crawlio.application.versions import VersionPruner
from crawlio.config.contracts import ContractBuilder
from crawlio.config.document import CrawlioConfig
from crawlio.config.registry import ContractRegistry
from crawlio.domain.events import EnvelopeFactory
from crawlio.formats.parquet import FooterDecoder
from crawlio.handlers.queue_visibility import QueueVisibilities
from crawlio.ports.archive import Archive
from crawlio.ports.catalog import Catalog
from crawlio.ports.clock import Clock
from crawlio.ports.object_store import ObjectStore
from crawlio.ports.receipt_store import ReceiptStore
from crawlio.ports.state_store import StateStore
from crawlio.ports.table_versions import TableVersions

LOGGER = logging.getLogger(__name__)
SINK_FAILURE_MESSAGE = "event sink failed"
INGEST_LEASE = DEFAULT_LEASE


@dataclass(frozen=True, slots=True)
class RuntimePorts:
    catalog: Catalog
    objects: ObjectStore
    state: StateStore
    receipts: ReceiptStore
    archive: Archive
    table_versions: TableVersions
    clock: Clock
    footer_decoder: FooterDecoder
    queues: QueueVisibilities
    log_sink: LogSinkFactory
    eventbridge_sink: EventBridgeSinkFactory


class SinkFailureWarning:
    def __call__(self, sink_name: str, error: Exception) -> None:
        LOGGER.warning(
            SINK_FAILURE_MESSAGE,
            extra={"sink": sink_name, "error": str(error)},
            exc_info=error,
        )


@dataclass(frozen=True, slots=True)
class _BuildingBlocks:
    registry: ContractRegistry
    owned: OwnedCatalog
    tables: TableCache
    inspectors: InspectorFactory
    contents: PartitionContents
    committer: SchemaCommitter
    registrar: PartitionRegistrar
    removal: PartitionRemoval
    router: SinkRouter
    envelopes: EnvelopeFactory

    @classmethod
    def assemble(
        cls, config: CrawlioConfig, ports: RuntimePorts, crawlio_version: str
    ) -> _BuildingBlocks:
        registry = ContractRegistry(ContractBuilder().build(config))
        owned = OwnedCatalog(ports.catalog, config.deployment)
        tables = TableCache(owned)
        contents = PartitionContents(ports.objects, registry)
        state, clock = ports.state, ports.clock

        return cls(
            registry=registry,
            owned=owned,
            tables=tables,
            inspectors=InspectorFactory(ports.footer_decoder),
            contents=contents,
            committer=SchemaCommitter(owned, tables, state, ports.archive, clock),
            registrar=PartitionRegistrar(owned, state, clock),
            removal=PartitionRemoval(registry, owned, contents, state, clock),
            router=cls._router_from(config, ports),
            envelopes=EnvelopeFactory(config.deployment, crawlio_version),
        )

    @staticmethod
    def _router_from(config: CrawlioConfig, ports: RuntimePorts) -> SinkRouter:
        routes = SinkRoutesFromConfig(ports.log_sink, ports.eventbridge_sink)

        return routes.router(config.sinks, on_sink_failure=SinkFailureWarning())


@dataclass(frozen=True, slots=True)
class _Services:
    ingest: IngestService
    planner: ReconcilePlanner
    repair: PartitionRepair
    explainer: Explainer
    pruner: VersionPruner
    rollback: RollbackService
    refresh: SchemaRefresh
    readmission: Readmission
    comparison: StateCatalogComparison

    @classmethod
    def assemble(cls, blocks: _BuildingBlocks, ports: RuntimePorts) -> _Services:
        ingest = cls._ingest_from(blocks, ports)

        return cls(
            ingest=ingest,
            planner=cls._planner_from(blocks, ports),
            repair=cls._repair_from(blocks, ports),
            explainer=Explainer(
                blocks.registry, ports.objects, blocks.inspectors, blocks.owned
            ),
            pruner=VersionPruner(ports.table_versions, ports.archive),
            rollback=RollbackService(
                blocks.registry,
                blocks.owned,
                ports.state,
                ports.archive,
                EventDelivery(blocks.router, blocks.envelopes),
                ports.clock,
            ),
            refresh=cls._refresh_from(blocks, ports),
            readmission=Readmission(ports.receipts, ingest, ports.clock),
            comparison=StateCatalogComparison(blocks.owned, ports.state),
        )

    @staticmethod
    def _refresh_from(blocks: _BuildingBlocks, ports: RuntimePorts) -> SchemaRefresh:
        return SchemaRefresh(
            blocks.registry,
            blocks.owned,
            ports.objects,
            ports.receipts,
            ObjectIntegrity(ports.objects, blocks.inspectors),
            blocks.committer,
            EventDelivery(blocks.router, blocks.envelopes),
        )

    @staticmethod
    def _ingest_from(blocks: _BuildingBlocks, ports: RuntimePorts) -> IngestService:
        return IngestService(
            blocks.registry,
            ports.receipts,
            ports.objects,
            blocks.inspectors,
            blocks.tables,
            blocks.committer,
            blocks.registrar,
            blocks.removal,
            blocks.router,
            blocks.envelopes,
            ports.clock,
            lease=INGEST_LEASE,
        )

    @staticmethod
    def _planner_from(blocks: _BuildingBlocks, ports: RuntimePorts) -> ReconcilePlanner:
        return ReconcilePlanner(
            blocks.owned, ports.objects, blocks.contents, ports.state, ports.clock
        )

    @staticmethod
    def _repair_from(blocks: _BuildingBlocks, ports: RuntimePorts) -> PartitionRepair:
        return PartitionRepair(
            blocks.registry,
            ports.objects,
            blocks.contents,
            blocks.inspectors,
            blocks.committer,
            blocks.registrar,
            blocks.owned,
            ports.state,
            blocks.router,
            blocks.envelopes,
            ports.clock,
        )


class CrawlioRuntime:
    def __init__(
        self,
        config: CrawlioConfig,
        ports: RuntimePorts,
        dry_run: bool,
        crawlio_version: str,
    ) -> None:
        blocks = _BuildingBlocks.assemble(config, ports, crawlio_version)
        self._config = config
        self._ports = ports
        self._dry_run = dry_run
        self._registry = blocks.registry
        self._tables = blocks.tables
        self._services = _Services.assemble(blocks, ports)

    @property
    def config(self) -> CrawlioConfig:
        return self._config

    @property
    def registry(self) -> ContractRegistry:
        return self._registry

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @property
    def state(self) -> StateStore:
        return self._ports.state

    @property
    def archive(self) -> Archive:
        return self._ports.archive

    @property
    def clock(self) -> Clock:
        return self._ports.clock

    @property
    def queues(self) -> QueueVisibilities:
        return self._ports.queues

    @property
    def ingest_lease(self) -> timedelta:
        return INGEST_LEASE

    @property
    def ingest(self) -> IngestService:
        return self._services.ingest

    @property
    def planner(self) -> ReconcilePlanner:
        return self._services.planner

    @property
    def repair(self) -> PartitionRepair:
        return self._services.repair

    @property
    def explainer(self) -> Explainer:
        return self._services.explainer

    @property
    def pruner(self) -> VersionPruner:
        return self._services.pruner

    @property
    def rollback(self) -> RollbackService:
        return self._services.rollback

    @property
    def refresh(self) -> SchemaRefresh:
        return self._services.refresh

    @property
    def readmission(self) -> Readmission:
        return self._services.readmission

    @property
    def comparison(self) -> StateCatalogComparison:
        return self._services.comparison

    def start_invocation(self) -> None:
        self._tables.clear()
