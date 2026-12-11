from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.ingest_work import IngestOutcome
from crawlio.cli.environment import AwsCliEnvironment, CliEnvironment, CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, Claim, ReceiptStatus
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.catalog import NotOwned
from crawlio.ports.clock import Clock

from ..handlers.aws_fixtures import ARCHIVE_URI, OBJECTS_TABLE, STATE_TABLE
from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    DEPLOYMENT,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    UnreachableSink,
    build_runtime,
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
    with_event_bus_sink,
)
from .cli_fixtures import (
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    UNKNOWN_TABLE_ARGUMENT,
    CliRun,
    CountingSessions,
    ResourceRecordingEnvironment,
    memory_environment,
    put_config_object,
    resource_problems,
    resourced_environment,
    run_cli,
    write_config,
)

STRICT = {"preset": "strict"}
FOREIGN_DEPLOYMENT = "other-prod"
ONE_MINUTE = timedelta(minutes=1)
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"
FIRST_FILE = "quantity-1.parquet"
SECOND_FILE = "quantity-2.parquet"
PLAIN_FILE = "plain.parquet"
BLOCKED_FILE = "bad.parquet"
MISSING_FILE = "nope.parquet"
FIRST_URI = inventory_key(FIRST_FILE).uri
SECOND_URI = inventory_key(SECOND_FILE).uri
GERMAN_SECOND_URI = inventory_key(SECOND_FILE, "de").uri
PLAIN_URI = inventory_key(PLAIN_FILE).uri
BLOCKED_URI = inventory_key(BLOCKED_FILE).uri
MISSING_URI = inventory_key(MISSING_FILE).uri
FROM_FIRST = ("--from", FIRST_URI)
FROM_BOTH = ("--from", FIRST_URI, SECOND_URI)
FROM_PLAIN = ("--from", PLAIN_URI)
LATEST_ONE = ("--latest", "1")
LATEST_TWO = ("--latest", "2")
TABLE_LINE = f"table: {TABLE_ARGUMENT}"
MERGE_LINE = "  apply: column_added quantity (- -> int)"
TARGET_WITH_QUANTITY = "target: id bigint, name string, quantity int"
TARGET_WITHOUT_QUANTITY = "target: id bigint, name string"
BLOCKED_REASON_LINE = "  reason: type_conflict name (string -> bigint)"
UNREADABLE_REASON_LINE = f"  reason: {MISSING_URI} was not found in the object store"
PLAN_FROM_FIRST = [
    TABLE_LINE,
    f"{FIRST_URI}: merged",
    MERGE_LINE,
    TARGET_WITH_QUANTITY,
]
PLAN_FROM_BOTH = [
    TABLE_LINE,
    f"{FIRST_URI}: merged",
    MERGE_LINE,
    f"{SECOND_URI}: unchanged",
    TARGET_WITH_QUANTITY,
]
PLAN_LATEST_ONE = [
    TABLE_LINE,
    f"{SECOND_URI}: merged",
    MERGE_LINE,
    TARGET_WITH_QUANTITY,
]
PLAN_FROM_PLAIN = [TABLE_LINE, f"{PLAIN_URI}: unchanged", TARGET_WITHOUT_QUANTITY]
EVOLVED_FROM_FIRST = ["decision: evolved", *PLAN_FROM_FIRST]
NOTHING_TO_READMIT = "nothing to readmit"
READMITTED_AS_REGISTERED = [
    f"readmitted {SECOND_URI} -> registered",
    f"readmitted {FIRST_URI} -> registered",
    "readmitted 2 items: registered=2",
]
READMITTED_AS_QUARANTINED = [
    f"readmitted {SECOND_URI} -> quarantined",
    f"readmitted {FIRST_URI} -> quarantined",
    "readmitted 2 items: quarantined=2",
]
RESUMED_AS_REGISTERED = [
    f"resumed {FIRST_URI} -> registered",
    f"resumed {SECOND_URI} -> registered",
    "resumed 2 items: registered=2",
]
DRY_RUN_AND_APPLY = [
    pytest.param((), id="dry-run"),
    pytest.param(("--apply",), id="apply"),
]
EVERY_MODE = [
    pytest.param((), id="dry-run"),
    pytest.param(("--readmit",), id="dry-run-with-readmit"),
    pytest.param(("--apply",), id="apply"),
    pytest.param(("--apply", "--readmit"), id="apply-with-readmit"),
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


class BusOutageEnvironment(MemoryCliEnvironment):
    def full_ports(self, resources: CliResources) -> RuntimePorts:
        unreachable = UnreachableSink(BUS_SINK_NAME, "bus unreachable")

        return with_event_bus_sink(super().full_ports(resources), unreachable)


class OwnershipLostCatalog(InMemoryCatalog):
    def update_schema(
        self, table: CatalogTable, schema: Schema, *, change_id: str | None = None
    ) -> None:
        raise NotOwned(table.ref, FOREIGN_DEPLOYMENT, DEPLOYMENT)


class DyingReceipts(InMemoryReceiptStore):
    def __init__(self, clock: Clock) -> None:
        super().__init__(clock)
        self.is_dying_on_claim = False

    def claim(self, version: ObjectVersion, lease: timedelta) -> Claim:
        if self.is_dying_on_claim:
            raise ProcessDied

        return super().claim(version, lease)


@dataclass(frozen=True, slots=True)
class CrashableMemory:
    memory: InMemoryPorts
    receipts: DyingReceipts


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


def inventory_schema_of(memory: InMemoryPorts) -> Schema:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return table.schema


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


def delivered_since(memory: InMemoryPorts, before: Observed) -> tuple[Envelope, ...]:
    return memory.log.published[len(before.published) :]


def types_of(envelopes: tuple[Envelope, ...]) -> list[EventType]:
    return [envelope.type for envelope in envelopes]


def of_type(envelopes: tuple[Envelope, ...], event_type: EventType) -> list[Envelope]:
    return [envelope for envelope in envelopes if envelope.type is event_type]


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


@pytest.fixture
def memory() -> InMemoryPorts:
    memory = strict_table_memory()
    quarantine_quantity_file(memory, FIRST_FILE)
    quarantine_quantity_file(memory, SECOND_FILE)
    put_unrelated_files(memory)

    return memory


@pytest.fixture
def lone_quarantine_memory() -> InMemoryPorts:
    memory = strict_table_memory()
    quarantine_quantity_file(memory, FIRST_FILE)

    return memory


@pytest.fixture
def clean_memory() -> InMemoryPorts:
    memory = strict_table_memory()
    put_inventory_object(memory, FIRST_FILE, inventory_with_quantity_parquet())
    put_unrelated_files(memory)

    return memory


@pytest.fixture
def stranded_memory() -> InMemoryPorts:
    memory = strict_table_memory()
    stranded = quarantine_quantity_file(memory, FIRST_FILE)
    quarantine_quantity_file(memory, SECOND_FILE, region="de")
    assert memory.receipts.reopen(stranded)

    return memory


@pytest.fixture
def crashable() -> CrashableMemory:
    memory = new_memory_ports()
    receipts = DyingReceipts(memory.clock)
    memory.receipts = receipts
    create_inventory_table(memory, parse_config(strict_config_document()))
    quarantine_quantity_file(memory, FIRST_FILE)
    quarantine_quantity_file(memory, SECOND_FILE)

    return CrashableMemory(memory, receipts)


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, strict_config_document()))


