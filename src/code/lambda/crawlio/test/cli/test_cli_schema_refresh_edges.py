from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.ingest_work import IngestOutcome
from crawlio.cli.environment import CliEnvironment, CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    Claim,
    Receipt,
    ReceiptStatus,
)
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import INGEST_LEASE, RuntimePorts
from crawlio.ports.catalog import NotOwned
from crawlio.ports.clock import Clock
from crawlio.ports.errors import OperatorActionRequired, TransientError
from crawlio.ports.event_sink import PublishResult

from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    RATES,
    build_runtime,
    change_schema_outside_crawlio,
    config_document,
    create_inventory_table,
    created_event,
    event_bus_sink,
    inventory_key,
    inventory_parquet,
    inventory_with_numeric_name_parquet,
    inventory_with_quantity_parquet,
    log_sink,
    new_memory_ports,
    parse_config,
    put_inventory_object,
    table_entry,
    with_event_bus_sink,
)
from .cli_fixtures import (
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    UNKNOWN_TABLE_ARGUMENT,
    CliRun,
    memory_environment,
    put_config_object,
    resourced_environment,
    run_cli,
    write_config,
)

STRICT = {"preset": "strict"}
FOREIGN_DEPLOYMENT = "other-prod"
ONE_MINUTE = timedelta(minutes=1)
PAST_THE_LEASE = INGEST_LEASE + ONE_MINUTE
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
REFUSAL_PREFIX = "crawlio schema refresh: "
FIRST_FILE = "quantity-1.parquet"
SECOND_FILE = "quantity-2.parquet"
PLAIN_FILE = "plain.parquet"
BLOCKED_FILE = "bad.parquet"
FIRST_URI = inventory_key(FIRST_FILE).uri
SECOND_URI = inventory_key(SECOND_FILE).uri
PLAIN_URI = inventory_key(PLAIN_FILE).uri
BLOCKED_URI = inventory_key(BLOCKED_FILE).uri
GERMAN_SECOND_URI = inventory_key(SECOND_FILE, "de").uri
FIRST_OBJECT_KEY = inventory_key(FIRST_FILE).key
SECOND_OBJECT_KEY = inventory_key(SECOND_FILE).key
FROM_FIRST = ("--from", FIRST_URI)
FROM_BOTH = ("--from", FIRST_URI, SECOND_URI)
FROM_ACROSS_REGIONS = ("--from", FIRST_URI, GERMAN_SECOND_URI)
FROM_PLAIN = ("--from", PLAIN_URI)
FROM_BLOCKED = ("--from", BLOCKED_URI)
LATEST_ONE = ("--latest", "1")
LATEST_TWO = ("--latest", "2")
APPLY = ("--apply",)
APPLY_AND_READMIT = ("--apply", "--readmit")
TABLE_LINE = f"table: {TABLE_ARGUMENT}"
MERGE_LINE = "  apply: column_added quantity (- -> int)"
TARGET_WITH_QUANTITY = "target: id bigint, name string, quantity int"
NOTHING_TO_READMIT = "nothing to readmit"
NOT_READMITTED_YET = "not readmitted yet; rerun with --apply --readmit"
ONE_NOT_READMITTED = f"1 object is {NOT_READMITTED_YET}"
TWO_NOT_READMITTED = f"2 objects are {NOT_READMITTED_YET}"
NO_FILE_REFUSAL = f"no file can be merged into {TABLE_ARGUMENT}"
EVERY_MODE = [
    pytest.param((), id="dry-run"),
    pytest.param(("--readmit",), id="dry-run-with-readmit"),
    pytest.param(("--apply",), id="apply"),
    pytest.param(("--apply", "--readmit"), id="apply-with-readmit"),
]
DRY_RUNS = [
    pytest.param((), id="dry-run"),
    pytest.param(("--readmit",), id="dry-run-with-readmit"),
]
EVERY_SOURCE = [
    pytest.param(FROM_BOTH, id="from"),
    pytest.param(LATEST_TWO, id="latest"),
]
EVERY_FORMAT = [
    pytest.param((), id="text"),
    pytest.param(("--json",), id="json"),
]


class ProcessDied(BaseException):
    pass


@dataclass(frozen=True, slots=True)
class Observed:
    table: CatalogTable | None
    partitions: tuple[CatalogPartition, ...]
    changes: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]
    quarantined: tuple[ObjectVersion, ...]
    committed: tuple[ObjectVersion, ...]
    reopened: tuple[ObjectVersion, ...]


class SabotagedReceipts(InMemoryReceiptStore):
    def __init__(self, clock: Clock) -> None:
        super().__init__(clock)
        self.claims_before_death: int | None = None
        self.is_dying_on_completion = False
        self.reopens_before_outage: int | None = None

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        if self.claims_before_death == 0:
            raise ProcessDied
        if self.claims_before_death is not None:
            self.claims_before_death -= 1

        return super().claim(version, lease)

    def complete(self, claim: Claim, receipt: Receipt) -> None:
        if self.is_dying_on_completion:
            raise ProcessDied
        super().complete(claim, receipt)

    def reopen(self, version: ObjectVersion) -> bool:
        if self.reopens_before_outage == 0:
            raise TransientError("reopen", "ThrottlingException")
        if self.reopens_before_outage is not None:
            self.reopens_before_outage -= 1

        return super().reopen(version)


class SabotagedCatalog(InMemoryCatalog):
    def __init__(self) -> None:
        super().__init__()
        self.partition_writes_before_throttle: int | None = None
        self.is_refusing_partition_writes = False
        self.is_throttling_schema_updates = False
        self.has_lost_ownership = False

    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        if self.partition_writes_before_throttle == 0:
            raise TransientError("create_partitions", "ThrottlingException")
        if self.partition_writes_before_throttle is not None:
            self.partition_writes_before_throttle -= 1
        if self.is_refusing_partition_writes:
            raise OperatorActionRequired("create_partitions", "AccessDeniedException")
        super().create_partitions(table, partitions)

    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        if self.is_throttling_schema_updates:
            raise TransientError("update_schema", "ThrottlingException")
        if self.has_lost_ownership:
            raise NotOwned(table.ref, FOREIGN_DEPLOYMENT, DEPLOYMENT)
        super().update_schema(table, schema, change_id=change_id)


@dataclass(frozen=True, slots=True)
class SabotagedMemory:
    memory: InMemoryPorts
    receipts: SabotagedReceipts
    catalog: SabotagedCatalog


class OutageBus:
    def __init__(self) -> None:
        self._recorder = RecordingSink(BUS_SINK_NAME)
        self.is_down = True
        self.attempted: list[Envelope] = []

    @property
    def name(self) -> str:
        return BUS_SINK_NAME

    @property
    def published(self) -> tuple[Envelope, ...]:
        return self._recorder.published

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.attempted.extend(envelopes)
        if self.is_down:
            raise ConnectionError("bus unreachable")

        return self._recorder.publish(envelopes)


class CountingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts) -> None:
        super().__init__(ports, RESOURCE_ENVIRONMENT)
        self.correlation_ids_drawn: list[str] = []

    def correlation_id(self) -> str:
        drawn = super().correlation_id()
        self.correlation_ids_drawn.append(drawn)

        return drawn


class OutageEnvironment(CountingEnvironment):
    def __init__(self, ports: InMemoryPorts, bus: OutageBus) -> None:
        super().__init__(ports)
        self._bus = bus

    def full_ports(self, resources: CliResources) -> RuntimePorts:
        return with_event_bus_sink(super().full_ports(resources), self._bus)


def strict_config_document() -> dict[str, object]:
    return config_document(sinks=[log_sink()], evolution=STRICT)


def strict_table_memory() -> InMemoryPorts:
    memory = new_memory_ports()
    create_inventory_table(memory, parse_config(strict_config_document()))

    return memory


def quarantine_quantity_file(
    memory: InMemoryPorts, file_name: str, region: str = "us"
) -> ObjectVersion:
    version = put_inventory_object(
        memory, file_name, inventory_with_quantity_parquet(), region
    )
    runtime = build_runtime(memory, parse_config(strict_config_document()))
    [outcome] = runtime.ingest.handle_batch([created_event(version)]).values()
    assert outcome is IngestOutcome.QUARANTINED
    memory.clock.advance(ONE_MINUTE)

    return version


def put_unrelated_files(memory: InMemoryPorts) -> None:
    put_inventory_object(memory, PLAIN_FILE, inventory_parquet())
    put_inventory_object(memory, BLOCKED_FILE, inventory_with_numeric_name_parquet())


def commit_plain_file(memory: InMemoryPorts, file_name: str) -> None:
    version = put_inventory_object(memory, file_name, inventory_parquet())
    runtime = build_runtime(memory, parse_config(strict_config_document()))
    [outcome] = runtime.ingest.handle_batch([created_event(version)]).values()
    assert outcome is IngestOutcome.REGISTERED
    memory.clock.advance(ONE_MINUTE)


def versions_with(
    memory: InMemoryPorts, status: ReceiptStatus
) -> tuple[ObjectVersion, ...]:
    receipts = memory.receipts.receipts_for_table(INVENTORY_REF, status)

    return tuple(receipt.version for receipt in receipts)


def observe(memory: InMemoryPorts) -> Observed:
    table = memory.catalog.get_table(INVENTORY_REF)
    partitions = () if table is None else tuple(memory.catalog.list_partitions(table))

    return Observed(
        table,
        partitions,
        tuple(memory.state.changes(INVENTORY_REF)),
        memory.log.published,
        versions_with(memory, ReceiptStatus.QUARANTINED),
        versions_with(memory, ReceiptStatus.COMMITTED),
        memory.receipts.reopened_for_table(INVENTORY_REF),
    )


def schema_of(memory: InMemoryPorts) -> Schema:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return table.schema


def change_statuses(memory: InMemoryPorts) -> list[ChangeStatus]:
    return [change.status for change in memory.state.changes(INVENTORY_REF)]


def schema_changed_ids(envelopes: Iterable[Envelope]) -> list[str]:
    return [
        envelope.id
        for envelope in envelopes
        if envelope.type is EventType.SCHEMA_CHANGED
    ]


def partition_available_ids(envelopes: Iterable[Envelope]) -> list[str]:
    return [
        envelope.id
        for envelope in envelopes
        if envelope.type is EventType.PARTITION_AVAILABLE
    ]


def announced_keys(envelopes: Iterable[Envelope]) -> list[str]:
    announced: list[str] = []
    for envelope in envelopes:
        if envelope.type is not EventType.PARTITION_AVAILABLE:
            continue
        objects = envelope.detail["objects"]
        assert isinstance(objects, list)
        announced.extend(str(registered["key"]) for registered in objects)

    return announced


def reported(*pairs: tuple[str, IngestOutcome]) -> list[dict[str, str]]:
    return [{"key": key, "outcome": outcome.value} for key, outcome in pairs]


def refresh(
    config: str,
    *options: str,
    table: str = TABLE_ARGUMENT,
    environment: CliEnvironment | None = None,
) -> CliRun:
    return run_cli(
        "schema",
        "refresh",
        config,
        "--table",
        table,
        *options,
        environment=environment,
    )


def refresh_until_the_process_dies(
    config: str, memory: InMemoryPorts, *options: str
) -> None:
    with pytest.raises(ProcessDied):
        refresh(config, *options, environment=resourced_environment(memory))


def refusal_message(run: CliRun) -> str:
    assert run.stderr.startswith(REFUSAL_PREFIX)

    return run.stderr.removeprefix(REFUSAL_PREFIX).removesuffix("\n")


def assert_refused_the_same_way_in_json(
    text: CliRun, as_json: CliRun, error_type: str
) -> None:
    assert text.exit_code == 1
    assert text.stdout == ""
    assert as_json.exit_code == 1
    assert as_json.stderr == ""
    assert len(as_json.stdout_lines) == 1
    assert as_json.report() == {
        "schemaVersion": 1,
        "command": "schema refresh",
        "ok": False,
        "error": {"type": error_type, "message": refusal_message(text)},
    }


def refuse_in_both_formats(
    config: str,
    memory: InMemoryPorts,
    options: tuple[str, ...],
    table: str = TABLE_ARGUMENT,
) -> tuple[CliRun, CliRun]:
    text = refresh(
        config, *options, table=table, environment=resourced_environment(memory)
    )
    as_json = refresh(
        config,
        *options,
        "--json",
        table=table,
        environment=resourced_environment(memory),
    )

    return text, as_json


@pytest.fixture
def memory() -> InMemoryPorts:
    memory = strict_table_memory()
    quarantine_quantity_file(memory, FIRST_FILE)
    quarantine_quantity_file(memory, SECOND_FILE)
    put_unrelated_files(memory)

    return memory


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(memory)


def sabotaged_memory(second_region: str) -> SabotagedMemory:
    memory = new_memory_ports()
    receipts = SabotagedReceipts(memory.clock)
    catalog = SabotagedCatalog()
    memory.receipts = receipts
    memory.catalog = catalog
    create_inventory_table(memory, parse_config(strict_config_document()))
    quarantine_quantity_file(memory, FIRST_FILE)
    quarantine_quantity_file(memory, SECOND_FILE, second_region)
    put_unrelated_files(memory)

    return SabotagedMemory(memory, receipts, catalog)


@pytest.fixture
def sabotaged() -> SabotagedMemory:
    return sabotaged_memory("us")


@pytest.fixture
def sabotaged_across_regions() -> SabotagedMemory:
    return sabotaged_memory("de")


@pytest.fixture
def reopened_for_a_table_that_now_fits() -> InMemoryPorts:
    memory = strict_table_memory()
    stranded = [
        quarantine_quantity_file(memory, FIRST_FILE),
        quarantine_quantity_file(memory, SECOND_FILE),
    ]
    put_unrelated_files(memory)
    change_schema_outside_crawlio(memory)
    assert all(memory.receipts.reopen(version) for version in stranded)

    return memory


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, strict_config_document()))


