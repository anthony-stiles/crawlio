from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.message_visibility import InMemoryMessageVisibility
from crawlio.adapters.memory.object_store import InMemoryObjectStore
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.adapters.memory.table_versions import InMemoryTableVersions
from crawlio.config.document import (
    CrawlioConfig,
    EventBridgeSinkConfig,
    LogSinkConfig,
)
from crawlio.domain.layout import S3Location
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts

DEFAULT_ARCHIVE_LOCATION = S3Location("example-lake", "crawlio-archive/")
DEFAULT_CRAWLIO_VERSION = "0.0.0-test"
LOG_SINK_NAME = "log"


class InMemoryQueues:
    def __init__(self, visibility: InMemoryMessageVisibility) -> None:
        self._visibility = visibility
        self.queue_arns_asked: list[str] = []

    def visibility_for(self, queue_arn: str) -> InMemoryMessageVisibility:
        self.queue_arns_asked.append(queue_arn)

        return self._visibility


class InMemoryPorts:
    def __init__(
        self,
        clock: ManualClock,
        archive_location: S3Location = DEFAULT_ARCHIVE_LOCATION,
        versioned_objects: bool = False,
    ) -> None:
        self.clock = clock
        self.catalog = InMemoryCatalog()
        self.objects = InMemoryObjectStore(versioned=versioned_objects, clock=clock)
        self.state = InMemoryStateStore()
        self.receipts = InMemoryReceiptStore(clock)
        self.archive = InMemoryArchive(archive_location)
        self.table_versions = InMemoryTableVersions(clock)
        self.visibility = InMemoryMessageVisibility()
        self.queues = InMemoryQueues(self.visibility)
        self.log = RecordingSink(LOG_SINK_NAME)
        self._buses: dict[str, RecordingSink] = {}

    def log_sink(self, _config: LogSinkConfig) -> RecordingSink:
        return self.log

    def eventbridge_sink(self, config: EventBridgeSinkConfig) -> RecordingSink:
        return self.bus(config.bus_name)

    def bus(self, bus_name: str) -> RecordingSink:
        if bus_name not in self._buses:
            self._buses[bus_name] = RecordingSink(f"eventbridge:{bus_name}")

        return self._buses[bus_name]

    def ports(self) -> RuntimePorts:
        return RuntimePorts(
            catalog=self.catalog,
            objects=self.objects,
            state=self.state,
            receipts=self.receipts,
            archive=self.archive,
            table_versions=self.table_versions,
            clock=self.clock,
            footer_decoder=PyArrowFooterDecoder(),
            queues=self.queues,
            log_sink=self.log_sink,
            eventbridge_sink=self.eventbridge_sink,
        )

    def runtime(
        self,
        config: CrawlioConfig,
        dry_run: bool = False,
        crawlio_version: str = DEFAULT_CRAWLIO_VERSION,
    ) -> CrawlioRuntime:
        return CrawlioRuntime(config, self.ports(), dry_run, crawlio_version)
