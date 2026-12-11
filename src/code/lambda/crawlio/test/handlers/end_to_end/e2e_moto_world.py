from collections.abc import Collection, Mapping

from crawlio.adapters.aws.dynamo_state_store import RUN_KEY_PREFIX, RUN_SORT_KEY
from crawlio.adapters.memory.clock import ManualClock
from crawlio.config.document import CrawlioConfig
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.state import ChangeRecord, ObjectReceipts, RunRecord
from crawlio.handlers.aws_runtime import AwsClients, AwsPorts
from crawlio.handlers.ingest import BatchResponse, SqsBatchIngest
from crawlio.handlers.reconcile import ReconcileHandlers
from crawlio.handlers.runtime import CrawlioRuntime, RuntimePorts

from ..aws_fixtures import (
    ARCHIVE_PREFIX,
    BusInbox,
    MotoLake,
    new_session,
    runtime_settings,
)
from ..runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    DATABASE,
    NOW,
    parse_config,
)
from .e2e_notifications import (
    MessageIds,
    S3Write,
    SequencerClock,
    SqsMessage,
    Wrap,
    notification_body,
    sqs_event_of,
)
from .e2e_observation import PublishJournal
from .e2e_ports import journaled
from .e2e_reconcile_driver import ExecutionNumbers, ReconcileDriver, ReconcileRun
from .e2e_snapshots import (
    change_records,
    partition_available_ids_for,
    receipts_for,
    run_record,
)


class MotoWorld:
    def __init__(self, config: CrawlioConfig, lake: MotoLake, inbox: BusInbox) -> None:
        self._config = config
        self._lake = lake
        self._inbox = inbox
        self._settings = runtime_settings()
        self._clock = ManualClock(NOW)
        self._journal = PublishJournal()
        self._sequencers = SequencerClock()
        self._message_ids = MessageIds()
        self._executions = ExecutionNumbers()
        self._ports = self._aws_ports()

    @classmethod
    def create(cls, document: Mapping[str, object]) -> MotoWorld:
        session = new_session()
        lake = MotoLake.create(session, runtime_settings())
        inbox = BusInbox.create(session, BUS_NAME)

        return cls(parse_config(document), lake, inbox)

    @property
    def lake(self) -> MotoLake:
        return self._lake

    def put(self, key: ObjectKey, body: bytes) -> S3Write:
        self._lake.s3.put_object(Bucket=key.bucket, Key=key.key, Body=body)
        stored = self._lake.s3.head_object(Bucket=key.bucket, Key=key.key)
        version = ObjectVersion(key, stored["ContentLength"], stored["ETag"])

        return S3Write(key, version, self._sequencers.next_sequencer())

    def message(self, write: S3Write, wrap: Wrap = Wrap.DIRECT) -> SqsMessage:
        return self.raw_message(notification_body(write, wrap))

    def raw_message(self, body: str) -> SqsMessage:
        return SqsMessage(self._message_ids.next_id(), body)

    def deliver(self, *messages: SqsMessage) -> BatchResponse:
        return SqsBatchIngest(self.runtime()).handle(sqs_event_of(messages))

    def ingest(self, *writes: S3Write, wrap: Wrap = Wrap.DIRECT) -> BatchResponse:
        return self.deliver(*(self.message(write, wrap) for write in writes))

    def reconcile(
        self,
        *,
        apply: bool = True,
        scope: str = "all",
        tables: Collection[str] | None = None,
    ) -> ReconcileRun:
        driver = ReconcileDriver(
            lambda: ReconcileHandlers(self.runtime()),
            self._ports.archive,
            self._clock,
            self._executions,
        )

        return driver.run(apply=apply, scope=scope, tables=tables)

    def runtime(self, dry_run: bool = False) -> CrawlioRuntime:
        return CrawlioRuntime(self._config, self._ports, dry_run, CRAWLIO_VERSION)

    def published(self) -> tuple[Envelope, ...]:
        return tuple(entry.envelope for entry in self._journal.entries)

    def bus_envelope_ids(self) -> list[str]:
        return self._inbox.delivered_envelope_ids()

    def partition_available_ids_for(self, key: ObjectKey) -> tuple[str, ...]:
        return partition_available_ids_for(self._journal.entries, key)

    def receipts_for(self, key: ObjectKey) -> ObjectReceipts:
        return receipts_for(self._ports.receipts, key)

    def change_records(self, table: TableRef) -> tuple[ChangeRecord, ...]:
        return change_records(self._ports.state, table)

    def run_record(self, run_id: str) -> RunRecord | None:
        return run_record(self._ports.state, run_id)

    def run_item(self, run_id: str) -> Mapping[str, object] | None:
        state_table = self._lake.dynamodb.Table(self._settings.state_table)
        key = {"pk": f"{RUN_KEY_PREFIX}{run_id}", "sk": RUN_SORT_KEY}

        return state_table.get_item(Key=key).get("Item")

    def glue_partition_values(self, table: str) -> list[tuple[str, ...]]:
        response = self._lake.glue.get_partitions(
            DatabaseName=DATABASE, TableName=table
        )

        return sorted(tuple(item.get("Values", [])) for item in response["Partitions"])

    def glue_table_version_count(self, table: str) -> int:
        response = self._lake.glue.get_table_versions(
            DatabaseName=DATABASE, TableName=table
        )

        return len(response["TableVersions"])

    def glue_column_types(self, table: str) -> dict[str, str]:
        description = self._lake.glue.get_table(DatabaseName=DATABASE, Name=table)
        columns = description["Table"].get("StorageDescriptor", {}).get("Columns", [])

        return {column["Name"]: column["Type"] for column in columns}

    def archived_keys(self) -> list[str]:
        listing = self._lake.s3.list_objects_v2(Bucket=BUCKET, Prefix=ARCHIVE_PREFIX)

        return [item["Key"] for item in listing.get("Contents", [])]

    def _aws_ports(self) -> RuntimePorts:
        clients = AwsClients.from_session(new_session())
        ports = AwsPorts(clients, self._settings, self._clock).ports()

        return journaled(ports, self._journal)