@pytest.fixture
def bus_config_path(tmp_path: Path) -> str:
    document = config_document(sinks=[event_bus_sink()], evolution=STRICT)

    return str(write_config(tmp_path, document))


@pytest.fixture
def bus() -> OutageBus:
    return OutageBus()


@pytest.fixture
def dead_mid_batch(sabotaged: SabotagedMemory, config_path: str) -> SabotagedMemory:
    sabotaged.receipts.claims_before_death = 1
    refresh_until_the_process_dies(
        config_path, sabotaged.memory, *FROM_BOTH, *APPLY_AND_READMIT
    )
    sabotaged.receipts.claims_before_death = None

    return sabotaged


def strand_with_a_throttled_reopen(
    sabotaged: SabotagedMemory, config_path: str, source: tuple[str, ...]
) -> SabotagedMemory:
    sabotaged.receipts.reopens_before_outage = 1
    with pytest.raises(TransientError):
        refresh(
            config_path,
            *source,
            *APPLY_AND_READMIT,
            environment=resourced_environment(sabotaged.memory),
        )
    sabotaged.receipts.reopens_before_outage = None

    return sabotaged


@pytest.fixture
def stranded_by_a_throttled_reopen(
    sabotaged: SabotagedMemory, config_path: str
) -> SabotagedMemory:
    return strand_with_a_throttled_reopen(sabotaged, config_path, FROM_BOTH)


@pytest.fixture
def stranded_across_regions(
    sabotaged_across_regions: SabotagedMemory, config_path: str
) -> SabotagedMemory:
    return strand_with_a_throttled_reopen(
        sabotaged_across_regions, config_path, FROM_ACROSS_REGIONS
    )