class TestSchemaRefreshDryRun:
    def test_prints_the_plan_of_the_refresh(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_FROM_FIRST
        assert run.stderr == ""

    def test_plans_every_file_given(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_BOTH, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_FROM_BOTH

    @pytest.mark.parametrize(
        ("source", "plan"),
        [
            pytest.param(LATEST_ONE, PLAN_LATEST_ONE, id="latest-one"),
            pytest.param(LATEST_TWO, PLAN_FROM_BOTH, id="latest-two"),
        ],
    )
    def test_plans_the_files_of_the_latest_receipts(
        self,
        environment: MemoryCliEnvironment,
        config_path: str,
        source: tuple[str, ...],
        plan: list[str],
    ) -> None:
        run = refresh(config_path, *source, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == plan

    def test_lists_a_file_matching_the_table_as_unchanged(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_PLAIN, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_FROM_PLAIN

    def test_lists_a_file_that_would_be_blocked_with_its_reason(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, "--from", BLOCKED_URI, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            TABLE_LINE,
            f"{BLOCKED_URI}: blocked",
            BLOCKED_REASON_LINE,
            TARGET_WITHOUT_QUANTITY,
        ]

    def test_lists_a_file_missing_from_the_object_store_as_unreadable(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, "--from", MISSING_URI, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            TABLE_LINE,
            f"{MISSING_URI}: unreadable",
            UNREADABLE_REASON_LINE,
            TARGET_WITHOUT_QUANTITY,
        ]

    def test_lists_no_file_when_the_table_has_no_receipts(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            "--latest",
            "3",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [TABLE_LINE, TARGET_WITHOUT_QUANTITY]

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(FROM_BOTH, id="from"),
            pytest.param(LATEST_TWO, id="latest"),
        ],
    )
    def test_writes_nothing_to_the_catalog_the_state_store_or_the_sinks(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        source: tuple[str, ...],
    ) -> None:
        before = observe(memory)

        run = refresh(config_path, *source, environment=environment)

        assert run.exit_code == 0
        assert observe(memory) == before
        assert inventory_schema_of(memory) == INVENTORY_SCHEMA

    def test_reports_the_plan_as_not_applied_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "schema refresh",
            "ok": True,
            "applied": False,
            "lines": PLAN_FROM_FIRST,
        }


class TestSchemaRefreshDryRunWithReadmit:
    def test_lists_the_objects_the_readmission_would_retry_newest_first(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, "--readmit", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == [
            *PLAN_FROM_FIRST,
            "would readmit 2 objects:",
            f"  {SECOND_URI}",
            f"  {FIRST_URI}",
        ]

    def test_uses_the_singular_for_a_single_object(
        self, lone_quarantine_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--readmit",
            environment=resourced_environment(lone_quarantine_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            *PLAN_FROM_FIRST,
            "would readmit 1 object:",
            f"  {FIRST_URI}",
        ]

    def test_says_so_when_nothing_would_be_readmitted(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            "--readmit",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [*PLAN_FROM_PLAIN, NOTHING_TO_READMIT]

    def test_lists_a_file_left_reopened_by_an_interrupted_readmission_after_the_quarantined_ones(
        self, stranded_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--readmit",
            environment=resourced_environment(stranded_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            *PLAN_FROM_FIRST,
            "would readmit 2 objects:",
            f"  {GERMAN_SECOND_URI}",
            f"  {FIRST_URI}",
        ]

    def test_writes_reopens_and_ingests_nothing(
        self,
        stranded_memory: InMemoryPorts,
        config_path: str,
    ) -> None:
        before = observe(stranded_memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            "--readmit",
            environment=resourced_environment(stranded_memory),
        )

        assert run.exit_code == 0
        assert observe(stranded_memory) == before
        assert before.reopened != ()

    def test_reports_the_objects_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path, *FROM_FIRST, "--readmit", "--json", environment=environment
        )

        assert run.exit_code == 0
        assert run.report() == {
            "schemaVersion": 1,
            "command": "schema refresh",
            "ok": True,
            "applied": False,
            "lines": [
                *PLAN_FROM_FIRST,
                "would readmit 2 objects:",
                f"  {SECOND_URI}",
                f"  {FIRST_URI}",
            ],
            "wouldReadmit": [SECOND_URI, FIRST_URI],
        }

    def test_reports_an_empty_list_in_json_when_nothing_would_be_readmitted(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            "--readmit",
            "--json",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 0
        assert run.report()["wouldReadmit"] == []


class TestSchemaRefreshApply:
    def test_prints_the_decision_and_the_plan(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == EVOLVED_FROM_FIRST
        assert run.stderr == ""

    def test_merges_the_files_into_the_catalog_schema(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY

    def test_records_the_change_as_applied(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        statuses = [change.status for change in memory.state.changes(INVENTORY_REF)]
        assert statuses == [ChangeStatus.QUARANTINED, ChangeStatus.APPLIED]

    def test_delivers_a_schema_change_caused_by_the_refresh_with_the_correlation_id(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        [envelope] = of_type(delivered_since(memory, before), EventType.SCHEMA_CHANGED)
        assert envelope.detail["cause"] == "refresh"
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == "cli-1"
        assert envelope.deployment == DEPLOYMENT
        assert envelope.table == INVENTORY_REF.name

    def test_merges_the_files_of_the_latest_receipts(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = refresh(config_path, *LATEST_TWO, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == ["decision: evolved", *PLAN_FROM_BOTH]
        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY

    def test_merges_the_mergeable_files_next_to_a_blocked_one(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = refresh(
            config_path,
            "--from",
            BLOCKED_URI,
            FIRST_URI,
            "--apply",
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            "decision: evolved",
            TABLE_LINE,
            f"{BLOCKED_URI}: blocked",
            BLOCKED_REASON_LINE,
            f"{FIRST_URI}: merged",
            MERGE_LINE,
            TARGET_WITH_QUANTITY,
        ]
        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY

    def test_reports_the_unchanged_decision_when_the_files_match_the_table(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        run = refresh(config_path, *FROM_PLAIN, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == ["decision: unchanged", *PLAN_FROM_PLAIN]
        assert observe(memory) == before

    def test_leaves_the_quarantined_files_alone_without_the_readmit_flag(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        run = refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        assert run.exit_code == 0
        after = observe(memory)
        assert after.quarantined == before.quarantined
        assert after.committed == before.committed
        assert after.reopened == ()
        assert after.partitions == ()

    def test_reports_the_decision_as_applied_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path, *FROM_FIRST, "--apply", "--json", environment=environment
        )

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "schema refresh",
            "ok": True,
            "applied": True,
            "lines": EVOLVED_FROM_FIRST,
            "decision": "evolved",
        }

    def test_accepts_the_flags_before_the_arguments(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "schema",
            "refresh",
            "--apply",
            "--json",
            config_path,
            "--table",
            TABLE_ARGUMENT,
            *LATEST_ONE,
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.report()["applied"] is True
        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY

    def test_reads_the_config_from_an_object(self, memory: InMemoryPorts) -> None:
        config_uri = put_config_object(memory, strict_config_document())

        run = refresh(
            config_uri,
            *FROM_FIRST,
            "--apply",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY


class TestSchemaRefreshApplyWithReadmit:
    def test_readmits_the_quarantined_objects_and_prints_each_outcome_then_a_summary(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [*EVOLVED_FROM_FIRST, *READMITTED_AS_REGISTERED]
        assert run.stderr == ""

    def test_registers_the_partition_and_commits_the_receipts(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            environment=environment,
        )

        after = observe(memory)
        assert after.quarantined == ()
        assert after.reopened == ()
        assert set(after.committed) == set(before.quarantined)
        assert [partition.values for partition in after.partitions] == [("us",)]

    def test_uses_one_correlation_id_for_the_refresh_and_the_readmission(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            environment=environment,
        )

        delivered = delivered_since(memory, before)
        assert types_of(delivered) == [
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        ]
        assert {envelope.correlation_id for envelope in delivered} == {"cli-1"}
        assert {envelope.origin for envelope in delivered} == {EventOrigin.OPERATOR}
        assert environment.correlation_id() == "cli-2"

    def test_reports_the_requarantined_objects_when_the_files_did_not_change_the_table(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            "--apply",
            "--readmit",
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            "decision: unchanged",
            *PLAN_FROM_PLAIN,
            *READMITTED_AS_QUARANTINED,
        ]

    def test_says_so_when_there_is_nothing_to_readmit(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            "--apply",
            "--readmit",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            "decision: unchanged",
            *PLAN_FROM_PLAIN,
            NOTHING_TO_READMIT,
        ]

    def test_reports_the_outcomes_in_json_next_to_the_lines(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            "--json",
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.report() == {
            "schemaVersion": 1,
            "command": "schema refresh",
            "ok": True,
            "applied": True,
            "lines": [*EVOLVED_FROM_FIRST, *READMITTED_AS_REGISTERED],
            "decision": "evolved",
            "resumed": [],
            "readmitted": reported(
                (SECOND_URI, IngestOutcome.REGISTERED),
                (FIRST_URI, IngestOutcome.REGISTERED),
            ),
        }

    def test_reports_an_empty_readmission_in_json(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_PLAIN,
            "--apply",
            "--readmit",
            "--json",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 0
        assert run.report()["resumed"] == []
        assert run.report()["readmitted"] == []


class TestSchemaRefreshResume:
    def test_resumes_first_then_refreshes_then_readmits(
        self, stranded_memory: InMemoryPorts, config_path: str
    ) -> None:
        before = observe(stranded_memory)

        run = refresh(
            config_path,
            *LATEST_TWO,
            "--apply",
            "--readmit",
            environment=resourced_environment(stranded_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[:3] == [
            f"resumed {FIRST_URI} -> quarantined",
            "resumed 1 items: quarantined=1",
            "decision: evolved",
        ]
        assert sorted(run.stdout_lines[-3:-1]) == sorted(
            [
                f"readmitted {FIRST_URI} -> registered",
                f"readmitted {GERMAN_SECOND_URI} -> registered",
            ]
        )
        assert run.stdout_lines[-1] == "readmitted 2 items: registered=2"
        assert types_of(delivered_since(stranded_memory, before)) == [
            EventType.SCHEMA_QUARANTINED,
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
            EventType.PARTITION_AVAILABLE,
        ]

    def test_lets_the_rerun_of_an_interrupted_readmission_refresh_the_receipts_it_ingested(
        self, crashable: CrashableMemory, config_path: str
    ) -> None:
        memory = crashable.memory
        crashable.receipts.is_dying_on_claim = True
        with pytest.raises(ProcessDied):
            refresh(
                config_path,
                *LATEST_TWO,
                "--apply",
                "--readmit",
                environment=resourced_environment(memory),
            )
        crashable.receipts.is_dying_on_claim = False
        stranded = observe(memory)

        run = refresh(
            config_path,
            *LATEST_TWO,
            "--apply",
            "--readmit",
            environment=resourced_environment(memory),
        )

        assert len(stranded.reopened) == 2
        assert stranded.quarantined == ()
        assert stranded.committed == ()
        assert run.exit_code == 0
        assert run.stdout_lines[:4] == [*RESUMED_AS_REGISTERED, "decision: unchanged"]
        assert run.stdout_lines[-1] == NOTHING_TO_READMIT
        after = observe(memory)
        assert after.reopened == ()
        assert after.quarantined == ()
        assert set(after.committed) == set(stranded.reopened)

    def test_delivers_what_the_resume_registers_under_the_correlation_id_of_the_run(
        self, crashable: CrashableMemory, config_path: str
    ) -> None:
        memory = crashable.memory
        crashable.receipts.is_dying_on_claim = True
        with pytest.raises(ProcessDied):
            refresh(
                config_path,
                *LATEST_TWO,
                "--apply",
                "--readmit",
                environment=resourced_environment(memory),
            )
        crashable.receipts.is_dying_on_claim = False
        before = observe(memory)
        environment = resourced_environment(memory)

        refresh(
            config_path, *LATEST_TWO, "--apply", "--readmit", environment=environment
        )

        [envelope] = delivered_since(memory, before)
        assert envelope.type is EventType.PARTITION_AVAILABLE
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == "cli-1"
        assert environment.correlation_id() == "cli-2"

    def test_reports_the_resumed_objects_in_json(
        self, crashable: CrashableMemory, config_path: str
    ) -> None:
        memory = crashable.memory
        crashable.receipts.is_dying_on_claim = True
        with pytest.raises(ProcessDied):
            refresh(
                config_path,
                *LATEST_TWO,
                "--apply",
                "--readmit",
                environment=resourced_environment(memory),
            )
        crashable.receipts.is_dying_on_claim = False

        run = refresh(
            config_path,
            *LATEST_TWO,
            "--apply",
            "--readmit",
            "--json",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        report = run.report()
        assert report["decision"] == "unchanged"
        assert report["resumed"] == reported(
            (FIRST_URI, IngestOutcome.REGISTERED),
            (SECOND_URI, IngestOutcome.REGISTERED),
        )
        assert report["readmitted"] == []

    def test_fails_to_find_the_receipts_of_an_interrupted_readmission_without_the_readmit_flag(
        self, crashable: CrashableMemory, config_path: str
    ) -> None:
        memory = crashable.memory
        crashable.receipts.is_dying_on_claim = True
        with pytest.raises(ProcessDied):
            refresh(
                config_path,
                *LATEST_TWO,
                "--apply",
                "--readmit",
                environment=resourced_environment(memory),
            )
        crashable.receipts.is_dying_on_claim = False
        before = observe(memory)

        run = refresh(
            config_path,
            *LATEST_TWO,
            "--apply",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stderr == (
            f"crawlio schema refresh: no file can be merged into {TABLE_ARGUMENT}\n"
        )
        assert observe(memory) == before

    def test_prints_no_resume_line_when_nothing_was_left_reopened(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            environment=environment,
        )

        assert run.exit_code == 0
        assert not any(line.startswith("resumed") for line in run.stdout_lines)

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param(("--apply",), id="apply"),
            pytest.param((), id="dry-run"),
            pytest.param(("--readmit",), id="dry-run-with-readmit"),
        ],
    )
    def test_leaves_the_reopened_files_alone_unless_the_apply_comes_with_the_readmit_flag(
        self,
        stranded_memory: InMemoryPorts,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        before = observe(stranded_memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            environment=resourced_environment(stranded_memory),
        )

        assert run.exit_code == 0
        after = observe(stranded_memory)
        assert after.reopened == before.reopened != ()
        assert after.committed == before.committed
        assert after.quarantined == before.quarantined
        assert not any(line.startswith("resumed") for line in run.stdout_lines)


class TestSchemaRefreshHeldBack:
    @pytest.fixture
    def lost_ownership_memory(self) -> InMemoryPorts:
        memory = new_memory_ports()
        memory.catalog = OwnershipLostCatalog()
        create_inventory_table(memory, parse_config(strict_config_document()))
        quarantine_quantity_file(memory, FIRST_FILE)
        quarantine_quantity_file(memory, SECOND_FILE)

        return memory

    def test_reports_the_decision_and_leaves_the_table_alone(
        self, lost_ownership_memory: InMemoryPorts, config_path: str
    ) -> None:
        before = observe(lost_ownership_memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            environment=resourced_environment(lost_ownership_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["decision: not_owned", *PLAN_FROM_FIRST]
        after = observe(lost_ownership_memory)
        assert replace(after, changes=before.changes) == before

    def test_skips_the_readmission_and_says_why(
        self, lost_ownership_memory: InMemoryPorts, config_path: str
    ) -> None:
        before = observe(lost_ownership_memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            environment=resourced_environment(lost_ownership_memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines == [
            "decision: not_owned",
            *PLAN_FROM_FIRST,
            "readmission skipped: the refresh decision was not_owned",
        ]
        after = observe(lost_ownership_memory)
        assert replace(after, changes=before.changes) == before

    def test_reports_the_skipped_readmission_in_json(
        self, lost_ownership_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--readmit",
            "--json",
            environment=resourced_environment(lost_ownership_memory),
        )

        assert run.exit_code == 0
        report = run.report()
        assert report["ok"] is True
        assert report["applied"] is True
        assert report["decision"] == "not_owned"
        assert report["resumed"] == []
        assert report["readmitted"] == []


class TestSchemaRefreshRefusals:
    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_table_missing_from_the_configuration_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        before = observe(memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            table=UNKNOWN_TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: {UNKNOWN_TABLE_ARGUMENT} "
            "is not in the configuration\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_table_missing_from_the_catalog(
        self, config_path: str, options: tuple[str, ...]
    ) -> None:
        memory = new_memory_ports()

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: {TABLE_ARGUMENT} does not exist in the catalog\n"
        )

    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_table_owned_by_another_deployment_and_writes_nothing(
        self, config_path: str, options: tuple[str, ...]
    ) -> None:
        memory = new_memory_ports()
        foreign = parse_config(
            {**strict_config_document(), "deployment": FOREIGN_DEPLOYMENT}
        )
        create_inventory_table(memory, foreign)
        put_inventory_object(memory, FIRST_FILE, inventory_with_quantity_parquet())
        before = observe(memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: {TABLE_ARGUMENT} is not owned by {DEPLOYMENT}\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param(f"s3://{BUCKET}/elsewhere/x.parquet", id="other-prefix"),
            pytest.param("s3://other-bucket/x.parquet", id="other-bucket"),
        ],
    )
    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_file_outside_the_table_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
        uri: str,
    ) -> None:
        before = observe(memory)

        run = refresh(
            config_path, "--from", FIRST_URI, uri, *options, environment=environment
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: {uri} cannot be refreshed into "
            f"{TABLE_ARGUMENT}: it is untracked\n"
        )
        assert observe(memory) == before

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param(BLOCKED_URI, id="blocked"),
            pytest.param(MISSING_URI, id="unreadable"),
        ],
    )
    def test_refuses_to_apply_when_no_file_can_be_merged(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        uri: str,
    ) -> None:
        before = observe(memory)

        run = refresh(config_path, "--from", uri, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: no file can be merged into {TABLE_ARGUMENT}\n"
        )
        assert observe(memory) == before

    def test_refuses_to_apply_the_latest_receipts_of_a_table_without_any(
        self, clean_memory: InMemoryPorts, config_path: str
    ) -> None:
        before = observe(clean_memory)

        run = refresh(
            config_path,
            "--latest",
            "3",
            "--apply",
            environment=resourced_environment(clean_memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio schema refresh: no file can be merged into {TABLE_ARGUMENT}\n"
        )
        assert observe(clean_memory) == before

    @pytest.mark.parametrize("count", ["0", "-1"])
    @pytest.mark.parametrize("options", EVERY_MODE)
    def test_refuses_a_latest_count_below_one_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
        count: str,
    ) -> None:
        before = observe(memory)

        run = refresh(config_path, "--latest", count, *options, environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            "crawlio schema refresh: refreshing from receipts needs a count "
            f"of 1 or more, got {count}\n"
        )
        assert observe(memory) == before

    def test_reports_a_refusal_as_a_json_error(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = refresh(
            config_path,
            *FROM_FIRST,
            "--json",
            table=UNKNOWN_TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "schema refresh",
            "ok": False,
            "error": {
                "type": "RefreshError",
                "message": f"{UNKNOWN_TABLE_ARGUMENT} is not in the configuration",
            },
        }


class TestSchemaRefreshDeliveryFailure:
    @pytest.fixture
    def bus_config_path(self, tmp_path: Path) -> str:
        document = config_document(sinks=[event_bus_sink()], evolution=STRICT)

        return str(write_config(tmp_path, document))

    def test_lets_a_failed_delivery_propagate(
        self, memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        environment = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)

        with pytest.raises(DeliveryFailed):
            refresh(bus_config_path, *FROM_FIRST, "--apply", environment=environment)

    def test_completes_the_refresh_when_the_apply_is_rerun_after_the_outage(
        self, memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        outage = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)
        with pytest.raises(DeliveryFailed):
            refresh(bus_config_path, *FROM_FIRST, "--apply", environment=outage)

        run = refresh(
            bus_config_path,
            *FROM_FIRST,
            "--apply",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 0
        assert inventory_schema_of(memory) == INVENTORY_WITH_QUANTITY
        statuses = [change.status for change in memory.state.changes(INVENTORY_REF)]
        assert statuses == [ChangeStatus.QUARANTINED, ChangeStatus.APPLIED]
        [envelope] = memory.bus(BUS_NAME).published
        assert envelope.type is EventType.SCHEMA_CHANGED
        assert envelope.detail["cause"] == "refresh"
        assert envelope.correlation_id == "cli-1"


class TestSchemaRefreshResources:
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_resolves_each_resource_from_its_own_flag_or_variable(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            "--state-table",
            FLAG_STATE_TABLE,
            "--archive",
            FLAG_ARCHIVE_URI,
            environment=environment,
        )

        assert run.exit_code == 0
        assert environment.resources_seen == [
            CliResources(
                FLAG_STATE_TABLE, OBJECTS_TABLE, S3Location.parse(FLAG_ARCHIVE_URI)
            )
        ]

    def test_resolves_the_objects_table_from_its_flag(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        refresh(
            config_path,
            *FROM_FIRST,
            "--apply",
            "--objects-table",
            FLAG_OBJECTS_TABLE,
            environment=environment,
        )

        assert environment.resources_seen == [
            CliResources(STATE_TABLE, FLAG_OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    def test_resolves_the_resources_from_the_environment(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        refresh(config_path, *FROM_FIRST, "--apply", environment=environment)

        assert environment.resources_seen == [
            CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_lists_every_missing_resource_before_writing_anything(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        before = observe(memory)

        run = refresh(
            config_path,
            *FROM_FIRST,
            *options,
            environment=memory_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio schema refresh: {resource_problems()}\n"
        assert observe(memory) == before


class TestSchemaRefreshArguments:
    def test_requires_the_refresh_subcommand(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = run_cli("schema", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "refresh" in run.stderr

    def test_rejects_an_unknown_subcommand(
        self, environment: MemoryCliEnvironment
    ) -> None:
        run = run_cli("schema", "merge", environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "merge" in run.stderr

    def test_requires_a_config(self, environment: MemoryCliEnvironment) -> None:
        run = run_cli(
            "schema",
            "refresh",
            "--table",
            TABLE_ARGUMENT,
            *FROM_FIRST,
            environment=environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "config" in run.stderr

    def test_requires_a_table(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "schema", "refresh", config_path, *FROM_FIRST, environment=environment
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "--table" in run.stderr

    def test_requires_a_source_of_files(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "--from" in run.stderr
        assert "--latest" in run.stderr

    def test_rejects_both_sources_of_files_together(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, *LATEST_ONE, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "--from" in run.stderr
        assert "--latest" in run.stderr

    @pytest.mark.parametrize(
        "value",
        [
            "https://example-lake/lake/inventory/part-0.parquet",
            "example-lake/lake/inventory/part-0.parquet",
            "s3://example-lake",
            "s3://example-lake/",
            "s3:///part-0.parquet",
            "",
        ],
    )
    def test_rejects_a_from_value_that_is_not_an_object_uri(
        self, environment: MemoryCliEnvironment, config_path: str, value: str
    ) -> None:
        run = refresh(config_path, "--from", value, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --from:" in run.stderr

    def test_rejects_a_single_bad_value_among_good_ones(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = refresh(
            config_path,
            "--from",
            FIRST_URI,
            f"s3://{BUCKET}",
            environment=environment,
        )

        assert run.exit_code == 2
        assert "argument --from:" in run.stderr

    @pytest.mark.parametrize("value", ["abc", "1.5", ""])
    def test_rejects_a_latest_count_that_is_not_an_integer(
        self, environment: MemoryCliEnvironment, config_path: str, value: str
    ) -> None:
        run = refresh(config_path, "--latest", value, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --latest:" in run.stderr

    @pytest.mark.parametrize("table", ["inventory", "example_db.inventory.extra", ""])
    def test_rejects_a_malformed_table(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = refresh(config_path, *FROM_FIRST, table=table, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr

    @pytest.mark.parametrize(
        "arguments",
        [
            pytest.param(("--latest", "abc"), id="latest-not-an-integer"),
            pytest.param(("--from", "example-lake/x"), id="from-not-a-uri"),
            pytest.param((), id="no-source"),
        ],
    )
    def test_creates_no_aws_session_for_a_usage_error(
        self, config_path: str, arguments: tuple[str, ...]
    ) -> None:
        sessions = CountingSessions()
        environment = AwsCliEnvironment({}, sessions)

        run = refresh(config_path, *arguments, environment=environment)

        assert run.exit_code == 2
        assert "invalid choice" not in run.stderr
        assert sessions.created == 0