class TestInterruptedReadmission:
    def test_resumes_what_the_dead_run_reopened_and_reports_the_still_leased_object_as_busy(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        memory = dead_mid_batch.memory

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.stdout_lines[:3] == [
            f"resumed {FIRST_URI} -> registered",
            f"resumed {SECOND_URI} -> busy",
            "resumed 2 items: registered=1, busy=1",
        ]
        assert run.stderr == ""
        assert run.exit_code == 1

    def test_registers_the_leased_object_once_the_lease_has_expired(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        memory = dead_mid_batch.memory
        refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        memory.clock.advance(PAST_THE_LEASE)

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == f"resumed {SECOND_URI} -> registered"
        assert run.stdout_lines[-1] == NOTHING_TO_READMIT
        after = observe(memory)
        assert after.reopened == ()
        assert after.quarantined == ()
        assert len(after.committed) == 2

    def test_announces_every_file_exactly_once_across_the_dead_run_and_the_reruns(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        memory = dead_mid_batch.memory
        refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        memory.clock.advance(PAST_THE_LEASE)

        refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        announced = announced_keys(memory.log.published)
        assert sorted(announced) == sorted([FIRST_OBJECT_KEY, SECOND_OBJECT_KEY])
        ids = partition_available_ids(memory.log.published)
        assert len(ids) == len(set(ids))
        assert len(schema_changed_ids(memory.log.published)) == 1

    def test_reports_the_busy_object_in_json(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(dead_mid_batch.memory),
        )

        report = run.report()
        assert report["resumed"] == reported(
            (FIRST_URI, IngestOutcome.REGISTERED),
            (SECOND_URI, IngestOutcome.BUSY),
        )
        assert run.exit_code == 1

    def test_replays_the_announcements_of_a_run_that_died_before_completing_its_receipts(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        sabotaged.receipts.is_dying_on_completion = True
        refresh_until_the_process_dies(
            config_path, memory, *FROM_BOTH, *APPLY_AND_READMIT
        )
        sabotaged.receipts.is_dying_on_completion = False
        announced_by_the_dead_run = partition_available_ids(memory.log.published)
        memory.clock.advance(PAST_THE_LEASE)

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[:3] == [
            f"resumed {FIRST_URI} -> registered",
            f"resumed {SECOND_URI} -> registered",
            "resumed 2 items: registered=2",
        ]
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.reopened == ()
        assert after.quarantined == ()
        assert len(after.partitions) == 1
        replayed = partition_available_ids(memory.log.published)
        assert announced_by_the_dead_run != []
        assert set(replayed) == set(announced_by_the_dead_run)

    def test_lets_a_throttled_reopen_propagate_and_readmits_the_rest_on_the_rerun(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        sabotaged.receipts.reopens_before_outage = 1
        with pytest.raises(TransientError):
            refresh(
                config_path,
                *FROM_BOTH,
                *APPLY_AND_READMIT,
                environment=resourced_environment(memory),
            )
        sabotaged.receipts.reopens_before_outage = None
        stranded = observe(memory)

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert len(stranded.reopened) == 1
        assert len(stranded.quarantined) == 1
        assert run.exit_code == 0
        assert run.stdout_lines[0] == f"resumed {SECOND_URI} -> registered"
        assert f"readmitted {FIRST_URI} -> registered" in run.stdout_lines
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.reopened == ()
        assert after.quarantined == ()
        announced = announced_keys(memory.log.published)
        assert sorted(announced) == sorted([FIRST_OBJECT_KEY, SECOND_OBJECT_KEY])

    def test_reports_a_throttled_catalog_as_retry_and_resumes_the_objects_on_the_rerun(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        sabotaged.catalog.partition_writes_before_throttle = 0

        throttled = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        sabotaged.catalog.partition_writes_before_throttle = None
        memory.clock.advance(PAST_THE_LEASE)
        recovered = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert "readmitted 2 items: retry=2" in throttled.stdout_lines
        assert recovered.exit_code == 0
        assert recovered.stdout_lines[:3] == [
            f"resumed {FIRST_URI} -> registered",
            f"resumed {SECOND_URI} -> registered",
            "resumed 2 items: registered=2",
        ]
        assert recovered.stdout_lines[-1] == NOTHING_TO_READMIT
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.reopened == ()
        assert throttled.exit_code == 1

    def test_still_ingests_what_was_reopened_when_the_refresh_is_refused(
        self,
        reopened_for_a_table_that_now_fits: InMemoryPorts,
        config_path: str,
    ) -> None:
        memory = reopened_for_a_table_that_now_fits

        run = refresh(
            config_path,
            *FROM_BLOCKED,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert refusal_message(run) == NO_FILE_REFUSAL
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.reopened == ()
        assert sorted(announced_keys(memory.log.published)) == sorted(
            [FIRST_OBJECT_KEY, SECOND_OBJECT_KEY]
        )

    def test_tells_the_operator_which_files_the_resume_ingested_when_the_refresh_is_refused(
        self,
        reopened_for_a_table_that_now_fits: InMemoryPorts,
        config_path: str,
    ) -> None:
        memory = reopened_for_a_table_that_now_fits

        run = refresh(
            config_path,
            *FROM_BLOCKED,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert f"resumed {FIRST_URI} -> registered" in run.stdout + run.stderr
        assert f"resumed {SECOND_URI} -> registered" in run.stdout + run.stderr

    def test_tells_the_operator_which_files_the_resume_ingested_in_the_json_refusal(
        self,
        reopened_for_a_table_that_now_fits: InMemoryPorts,
        config_path: str,
    ) -> None:
        memory = reopened_for_a_table_that_now_fits

        run = refresh(
            config_path,
            *FROM_BLOCKED,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert FIRST_URI in run.stdout
        assert SECOND_URI in run.stdout


class TestUnfinishedReadmission:
    def test_exits_one_and_asks_for_a_rerun_when_the_catalog_throttles_the_readmission(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        sabotaged.catalog.partition_writes_before_throttle = 0

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert "readmitted 2 items: retry=2" in run.stdout_lines
        assert run.stderr == ""
        assert schema_of(memory) == INVENTORY_WITH_QUANTITY
        assert len(observe(memory).committed) == 0
        assert run.exit_code == 1
        assert run.stdout_lines[-1] == TWO_NOT_READMITTED

    def test_exits_one_and_asks_for_a_rerun_when_the_readmission_needs_the_operator(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        sabotaged.catalog.is_refusing_partition_writes = True

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(sabotaged.memory),
        )

        assert "readmitted 2 items: poisoned=2" in run.stdout_lines
        assert run.stderr == ""
        assert run.exit_code == 1
        assert run.stdout_lines[-1] == TWO_NOT_READMITTED

    def test_exits_one_and_asks_for_a_rerun_when_a_resumed_object_needs_the_operator(
        self, stranded_by_a_throttled_reopen: SabotagedMemory, config_path: str
    ) -> None:
        stranded_by_a_throttled_reopen.catalog.is_refusing_partition_writes = True

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(stranded_by_a_throttled_reopen.memory),
        )

        assert "resumed 1 items: poisoned=1" in run.stdout_lines
        assert run.exit_code == 1
        assert run.stdout_lines[-1] == TWO_NOT_READMITTED

    def test_exits_one_and_asks_for_a_rerun_when_a_resumed_object_is_still_leased(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(dead_mid_batch.memory),
        )

        assert "resumed 2 items: registered=1, busy=1" in run.stdout_lines
        assert run.stderr == ""
        assert run.exit_code == 1
        assert run.stdout_lines[-1].endswith(NOT_READMITTED_YET)

    def test_counts_an_object_once_when_it_is_busy_in_both_the_resume_and_the_readmission(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(dead_mid_batch.memory),
        )

        assert f"resumed {SECOND_URI} -> busy" in run.stdout_lines
        assert f"readmitted {SECOND_URI} -> busy" in run.stdout_lines
        assert run.stdout_lines[-1] == ONE_NOT_READMITTED

    def test_exits_one_when_one_object_registers_and_another_must_be_retried(
        self, stranded_across_regions: SabotagedMemory, config_path: str
    ) -> None:
        memory = stranded_across_regions.memory
        stranded_across_regions.catalog.partition_writes_before_throttle = 1

        run = refresh(
            config_path,
            *FROM_ACROSS_REGIONS,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.stdout_lines[0] == f"resumed {GERMAN_SECOND_URI} -> registered"
        assert f"readmitted {FIRST_URI} -> retry" in run.stdout_lines
        assert "readmitted 1 items: retry=1" in run.stdout_lines
        after = observe(memory)
        assert len(after.committed) == 1
        assert [partition.values for partition in after.partitions] == [("de",)]
        assert run.exit_code == 1
        assert run.stdout_lines[-1] == ONE_NOT_READMITTED

    def test_exits_zero_on_the_rerun_the_line_asks_for_once_the_catalog_recovers(
        self, stranded_across_regions: SabotagedMemory, config_path: str
    ) -> None:
        memory = stranded_across_regions.memory
        catalog = stranded_across_regions.catalog
        catalog.partition_writes_before_throttle = 1
        unfinished = refresh(
            config_path,
            *FROM_ACROSS_REGIONS,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        catalog.partition_writes_before_throttle = None
        memory.clock.advance(PAST_THE_LEASE)

        run = refresh(
            config_path,
            *FROM_ACROSS_REGIONS,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == f"resumed {FIRST_URI} -> registered"
        assert not any(NOT_READMITTED_YET in line for line in run.stdout_lines)
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.reopened == ()
        assert after.quarantined == ()
        announced = announced_keys(memory.log.published)
        assert sorted(announced) == sorted(
            [FIRST_OBJECT_KEY, inventory_key(SECOND_FILE, "de").key]
        )
        assert unfinished.exit_code == 1

    def test_exits_zero_without_the_line_when_the_readmission_quarantines_everything(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[-1] == "readmitted 2 items: quarantined=2"
        assert not any(NOT_READMITTED_YET in line for line in run.stdout_lines)

    @pytest.mark.parametrize("output", EVERY_FORMAT)
    def test_exits_zero_without_the_line_when_a_resume_and_a_readmission_both_register(
        self,
        stranded_by_a_throttled_reopen: SabotagedMemory,
        config_path: str,
        output: tuple[str, ...],
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            *output,
            environment=resourced_environment(stranded_by_a_throttled_reopen.memory),
        )

        assert run.exit_code == 0
        assert not any(NOT_READMITTED_YET in line for line in run.stdout_lines)
        if output:
            report = run.report()
            assert report["ok"] is True
            assert "error" not in report
            assert report["applied"] is True

    def test_reports_the_unfinished_readmission_in_json_as_a_violation_without_an_error(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        sabotaged.catalog.partition_writes_before_throttle = 0

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(sabotaged.memory),
        )

        assert run.stderr == ""
        report = run.report()
        assert "error" not in report
        assert report["applied"] is True
        assert report["decision"] == "evolved"
        assert report["resumed"] == []
        assert report["readmitted"] == reported(
            (SECOND_URI, IngestOutcome.RETRY),
            (FIRST_URI, IngestOutcome.RETRY),
        )
        assert run.exit_code == 1
        assert report["ok"] is False
        assert isinstance(report["lines"], list)
        assert report["lines"][-1] == TWO_NOT_READMITTED

    def test_reports_the_leased_object_in_json_as_a_violation_with_the_resumed_list_intact(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(dead_mid_batch.memory),
        )

        report = run.report()
        assert "error" not in report
        assert report["applied"] is True
        assert report["resumed"] == reported(
            (FIRST_URI, IngestOutcome.REGISTERED),
            (SECOND_URI, IngestOutcome.BUSY),
        )
        assert report["readmitted"] == reported((SECOND_URI, IngestOutcome.BUSY))
        assert run.exit_code == 1
        assert report["ok"] is False

    def test_reports_the_operator_outcome_in_json_as_a_violation(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        sabotaged.catalog.is_refusing_partition_writes = True

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(sabotaged.memory),
        )

        report = run.report()
        assert "error" not in report
        assert report["readmitted"] == reported(
            (SECOND_URI, IngestOutcome.POISONED),
            (FIRST_URI, IngestOutcome.POISONED),
        )
        assert run.exit_code == 1
        assert report["ok"] is False

    @pytest.mark.parametrize("output", EVERY_FORMAT)
    def test_does_not_count_a_dry_run_readmission_of_leased_objects_as_unfinished(
        self,
        dead_mid_batch: SabotagedMemory,
        config_path: str,
        output: tuple[str, ...],
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            "--readmit",
            *output,
            environment=resourced_environment(dead_mid_batch.memory),
        )

        assert run.exit_code == 0
        assert not any(NOT_READMITTED_YET in line for line in run.stdout_lines)

    def test_does_not_count_the_leased_objects_when_the_apply_comes_without_the_readmit_flag(
        self, dead_mid_batch: SabotagedMemory, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY,
            environment=resourced_environment(dead_mid_batch.memory),
        )

        assert run.exit_code == 0
        assert not any(NOT_READMITTED_YET in line for line in run.stdout_lines)


class TestInterruptedRefreshDelivery:
    def test_redelivers_the_same_schema_changed_event_on_the_rerun(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        stranded_statuses = change_statuses(memory)
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_FIRST,
            *APPLY,
            environment=OutageEnvironment(memory, bus),
        )

        assert stranded_statuses == [ChangeStatus.QUARANTINED, ChangeStatus.APPLYING]
        assert run.exit_code == 0
        attempted = schema_changed_ids(bus.attempted)
        assert len(attempted) == 2
        assert len(set(attempted)) == 1
        assert schema_changed_ids(bus.published) == attempted[:1]
        assert change_statuses(memory) == [
            ChangeStatus.QUARANTINED,
            ChangeStatus.APPLIED,
        ]

    def test_keeps_failing_without_touching_the_state_while_the_outage_lasts(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        stranded = observe(memory)

        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )

        assert observe(memory) == stranded
        assert len(set(schema_changed_ids(bus.attempted))) == 1
        bus.is_down = False
        recovered = refresh(
            bus_config_path,
            *FROM_FIRST,
            *APPLY,
            environment=OutageEnvironment(memory, bus),
        )
        assert recovered.exit_code == 0
        assert len(bus.published) == 1
        assert change_statuses(memory)[-1] is ChangeStatus.APPLIED

    def test_delivers_before_it_looks_at_the_files_when_the_bus_is_still_down(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        stranded = observe(memory)

        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_BLOCKED,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )

        assert observe(memory) == stranded

    def test_finishes_the_stranded_refresh_even_when_the_rerun_is_refused(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_BLOCKED,
            *APPLY,
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 1
        assert refusal_message(run) == NO_FILE_REFUSAL
        assert change_statuses(memory) == [
            ChangeStatus.QUARANTINED,
            ChangeStatus.APPLIED,
        ]
        assert len(schema_changed_ids(bus.published)) == 1

    @pytest.mark.parametrize("options", [APPLY, APPLY_AND_READMIT])
    def test_reports_the_decision_of_the_stranded_refresh_when_the_rerun_has_nothing_new(
        self,
        memory: InMemoryPorts,
        bus: OutageBus,
        bus_config_path: str,
        options: tuple[str, ...],
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_PLAIN,
            *options,
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[:4] == [
            "decision: evolved",
            TABLE_LINE,
            f"{PLAIN_URI}: unchanged",
            TARGET_WITH_QUANTITY,
        ]

    def test_reports_the_decision_of_the_stranded_refresh_in_json(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_PLAIN,
            *APPLY_AND_READMIT,
            "--json",
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 0
        assert run.report()["decision"] == "evolved"

    def test_readmits_the_quarantined_objects_after_the_stranded_refresh_is_finished(
        self, memory: InMemoryPorts, bus: OutageBus, bus_config_path: str
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY_AND_READMIT,
                environment=OutageEnvironment(memory, bus),
            )
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_FIRST,
            *APPLY_AND_READMIT,
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[-1] == "readmitted 2 items: registered=2"
        after = observe(memory)
        assert len(after.committed) == 2
        assert after.quarantined == ()
        assert sorted(announced_keys(bus.published)) == sorted(
            [FIRST_OBJECT_KEY, SECOND_OBJECT_KEY]
        )

    def test_finishes_a_refresh_whose_catalog_update_was_throttled_on_the_rerun(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        sabotaged.catalog.is_throttling_schema_updates = True
        with pytest.raises(TransientError):
            refresh(
                config_path,
                *FROM_FIRST,
                *APPLY,
                environment=resourced_environment(memory),
            )
        sabotaged.catalog.is_throttling_schema_updates = False

        run = refresh(
            config_path,
            *FROM_FIRST,
            *APPLY,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == "decision: evolved"
        assert schema_of(memory) == INVENTORY_WITH_QUANTITY
        assert change_statuses(memory) == [
            ChangeStatus.QUARANTINED,
            ChangeStatus.APPLIED,
        ]
        assert len(schema_changed_ids(memory.log.published)) == 1


class TestRefreshWithOwnershipLost:
    def test_resumes_the_reopened_files_and_skips_the_readmission(
        self, sabotaged: SabotagedMemory, config_path: str
    ) -> None:
        memory = sabotaged.memory
        for version in versions_with(memory, ReceiptStatus.QUARANTINED):
            assert memory.receipts.reopen(version)
        sabotaged.catalog.has_lost_ownership = True

        run = refresh(
            config_path,
            *FROM_FIRST,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[:3] == [
            f"resumed {FIRST_URI} -> quarantined",
            f"resumed {SECOND_URI} -> quarantined",
            "resumed 2 items: quarantined=2",
        ]
        assert run.stdout_lines[3] == "decision: not_owned"
        assert run.stdout_lines[-1] == (
            "readmission skipped: the refresh decision was not_owned"
        )
        after = observe(memory)
        assert after.reopened == ()
        assert len(after.quarantined) == 2
        assert after.committed == ()
        assert schema_of(memory) == INVENTORY_SCHEMA


class TestRefreshFromKeys:
    @pytest.fixture
    def two_table_config_path(self, tmp_path: Path) -> str:
        document = config_document(
            tables=[table_entry(INVENTORY), table_entry(RATES)],
            sinks=[log_sink()],
            evolution=STRICT,
        )

        return str(write_config(tmp_path, document))

    def test_plans_a_file_listed_twice_as_merged_and_then_unchanged(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path, "--from", FIRST_URI, FIRST_URI, environment=environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            TABLE_LINE,
            f"{FIRST_URI}: merged",
            MERGE_LINE,
            f"{FIRST_URI}: unchanged",
            TARGET_WITH_QUANTITY,
        ]

    def test_applies_a_file_listed_twice_as_one_schema_change(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            "--from",
            FIRST_URI,
            FIRST_URI,
            *APPLY,
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == "decision: evolved"
        assert change_statuses(memory) == [
            ChangeStatus.QUARANTINED,
            ChangeStatus.APPLIED,
        ]
        assert len(schema_changed_ids(memory.log.published)) == 1

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_file_of_another_table_and_writes_nothing_even_after_a_valid_key(
        self,
        memory: InMemoryPorts,
        two_table_config_path: str,
        options: tuple[str, ...],
    ) -> None:
        rates_key = ObjectKey(BUCKET, "lake/rates/region=us/q.parquet")
        memory.objects.put(rates_key, inventory_with_quantity_parquet())
        before = observe(memory)

        run = refresh(
            two_table_config_path,
            "--from",
            FIRST_URI,
            rates_key.uri,
            *options,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"{REFUSAL_PREFIX}{rates_key.uri} cannot be refreshed into "
            f"{TABLE_ARGUMENT}: it belongs to {TABLE_ARGUMENT.replace(INVENTORY, RATES)}\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_the_key_of_a_table_file_in_another_bucket(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        elsewhere = ObjectKey("other-lake", inventory_key(FIRST_FILE).key)
        before = observe(memory)

        run = refresh(
            config_path,
            "--from",
            FIRST_URI,
            elsewhere.uri,
            *options,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"{REFUSAL_PREFIX}{elsewhere.uri} cannot be refreshed into "
            f"{TABLE_ARGUMENT}: it is untracked\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize(
        "file_name",
        [
            pytest.param("quantity 3.parquet", id="space"),
            pytest.param("quantité-ünï-日本.parquet", id="unicode"),
            pytest.param("quantity+3&x=1.parquet", id="reserved-characters"),
        ],
    )
    def test_plans_and_applies_a_key_with_spaces_or_unicode(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        file_name: str,
    ) -> None:
        put_inventory_object(memory, file_name, inventory_with_quantity_parquet())
        uri = inventory_key(file_name).uri

        planned = refresh(config_path, "--from", uri, environment=environment)
        applied = refresh(
            config_path, "--from", uri, *APPLY, "--json", environment=environment
        )

        assert planned.exit_code == 0
        assert planned.stdout_lines[1] == f"{uri}: merged"
        assert applied.exit_code == 0
        assert applied.report()["lines"] == [
            "decision: evolved",
            TABLE_LINE,
            f"{uri}: merged",
            MERGE_LINE,
            TARGET_WITH_QUANTITY,
        ]

    def test_readmits_objects_whose_keys_have_spaces_and_unicode(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        file_name = "quantité ünï.parquet"
        version = put_inventory_object(
            memory, file_name, inventory_with_quantity_parquet()
        )
        runtime = build_runtime(memory, parse_config(strict_config_document()))
        runtime.ingest.handle_batch([created_event(version)])
        uri = inventory_key(file_name).uri

        run = refresh(
            config_path,
            "--from",
            uri,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert f"readmitted {uri} -> registered" in run.stdout_lines
        assert inventory_key(file_name).key in announced_keys(memory.log.published)

    @pytest.mark.parametrize(
        ("uri", "kind"),
        [
            pytest.param(
                f"s3://{BUCKET}/lake/inventory/region=us/", "hidden", id="folder"
            ),
            pytest.param(f"s3://{BUCKET}/lake/inventory/", "hidden", id="table-root"),
            pytest.param(
                f"s3://{BUCKET}/lake/inventory",
                "untracked",
                id="table-root-no-slash",
            ),
            pytest.param(
                f"s3://{BUCKET}/lake/inventory/region=us/../region=us/x.parquet",
                "hidden",
                id="dot-dot",
            ),
        ],
    )
    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_key_that_names_no_file_without_writing_anything(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
        uri: str,
        kind: str,
    ) -> None:
        before = observe(memory)

        run = refresh(
            config_path,
            "--from",
            FIRST_URI,
            uri,
            *options,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"{REFUSAL_PREFIX}{uri} cannot be refreshed into "
            f"{TABLE_ARGUMENT}: it is {kind}\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_file_under_the_table_that_sits_outside_its_partitions(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        stray = ObjectKey(BUCKET, "lake/inventory/stray/x.parquet")
        memory.objects.put(stray, inventory_with_quantity_parquet())
        before = observe(memory)

        run = refresh(
            config_path, "--from", stray.uri, *options, environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"{REFUSAL_PREFIX}{stray.uri} cannot be refreshed into "
            f"{TABLE_ARGUMENT}: it is layout_violation\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize(
        ("contents", "reason"),
        [
            pytest.param(b"", "empty", id="zero-bytes"),
            pytest.param(b"not parquet at all", "corrupt", id="corrupt"),
        ],
    )
    def test_plans_an_object_that_cannot_be_read_as_unreadable(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        contents: bytes,
        reason: str,
    ) -> None:
        memory.objects.put(inventory_key(f"{reason}.parquet"), contents)
        uri = inventory_key(f"{reason}.parquet").uri

        run = refresh(config_path, "--from", FIRST_URI, uri, environment=environment)

        assert run.exit_code == 0
        assert f"{uri}: unreadable" in run.stdout_lines
        assert run.stdout_lines[-1] == TARGET_WITH_QUANTITY

    def test_refuses_to_apply_when_every_object_is_unreadable(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        memory.objects.put(inventory_key("corrupt.parquet"), b"not parquet at all")
        before = observe(memory)

        run = refresh(
            config_path,
            "--from",
            inventory_key("corrupt.parquet").uri,
            *APPLY,
            environment=environment,
        )

        assert run.exit_code == 1
        assert refusal_message(run) == NO_FILE_REFUSAL
        assert observe(memory) == before

    def test_reads_the_files_of_every_listing_when_the_flag_is_repeated(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            "--from",
            FIRST_URI,
            "--from",
            SECOND_URI,
            environment=environment,
        )

        assert run.exit_code == 2 or (
            FIRST_URI in run.stdout and SECOND_URI in run.stdout
        )

    def test_refuses_a_config_path_given_after_the_listing_it_swallows(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "schema",
            "refresh",
            "--table",
            TABLE_ARGUMENT,
            "--from",
            FIRST_URI,
            config_path,
            environment=environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""


class TestRefreshLatest:
    @pytest.fixture
    def memory_with_a_newer_committed_file(
        self, memory: InMemoryPorts
    ) -> InMemoryPorts:
        commit_plain_file(memory, "committed-newest.parquet")

        return memory

    def test_takes_the_newest_receipt_whatever_its_status(
        self, memory_with_a_newer_committed_file: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *LATEST_ONE,
            environment=resourced_environment(memory_with_a_newer_committed_file),
        )

        newest = inventory_key("committed-newest.parquet").uri
        assert run.exit_code == 0
        assert run.stdout_lines == [
            TABLE_LINE,
            f"{newest}: unchanged",
            "target: id bigint, name string",
        ]

    @pytest.mark.parametrize("count", ["3", "4", "50", str(10**30)])
    def test_takes_every_receipt_oldest_first_when_the_count_exceeds_them(
        self,
        memory_with_a_newer_committed_file: InMemoryPorts,
        config_path: str,
        count: str,
    ) -> None:
        run = refresh(
            config_path,
            "--latest",
            count,
            environment=resourced_environment(memory_with_a_newer_committed_file),
        )

        newest = inventory_key("committed-newest.parquet").uri
        assert run.exit_code == 0
        assert run.stdout_lines == [
            TABLE_LINE,
            f"{FIRST_URI}: merged",
            MERGE_LINE,
            f"{SECOND_URI}: unchanged",
            f"{newest}: unchanged",
            TARGET_WITH_QUANTITY,
        ]

    @pytest.mark.parametrize("count", [str(-(10**30)), str(-(2**63))])
    def test_refuses_a_huge_negative_count_with_the_count_it_was_given(
        self, memory: InMemoryPorts, config_path: str, count: str
    ) -> None:
        before = observe(memory)

        run = refresh(
            config_path,
            "--latest",
            count,
            *APPLY,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stderr == (
            f"{REFUSAL_PREFIX}refreshing from receipts needs a count "
            f"of 1 or more, got {count}\n"
        )
        assert observe(memory) == before

    def test_applies_a_huge_count_like_the_exact_one(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            "--latest",
            str(10**30),
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == "decision: evolved"
        assert run.stdout_lines[-1] == "readmitted 2 items: registered=2"

    def test_plans_a_receipt_whose_object_was_deleted_as_unreadable_and_merges_the_rest(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        memory.objects.delete(inventory_key(FIRST_FILE))

        run = refresh(
            config_path,
            *LATEST_TWO,
            *APPLY,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        [reason] = [line for line in run.stdout_lines if "reason" in line]
        assert reason.startswith(f"  reason: object {FIRST_OBJECT_KEY} generation ")
        assert reason.endswith(" was removed")
        assert [line for line in run.stdout_lines if line != reason] == [
            "decision: evolved",
            TABLE_LINE,
            f"{FIRST_URI}: unreadable",
            f"{SECOND_URI}: merged",
            MERGE_LINE,
            TARGET_WITH_QUANTITY,
        ]


class TestDryRunPurity:
    @pytest.mark.parametrize("options", DRY_RUNS)
    @pytest.mark.parametrize("source", EVERY_SOURCE)
    @pytest.mark.parametrize("output", EVERY_FORMAT)
    def test_draws_no_correlation_id_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        config_path: str,
        options: tuple[str, ...],
        source: tuple[str, ...],
        output: tuple[str, ...],
    ) -> None:
        before = observe(memory)
        counting = CountingEnvironment(memory)

        run = refresh(config_path, *source, *options, *output, environment=counting)

        assert run.exit_code == 0
        assert counting.correlation_ids_drawn == []
        assert observe(memory) == before

    @pytest.mark.parametrize("options", DRY_RUNS)
    def test_draws_no_correlation_id_when_it_refuses(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        counting = CountingEnvironment(memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            table=UNKNOWN_TABLE_ARGUMENT,
            environment=counting,
        )

        assert run.exit_code == 1
        assert counting.correlation_ids_drawn == []

    def test_leaves_the_files_a_dead_readmission_reopened_alone(
        self,
        reopened_for_a_table_that_now_fits: InMemoryPorts,
        config_path: str,
    ) -> None:
        memory = reopened_for_a_table_that_now_fits
        before = observe(memory)
        counting = CountingEnvironment(memory)

        run = refresh(config_path, *FROM_BOTH, "--readmit", environment=counting)

        assert run.exit_code == 0
        assert run.stdout_lines[-3:] == [
            "would readmit 2 objects:",
            f"  {FIRST_URI}",
            f"  {SECOND_URI}",
        ]
        assert not any(line.startswith("resumed") for line in run.stdout_lines)
        assert counting.correlation_ids_drawn == []
        assert observe(memory) == before

    @pytest.mark.parametrize("options", DRY_RUNS)
    def test_neither_delivers_nor_finishes_a_stranded_refresh(
        self,
        memory: InMemoryPorts,
        bus: OutageBus,
        bus_config_path: str,
        options: tuple[str, ...],
    ) -> None:
        with pytest.raises(DeliveryFailed):
            refresh(
                bus_config_path,
                *FROM_FIRST,
                *APPLY,
                environment=OutageEnvironment(memory, bus),
            )
        stranded = observe(memory)
        attempts = len(bus.attempted)
        bus.is_down = False

        run = refresh(
            bus_config_path,
            *FROM_FIRST,
            *options,
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 0
        assert observe(memory) == stranded
        assert len(bus.attempted) == attempts
        assert bus.published == ()

    @pytest.mark.parametrize("options", DRY_RUNS)
    def test_succeeds_while_the_bus_is_down_without_calling_it(
        self,
        memory: InMemoryPorts,
        bus: OutageBus,
        bus_config_path: str,
        options: tuple[str, ...],
    ) -> None:
        run = refresh(
            bus_config_path,
            *FROM_FIRST,
            *options,
            environment=OutageEnvironment(memory, bus),
        )

        assert run.exit_code == 0
        assert bus.attempted == []


class TestRefreshJsonRefusals:
    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_reports_an_unknown_table_like_the_text_refusal(
        self,
        memory: InMemoryPorts,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        text, as_json = refuse_in_both_formats(
            config_path, memory, (*FROM_FIRST, *options), UNKNOWN_TABLE_ARGUMENT
        )

        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_reports_a_table_missing_from_the_catalog_like_the_text_refusal(
        self, config_path: str, options: tuple[str, ...]
    ) -> None:
        text, as_json = refuse_in_both_formats(
            config_path, new_memory_ports(), (*FROM_FIRST, *options)
        )

        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_reports_a_table_owned_by_another_deployment_like_the_text_refusal(
        self, config_path: str, options: tuple[str, ...]
    ) -> None:
        memory = new_memory_ports()
        foreign = parse_config(
            {**strict_config_document(), "deployment": FOREIGN_DEPLOYMENT}
        )
        create_inventory_table(memory, foreign)

        text, as_json = refuse_in_both_formats(
            config_path, memory, (*FROM_FIRST, *options)
        )

        assert text.stderr == (
            f"{REFUSAL_PREFIX}{TABLE_ARGUMENT} is not owned by "
            f"{parse_config(strict_config_document()).deployment}\n"
        )
        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_reports_a_file_outside_the_table_like_the_text_refusal(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        text, as_json = refuse_in_both_formats(
            config_path,
            memory,
            ("--from", f"s3://{BUCKET}/elsewhere/x.parquet", *options),
        )

        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    @pytest.mark.parametrize("options", [APPLY, APPLY_AND_READMIT])
    def test_reports_the_lack_of_a_mergeable_file_like_the_text_refusal(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        text, as_json = refuse_in_both_formats(
            config_path, memory, (*FROM_BLOCKED, *options)
        )

        assert refusal_message(text) == NO_FILE_REFUSAL
        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_reports_a_count_below_one_like_the_text_refusal(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        text, as_json = refuse_in_both_formats(
            config_path, memory, ("--latest", "0", *options)
        )

        assert_refused_the_same_way_in_json(text, as_json, "RefreshError")

    def test_reports_missing_resources_like_the_text_refusal(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        text = refresh(config_path, *FROM_FIRST, environment=memory_environment(memory))
        as_json = refresh(
            config_path,
            *FROM_FIRST,
            "--json",
            environment=memory_environment(memory),
        )

        assert_refused_the_same_way_in_json(text, as_json, "CliResourcesError")

    def test_reports_a_missing_local_config_like_the_text_refusal(
        self, memory: InMemoryPorts, tmp_path: Path
    ) -> None:
        missing = str(tmp_path / "absent.json")

        text, as_json = refuse_in_both_formats(missing, memory, FROM_FIRST)

        assert_refused_the_same_way_in_json(text, as_json, "ConfigSourceError")

    def test_reports_a_missing_config_object_like_the_text_refusal(
        self, memory: InMemoryPorts
    ) -> None:
        absent = f"s3://{BUCKET}/config/absent.json"

        text, as_json = refuse_in_both_formats(absent, memory, FROM_FIRST)

        assert_refused_the_same_way_in_json(text, as_json, "ConfigSourceError")

    def test_reads_the_config_from_an_object_and_refreshes_from_it(
        self, memory: InMemoryPorts
    ) -> None:
        uri = put_config_object(memory, strict_config_document())

        run = refresh(
            uri,
            *FROM_FIRST,
            *APPLY_AND_READMIT,
            "--json",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.report()["decision"] == "evolved"
        assert len(observe(memory).committed) == 2


class TestRefreshIdempotence:
    @pytest.mark.parametrize("output", EVERY_FORMAT)
    def test_reports_an_unchanged_decision_and_nothing_to_readmit_on_a_second_run(
        self, memory: InMemoryPorts, config_path: str, output: tuple[str, ...]
    ) -> None:
        refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        settled = observe(memory)

        run = refresh(
            config_path,
            *FROM_BOTH,
            *APPLY_AND_READMIT,
            *output,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert observe(memory) == settled
        if output:
            report = run.report()
            assert report["decision"] == "unchanged"
            assert report["resumed"] == []
            assert report["readmitted"] == []
        else:
            assert run.stdout_lines[0] == "decision: unchanged"
            assert run.stdout_lines[-1] == NOTHING_TO_READMIT

    def test_draws_one_correlation_id_for_the_whole_apply(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        counting = CountingEnvironment(memory)

        refresh(config_path, *FROM_BOTH, *APPLY_AND_READMIT, environment=counting)

        assert counting.correlation_ids_drawn == ["cli-1"]

    def test_accepts_the_apply_flag_twice(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--apply",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[0] == "decision: evolved"


class TestRefreshReadmissionOfRemovedObjects:
    def test_reports_an_object_deleted_before_the_readmission_and_leaves_nothing_reopened(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        memory.objects.delete(inventory_key(FIRST_FILE))

        run = refresh(
            config_path,
            "--from",
            SECOND_URI,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert f"readmitted {FIRST_URI} -> object_removed" in run.stdout_lines
        assert f"readmitted {SECOND_URI} -> registered" in run.stdout_lines
        assert observe(memory).reopened == ()

    def test_finds_nothing_to_readmit_on_the_rerun_after_an_object_was_deleted(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        memory.objects.delete(inventory_key(FIRST_FILE))
        refresh(
            config_path,
            "--from",
            SECOND_URI,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        run = refresh(
            config_path,
            "--from",
            SECOND_URI,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[-1] == NOTHING_TO_READMIT
        assert not any(line.startswith("resumed") for line in run.stdout_lines)

    def test_stops_resuming_a_reopened_object_once_it_is_found_deleted(
        self,
        reopened_for_a_table_that_now_fits: InMemoryPorts,
        config_path: str,
    ) -> None:
        memory = reopened_for_a_table_that_now_fits
        memory.objects.delete(inventory_key(FIRST_FILE))

        first = refresh(
            config_path,
            *FROM_PLAIN,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )
        second = refresh(
            config_path,
            *FROM_PLAIN,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert first.exit_code == 0
        assert f"resumed {FIRST_URI} -> object_removed" in first.stdout_lines
        assert f"resumed {SECOND_URI} -> registered" in first.stdout_lines
        assert observe(memory).reopened == ()
        assert second.exit_code == 0
        assert not any(line.startswith("resumed") for line in second.stdout_lines)


class TestRefreshReadmissionVolume:
    def test_readmits_more_objects_than_one_batch_holds(self, config_path: str) -> None:
        memory = strict_table_memory()
        file_names = [f"quantity-{number:03}.parquet" for number in range(101)]
        for file_name in file_names:
            quarantine_quantity_file(memory, file_name)

        run = refresh(
            config_path,
            *LATEST_ONE,
            *APPLY_AND_READMIT,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[-1] == "readmitted 101 items: registered=101"
        after = observe(memory)
        assert len(after.committed) == 101
        assert after.quarantined == ()
        assert after.reopened == ()
        announced = announced_keys(memory.log.published)
        assert len(announced) == len(set(announced)) == 101


class TestRefreshArguments:
    @pytest.mark.parametrize(
        "flag",
        [
            pytest.param("--app", id="apply"),
            pytest.param("--readm", id="readmit"),
            pytest.param("--lat", id="latest"),
            pytest.param("--fr", id="from"),
            pytest.param("--tab", id="table"),
            pytest.param("--js", id="json"),
        ],
    )
    def test_rejects_an_abbreviated_flag_without_touching_anything(
        self,
        memory: InMemoryPorts,
        config_path: str,
        flag: str,
    ) -> None:
        before = observe(memory)
        counting = CountingEnvironment(memory)

        run = refresh(config_path, *FROM_FIRST, flag, environment=counting)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "usage:" in run.stderr
        assert counting.correlation_ids_drawn == []
        assert observe(memory) == before

    @pytest.mark.parametrize("subcommand", ["ref", "r", "Refresh"])
    def test_rejects_an_abbreviated_subcommand(
        self, memory: InMemoryPorts, config_path: str, subcommand: str
    ) -> None:
        run = run_cli(
            "schema",
            subcommand,
            config_path,
            "--table",
            TABLE_ARGUMENT,
            *FROM_FIRST,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 2
        assert run.stdout == ""

    @pytest.mark.parametrize("trailing", [(), ("--json",), ("--apply",)])
    def test_rejects_the_schema_command_without_a_subcommand(
        self, trailing: tuple[str, ...]
    ) -> None:
        run = run_cli("schema", *trailing)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "usage:" in run.stderr

    def test_rejects_the_readmit_flag_with_a_value(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--readmit=yes",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 2
        assert run.stdout == ""

    def test_prints_the_help_with_both_flags(self) -> None:
        run = run_cli("schema", "refresh", "--help")

        assert run.exit_code == 0
        assert "--apply" in run.stdout
        assert "--readmit" in run.stdout
        assert run.stderr == ""
