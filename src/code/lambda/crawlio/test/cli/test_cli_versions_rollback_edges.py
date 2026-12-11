from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.rollback import rollback_change_id
from crawlio.application.versions import VersionPruner
from crawlio.cli import main
from crawlio.cli.environment import AwsCliEnvironment, CliEnvironment, CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.config.document import CrawlioConfig
from crawlio.domain.catalog import CatalogTable, TableVersion
from crawlio.domain.events import Envelope
from crawlio.domain.evolution import (
    EvolutionAction,
    ResolutionMode,
    ResolvedChange,
    SchemaComparator,
)
from crawlio.domain.identity import ObjectVersion, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
)
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.errors import TransientError
from crawlio.ports.table_versions import TableVersions

from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CUSTOMERS,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    OTHER_DATABASE,
    RATES,
    SHADOW_REF,
    UnreachableSink,
    config_document,
    contract_named,
    create_inventory_table,
    event_bus_sink,
    inventory_key,
    log_sink,
    new_memory_ports,
    parse_config,
    table_entry,
    with_event_bus_sink,
)
from .cli_fixtures import (
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    CliRun,
    CountingSessions,
    memory_environment,
    resource_problems,
    resourced_environment,
    run_cli,
    write_config,
)

ONE_HOUR = timedelta(hours=1)
NO_TIME = timedelta(0)
EXPORT = "export"
DELETE = "delete"
EXPORT_URI = f"s3://{BUCKET}/exports/"
BUCKET_ROOT = S3Location(BUCKET, "")
CUSTOMERS_REF = TableRef(DATABASE, CUSTOMERS)
RATES_REF = TableRef(DATABASE, RATES)
INVENTORY_VERSION_IDS = ["1", "2", "3", "4"]
SHADOW_VERSION_IDS = ["5", "6", "7"]
CUSTOMERS_VERSION_IDS = ["8", "9"]
RATES_VERSION_IDS = ["10"]
PLAN_LINES = ["keep 4", "keep 3", "prune 2", "prune 1"]
KEEP_EVERYTHING_LINES = ["keep 4", "keep 3", "keep 2", "keep 1"]
HUGE_KEEP = "1" + "0" * 30
HUGE_NEGATIVE_KEEP = "-" + "9" * 30
PRUNE_OPTIONS = {
    "--database": DATABASE,
    "--table": INVENTORY,
    "--keep": "2",
    "--export": EXPORT_URI,
}
PRUNE_WORDS = tuple(word for pair in PRUNE_OPTIONS.items() for word in pair)

CHANGE_ID = "change-1"
SECOND_CHANGE_ID = "change-2"
RATES_CHANGE_ID = "rates-change-1"
FOREIGN_DEPLOYMENT = "other-prod"
SAMPLE_SIZE = 2048
SAMPLE_ETAG = "etag-1"
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
PRICED_SCHEMA = INVENTORY_WITH_QUANTITY.with_columns((Column.of("price", "double"),))
COMPARATOR = SchemaComparator(ResolutionMode.BY_NAME)
TABLE_REFS = (INVENTORY_REF, RATES_REF)
ROLLBACK_PLAN_HEAD = [
    f"change {CHANGE_ID} (applied)",
    "  column_added quantity (- -> int)",
    "current table version 2",
]
NO_PARTITIONS_LINE = "no partitions were created after the change"
ROLLBACK_WORDS = ("--table", TABLE_ARGUMENT, "--change", CHANGE_ID)
NOT_APPLIED_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLIED
]
DRY_RUN_AND_APPLY = [
    pytest.param((), id="dry-run"),
    pytest.param(("--apply",), id="apply"),
]


class OperationJournal:
    def __init__(self) -> None:
        self.operations: list[str] = []
        self.exported_names: list[str] = []
        self.deleted_ids: list[str] = []

    @property
    def exports_precede_deletes(self) -> bool:
        exports = self.operations.count(EXPORT)
        deletes = self.operations.count(DELETE)
        expected = [EXPORT] * exports + [DELETE] * deletes

        return exports > 0 and deletes > 0 and self.operations == expected

    def record_export(self, name: str) -> None:
        self.operations.append(EXPORT)
        self.exported_names.append(name)

    def record_delete(self, version_ids: Sequence[str]) -> None:
        self.operations.append(DELETE)
        self.deleted_ids.extend(version_ids)


class JournalingVersions:
    def __init__(self, delegate: TableVersions, journal: OperationJournal) -> None:
        self._delegate = delegate
        self._journal = journal

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        return self._delegate.list_versions(ref)

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        self._journal.record_delete(version_ids)
        self._delegate.delete_versions(ref, version_ids)


class JournalingArchive(InMemoryArchive):
    def __init__(
        self,
        location: S3Location,
        journal: OperationJournal,
        exports_before_outage: int | None,
    ) -> None:
        super().__init__(location)
        self._journal = journal
        self._exports_before_outage = exports_before_outage

    def put(self, name: str, payload: bytes) -> str:
        if self._is_out():
            raise TransientError("put", "ThrottlingException")
        self._journal.record_export(name)

        return super().put(name, payload)

    def _is_out(self) -> bool:
        limit = self._exports_before_outage

        return limit is not None and len(self._journal.exported_names) >= limit


class JournalingEnvironment(MemoryCliEnvironment):
    def __init__(
        self,
        ports: InMemoryPorts,
        journal: OperationJournal,
        exports_before_outage: int | None = None,
    ) -> None:
        super().__init__(ports)
        self._journal = journal
        self._exports_before_outage = exports_before_outage
        self._versions = JournalingVersions(ports.table_versions, journal)
        self._archives: dict[S3Location, JournalingArchive] = {}

    def table_versions(self) -> TableVersions:
        return self._versions

    def export_archive(self, location: S3Location) -> InMemoryArchive:
        if location not in self._archives:
            self._archives[location] = JournalingArchive(
                location, self._journal, self._exports_before_outage
            )

        return self._archives[location]


class CorrelationCountingEnvironment(MemoryCliEnvironment):
    def __init__(self, ports: InMemoryPorts, environment: Mapping[str, str]) -> None:
        super().__init__(ports, environment)
        self.correlation_ids_drawn: list[str] = []

    def correlation_id(self) -> str:
        drawn = super().correlation_id()
        self.correlation_ids_drawn.append(drawn)

        return drawn


class BusOutageEnvironment(MemoryCliEnvironment):
    def full_ports(self, resources: CliResources) -> RuntimePorts:
        unreachable = UnreachableSink(BUS_SINK_NAME, "bus unreachable")

        return with_event_bus_sink(super().full_ports(resources), unreachable)


@dataclass(frozen=True, slots=True)
class Observed:
    tables: tuple[CatalogTable | None, ...]
    changes: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]
    bus_published: tuple[Envelope, ...]


def seed_versions(
    memory: InMemoryPorts, table: TableRef, count: int, tick: timedelta = ONE_HOUR
) -> None:
    for number in range(1, count + 1):
        memory.table_versions.add(table, f"{table.name} snapshot {number}")
        memory.clock.advance(tick)


def remaining_ids(memory: InMemoryPorts, table: TableRef = INVENTORY_REF) -> list[str]:
    return sorted(
        version.version_id for version in memory.table_versions.list_versions(table)
    )


def export_name(
    version_id: str, database: str = DATABASE, table: str = INVENTORY
) -> str:
    return f"versions/{database}/{table}/{version_id}.json"


def options_with(flag: str, value: str) -> dict[str, str]:
    return {**PRUNE_OPTIONS, flag: value}


def prune(
    *flags: str,
    options: Mapping[str, str] = PRUNE_OPTIONS,
    environment: CliEnvironment | None = None,
) -> CliRun:
    words = [word for pair in options.items() for word in pair]

    return run_cli("versions", "prune", *words, *flags, environment=environment)


def resolved_changes(before: Schema, after: Schema) -> tuple[ResolvedChange, ...]:
    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in COMPARATOR.compare(before, after).changes
    )


def record_change_after(
    memory: InMemoryPorts, table: TableRef, change_id: str, after: Schema
) -> ChangeRecord:
    before = memory.catalog.get_table(table)
    assert before is not None
    memory.catalog.update_schema(before, after)
    change = ChangeRecord(
        id=change_id,
        table=table,
        status=ChangeStatus.APPLIED,
        changes=resolved_changes(before.schema, after),
        observed_fingerprint=after.fingerprint(),
        sample_object=ObjectVersion(inventory_key(), SAMPLE_SIZE, SAMPLE_ETAG),
        previous_snapshot=InlineSnapshot.of(before.snapshot),
        created_at=memory.clock.now(),
        base_version_id=before.version_id,
        target_fingerprint=after.fingerprint(),
    )
    memory.state.record_change(change)

    return change


def two_table_document(
    sinks: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    return config_document(
        tables=[table_entry(INVENTORY), table_entry(RATES)], sinks=sinks
    )


def create_rates_table(memory: InMemoryPorts, config: CrawlioConfig) -> None:
    contract = contract_named(config, RATES)
    memory.catalog.create_table(StorageFormats().new_table(contract, INVENTORY_SCHEMA))


def lake_with_inventory_change(with_rates_table: bool = True) -> InMemoryPorts:
    memory = new_memory_ports()
    config = parse_config(two_table_document([log_sink()]))
    create_inventory_table(memory, config)
    if with_rates_table:
        create_rates_table(memory, config)
    record_change_after(memory, INVENTORY_REF, CHANGE_ID, INVENTORY_WITH_QUANTITY)

    return memory


def foreign_owned_lake() -> InMemoryPorts:
    memory = new_memory_ports()
    foreign = parse_config(
        {**two_table_document([log_sink()]), "deployment": FOREIGN_DEPLOYMENT}
    )
    create_inventory_table(memory, foreign)
    record_change_after(memory, INVENTORY_REF, CHANGE_ID, INVENTORY_WITH_QUANTITY)

    return memory


def record_with_status(
    memory: InMemoryPorts, change_id: str, status: ChangeStatus
) -> None:
    original = recorded_change(memory, CHANGE_ID)
    memory.state.record_change(replace(original, id=change_id, status=status))


def record_without_snapshot(memory: InMemoryPorts, change_id: str) -> None:
    original = recorded_change(memory, CHANGE_ID)
    memory.state.record_change(replace(original, id=change_id, previous_snapshot=None))


def record_change_of_another_table(memory: InMemoryPorts, change_id: str) -> None:
    original = recorded_change(memory, CHANGE_ID)
    memory.state.record_change(replace(original, id=change_id, table=RATES_REF))


def save_partition(
    memory: InMemoryPorts,
    table: TableRef,
    region: str,
    status: PartitionStatus,
    at: datetime,
) -> None:
    partition = PartitionRef(table, ("region",), (region,))
    location = S3Location(BUCKET, f"lake/{table.name}/region={region}/")
    empty_since = at if status is PartitionStatus.EMPTY_CANDIDATE else None
    memory.state.save_partition(
        PartitionState(partition, status, location, empty_since, at)
    )


def partition_line(region: str) -> str:
    return f"  {region} at s3://{BUCKET}/lake/inventory/region={region}/"


def recorded_change(
    memory: InMemoryPorts, change_id: str, table: TableRef = INVENTORY_REF
) -> ChangeRecord:
    change = memory.state.find_change(table, change_id)
    assert change is not None

    return change


def rollback_record_of(
    memory: InMemoryPorts, change_id: str = CHANGE_ID
) -> ChangeRecord:
    return recorded_change(
        memory, rollback_change_id(recorded_change(memory, change_id))
    )


def schema_of(memory: InMemoryPorts, table: TableRef = INVENTORY_REF) -> Schema:
    current = memory.catalog.get_table(table)
    assert current is not None

    return current.schema


def observe(memory: InMemoryPorts) -> Observed:
    return Observed(
        tuple(memory.catalog.get_table(ref) for ref in TABLE_REFS),
        tuple(change for ref in TABLE_REFS for change in memory.state.changes(ref)),
        memory.log.published,
        memory.bus(BUS_NAME).published,
    )


def rollback(
    config: str,
    *options: str,
    table: str = TABLE_ARGUMENT,
    change_id: str = CHANGE_ID,
    environment: CliEnvironment | None = None,
) -> CliRun:
    return run_cli(
        "rollback",
        config,
        "--table",
        table,
        "--change",
        change_id,
        *options,
        environment=environment,
    )


@pytest.fixture
def versioned_memory() -> InMemoryPorts:
    memory = new_memory_ports()
    seed_versions(memory, INVENTORY_REF, len(INVENTORY_VERSION_IDS))
    seed_versions(memory, SHADOW_REF, len(SHADOW_VERSION_IDS))
    seed_versions(memory, CUSTOMERS_REF, len(CUSTOMERS_VERSION_IDS))
    seed_versions(memory, RATES_REF, len(RATES_VERSION_IDS))

    return memory


@pytest.fixture
def versioned_environment(versioned_memory: InMemoryPorts) -> MemoryCliEnvironment:
    return memory_environment(versioned_memory)


@pytest.fixture
def rollback_memory() -> InMemoryPorts:
    return lake_with_inventory_change()


@pytest.fixture
def rollback_environment(rollback_memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(rollback_memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, two_table_document([log_sink()])))


@pytest.fixture
def bus_config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, two_table_document([event_bus_sink()])))


@pytest.fixture
def sessions() -> CountingSessions:
    return CountingSessions()


class TestVersionsPruneKeepBoundaries:
    @pytest.mark.parametrize("keep", ["4", "5", "1000", HUGE_KEEP])
    def test_changes_nothing_when_keep_reaches_the_number_of_versions(
        self, versioned_memory: InMemoryPorts, keep: str
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)

        run = prune(
            "--apply", options=options_with("--keep", keep), environment=environment
        )

        assert run.exit_code == 0
        assert run.stdout_lines == KEEP_EVERYTHING_LINES
        assert run.stderr == ""
        assert journal.operations == []
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_succeeds_without_pruning_when_a_table_has_exactly_the_minimum_keep(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)
        keep = str(VersionPruner.MINIMUM_KEEP)

        run = prune(
            "--apply",
            options={**options_with("--keep", keep), "--table": CUSTOMERS},
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 9", "keep 8"]
        assert journal.operations == []
        assert remaining_ids(versioned_memory, CUSTOMERS_REF) == CUSTOMERS_VERSION_IDS

    @pytest.mark.parametrize("flags", [(), ("--apply",)])
    def test_succeeds_for_a_table_with_fewer_versions_than_the_minimum_keep(
        self, versioned_memory: InMemoryPorts, flags: tuple[str, ...]
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)

        run = prune(
            *flags,
            options={**PRUNE_OPTIONS, "--table": RATES},
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 10"]
        assert run.stderr == ""
        assert journal.operations == []
        assert remaining_ids(versioned_memory, RATES_REF) == RATES_VERSION_IDS

    def test_keeps_the_numerically_newest_versions_updated_at_the_same_instant(
        self,
    ) -> None:
        memory = new_memory_ports()
        seed_versions(memory, INVENTORY_REF, 12, tick=NO_TIME)

        run = prune(
            "--apply",
            options=options_with("--keep", "3"),
            environment=memory_environment(memory),
        )

        assert run.exit_code == 0
        assert run.stdout_lines[:3] == ["keep 12", "keep 11", "keep 10"]
        assert remaining_ids(memory) == ["10", "11", "12"]

    @pytest.mark.parametrize("keep", ["1", "0", HUGE_NEGATIVE_KEEP])
    def test_refuses_a_keep_below_the_minimum_before_noticing_a_missing_table(
        self, versioned_environment: MemoryCliEnvironment, keep: str
    ) -> None:
        run = prune(
            options={**options_with("--keep", keep), "--table": "missing"},
            environment=versioned_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio versions prune: at least 2 versions must be kept, got {keep}\n"
        )

    @pytest.mark.parametrize(
        "keep",
        [
            "0x10",
            "1e3",
            "3.0",
            " ",
            "-",
            pytest.param("9" * 5000, id="more-digits-than-python-converts"),
        ],
    )
    def test_rejects_a_keep_that_python_cannot_read_as_a_plain_integer(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
        keep: str,
    ) -> None:
        run = prune(
            "--apply",
            options=options_with("--keep", keep),
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --keep:" in run.stderr
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_rejects_a_keep_flag_without_a_value(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = run_cli(
            "versions",
            "prune",
            "--database",
            DATABASE,
            "--table",
            INVENTORY,
            "--export",
            EXPORT_URI,
            "--keep",
            "--apply",
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --keep: expected one argument" in run.stderr
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_accepts_every_option_in_its_equals_form(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = run_cli(
            "versions",
            "prune",
            f"--database={DATABASE}",
            f"--table={INVENTORY}",
            "--keep=3",
            f"--export={EXPORT_URI}",
            "--apply",
            environment=versioned_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 4", "keep 3", "keep 2", "prune 1"]
        assert remaining_ids(versioned_memory) == ["2", "3", "4"]


class TestVersionsPruneOrdering:
    def test_treats_an_abbreviated_apply_flag_as_a_usage_error_and_deletes_nothing(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = prune("--ap", environment=versioned_environment)

        assert run.exit_code == 2
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_a_dry_run_never_touches_the_archive_or_the_versions(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(
            versioned_memory, journal, exports_before_outage=0
        )

        run = prune(environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert journal.operations == []
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_apply_exports_every_pruned_version_before_it_deletes_any(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)

        run = prune("--apply", environment=environment)

        assert run.exit_code == 0
        assert journal.exports_precede_deletes
        assert sorted(journal.exported_names) == [export_name("1"), export_name("2")]
        assert sorted(journal.deleted_ids) == ["1", "2"]

    @pytest.mark.parametrize("exports_before_outage", [0, 1])
    def test_a_failing_export_propagates_and_deletes_nothing(
        self, versioned_memory: InMemoryPorts, exports_before_outage: int
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(
            versioned_memory, journal, exports_before_outage
        )

        with pytest.raises(TransientError):
            prune("--apply", environment=environment)

        assert DELETE not in journal.operations
        assert len(journal.exported_names) == exports_before_outage
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_a_rerun_after_a_failed_export_prunes_what_is_left(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        outage = JournalingEnvironment(
            versioned_memory, OperationJournal(), exports_before_outage=1
        )
        with pytest.raises(TransientError):
            prune("--apply", environment=outage)

        run = prune("--apply", environment=memory_environment(versioned_memory))

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert remaining_ids(versioned_memory) == ["3", "4"]

    def test_applying_twice_exports_and_deletes_only_once(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)
        prune("--apply", environment=environment)

        run = prune("--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 4", "keep 3"]
        assert journal.operations == [EXPORT, EXPORT, DELETE]


class TestVersionsPruneTableNames:
    def test_reads_upper_case_names_as_the_lower_case_table(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = prune(
            "--apply",
            options={
                **PRUNE_OPTIONS,
                "--database": DATABASE.upper(),
                "--table": INVENTORY.upper(),
            },
            environment=versioned_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert remaining_ids(versioned_memory) == ["3", "4"]

    def test_reports_an_upper_case_table_without_versions_by_its_lower_case_name(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            options={**PRUNE_OPTIONS, "--table": "MISSING"},
            environment=versioned_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == (
            f"crawlio versions prune: table {DATABASE}.missing has no versions\n"
        )

    @pytest.mark.parametrize("flag", ["--database", "--table"])
    @pytest.mark.parametrize("blank", [" ", "   ", "\t"])
    def test_rejects_a_blank_name(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
        flag: str,
        blank: str,
    ) -> None:
        run = prune(
            "--apply",
            options=options_with(flag, blank),
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert f"argument {flag}:" in run.stderr
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    @pytest.mark.parametrize("flag", ["--database", "--table"])
    def test_rejects_a_name_that_is_a_database_and_table_pair(
        self, versioned_environment: MemoryCliEnvironment, flag: str
    ) -> None:
        run = prune(
            options=options_with(flag, f"{DATABASE}.{INVENTORY}"),
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert f"argument {flag}:" in run.stderr

    def test_prunes_only_the_database_it_names(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = prune(
            "--apply",
            options={**PRUNE_OPTIONS, "--database": OTHER_DATABASE},
            environment=versioned_environment,
        )

        assert run.exit_code == 0
        assert run.stdout_lines == ["keep 7", "keep 6", "prune 5"]
        assert remaining_ids(versioned_memory, SHADOW_REF) == ["6", "7"]
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS

    def test_exports_under_the_database_and_table_that_it_prunes(
        self, versioned_memory: InMemoryPorts
    ) -> None:
        journal = OperationJournal()
        environment = JournalingEnvironment(versioned_memory, journal)

        prune(
            "--apply",
            options={**PRUNE_OPTIONS, "--database": OTHER_DATABASE},
            environment=environment,
        )

        assert journal.exported_names == [export_name("5", OTHER_DATABASE)]


class TestVersionsPruneExportLocation:
    def test_exports_to_the_bucket_root_when_the_export_names_only_a_bucket(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply",
            options=options_with("--export", f"s3://{BUCKET}"),
            environment=versioned_environment,
        )

        archive = versioned_environment.exports[BUCKET_ROOT]
        exported = archive.get(f"s3://{BUCKET}/{export_name('1')}")
        assert run.exit_code == 0
        assert exported == b"inventory snapshot 1"

    @pytest.mark.parametrize(
        "export",
        [
            "S3://example-lake/exports/",
            "s3://ab/exports/",
            "s3://example-/exports/",
            "s3://192.168.0.1/exports/",
            "s3:// /exports/",
            " ",
        ],
    )
    def test_rejects_an_export_that_is_not_a_usable_s3_location(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
        export: str,
    ) -> None:
        run = prune(
            "--apply",
            options=options_with("--export", export),
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --export:" in run.stderr
        assert remaining_ids(versioned_memory) == INVENTORY_VERSION_IDS
        assert versioned_environment.exports == {}


class TestVersionsPruneJson:
    def test_reports_a_no_op_prune_as_ok_with_every_version_kept(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply",
            "--json",
            options=options_with("--keep", "10"),
            environment=versioned_environment,
        )

        report = run.report()
        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.stdout.count("\n") == 1
        assert report["ok"] is True
        assert report["command"] == "versions prune"
        assert report["lines"] == KEEP_EVERYTHING_LINES

    def test_keeps_stdout_one_document_at_the_most_verbose_log_level(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply",
            "--json",
            "--log-level",
            "DEBUG",
            environment=versioned_environment,
        )

        assert run.exit_code == 0
        assert run.stdout.count("\n") == 1
        assert run.report()["lines"] == PLAN_LINES
        assert run.logged_records() == []

    def test_leaves_a_usage_error_as_text_on_stderr(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--json",
            options=options_with("--keep", "many"),
            environment=versioned_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith("usage: crawlio versions prune")

    def test_reports_the_keep_refusal_before_the_missing_table_in_json(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--json",
            options={**options_with("--keep", "0"), "--table": "missing"},
            environment=versioned_environment,
        )

        assert run.exit_code == 1
        assert run.stdout.count("\n") == 1
        assert run.reported_error() == {
            "type": "VersionPruneError",
            "message": "at least 2 versions must be kept, got 0",
        }

    def test_reports_a_refusal_without_an_applied_flag_or_lines(
        self, versioned_environment: MemoryCliEnvironment
    ) -> None:
        run = prune(
            "--apply",
            "--json",
            options=options_with("--keep", "1"),
            environment=versioned_environment,
        )

        report = run.report()
        assert report["ok"] is False
        assert "applied" not in report
        assert "lines" not in report

    def test_places_the_json_and_log_flags_after_the_last_option(
        self,
        versioned_memory: InMemoryPorts,
        versioned_environment: MemoryCliEnvironment,
    ) -> None:
        run = run_cli(
            "versions",
            "prune",
            *PRUNE_WORDS,
            "--apply",
            "--json",
            "--log-level",
            "ERROR",
            environment=versioned_environment,
        )

        assert run.exit_code == 0
        assert run.report()["applied"] is True
        assert remaining_ids(versioned_memory) == ["3", "4"]


class TestVersionsParser:
    @pytest.mark.parametrize(
        ("arguments", "usage"),
        [
            pytest.param(("versions",), "usage: crawlio versions", id="no-subcommand"),
            pytest.param(
                ("versions", "compact"), "usage: crawlio versions", id="unknown"
            ),
            pytest.param(
                ("versions", "PRUNE", *PRUNE_WORDS),
                "usage: crawlio versions",
                id="upper-case-subcommand",
            ),
            pytest.param(
                ("versions", "pru", *PRUNE_WORDS),
                "usage: crawlio versions",
                id="abbreviated-subcommand",
            ),
            pytest.param(
                ("versions", "", *PRUNE_WORDS),
                "usage: crawlio versions",
                id="empty-subcommand",
            ),
            pytest.param(
                ("versions", "rollback"),
                "usage: crawlio versions",
                id="top-level-command-under-the-group",
            ),
            pytest.param(
                ("versions", "--json", "prune", *PRUNE_WORDS),
                "usage: crawlio",
                id="json-before-the-subcommand",
            ),
            pytest.param(
                ("versions", "--log-level", "INFO", "prune", *PRUNE_WORDS),
                "usage: crawlio",
                id="level-before-the-subcommand",
            ),
            pytest.param(
                ("prune", *PRUNE_WORDS), "usage: crawlio", id="prune-without-the-group"
            ),
        ],
    )
    def test_returns_two_with_the_usage_on_stderr_and_no_aws_session(
        self, sessions: CountingSessions, arguments: tuple[str, ...], usage: str
    ) -> None:
        run = run_cli(*arguments, environment=AwsCliEnvironment({}, sessions))

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith(usage)
        assert sessions.created == 0

    @pytest.mark.parametrize(
        ("arguments", "usage", "mentions"),
        [
            pytest.param(
                ("versions", "--help"),
                "usage: crawlio versions",
                ["prune"],
                id="group",
            ),
            pytest.param(
                ("versions", "prune", "--help"),
                "usage: crawlio versions prune",
                ["--database", "--table", "--keep", "--export", "--apply", "--json"],
                id="subcommand",
            ),
            pytest.param(
                ("versions", "prune", "--keep", "3", "--help"),
                "usage: crawlio versions prune",
                ["--export"],
                id="subcommand-after-some-options",
            ),
            pytest.param(
                ("versions", "prune", "--json", "--help"),
                "usage: crawlio versions prune",
                ["--keep"],
                id="subcommand-with-json",
            ),
            pytest.param(
                ("rollback", "--help"),
                "usage: crawlio rollback",
                ["--table", "--change", "--apply", "--json"],
                id="rollback",
            ),
            pytest.param(
                ("rollback", "--apply", "--json", "--help"),
                "usage: crawlio rollback",
                ["--change"],
                id="rollback-after-flags",
            ),
            pytest.param(
                ("--help",), "usage: crawlio", ["versions", "rollback"], id="top-level"
            ),
        ],
    )
    def test_prints_help_to_stdout_with_exit_zero_and_no_aws_session(
        self,
        sessions: CountingSessions,
        arguments: tuple[str, ...],
        usage: str,
        mentions: list[str],
    ) -> None:
        run = run_cli(*arguments, environment=AwsCliEnvironment({}, sessions))

        assert run.exit_code == 0
        assert run.stdout.startswith(usage)
        assert all(mention in run.stdout for mention in mentions)
        assert run.stderr == ""
        assert sessions.created == 0


class TestRollbackChangeSelection:
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_change_recorded_for_another_table(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        record_change_of_another_table(rollback_memory, RATES_CHANGE_ID)
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            change_id=RATES_CHANGE_ID,
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: table {TABLE_ARGUMENT} "
            f"has no change {RATES_CHANGE_ID!r}\n"
        )
        assert observe(rollback_memory) == before

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_change_of_this_table_when_named_through_another_table(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            table=f"{DATABASE}.{RATES}",
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == (
            f"crawlio rollback: table {DATABASE}.{RATES} has no change {CHANGE_ID!r}\n"
        )
        assert observe(rollback_memory) == before

    def test_rolls_back_only_the_table_it_names(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        record_change_after(
            rollback_memory, RATES_REF, RATES_CHANGE_ID, INVENTORY_WITH_QUANTITY
        )

        run = rollback(
            config_path,
            "--apply",
            table=f"{DATABASE}.{RATES}",
            change_id=RATES_CHANGE_ID,
            environment=rollback_environment,
        )

        assert run.exit_code == 0
        assert schema_of(rollback_memory, RATES_REF) == INVENTORY_SCHEMA
        assert schema_of(rollback_memory) == INVENTORY_WITH_QUANTITY
        applied = recorded_change(rollback_memory, CHANGE_ID).status
        assert applied is ChangeStatus.APPLIED

    @pytest.mark.parametrize("change_id", ["CHANGE-1", "change-1 ", " change-1", ""])
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_matches_the_change_id_exactly(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
        change_id: str,
    ) -> None:
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            change_id=change_id,
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: table {TABLE_ARGUMENT} has no change {change_id!r}\n"
        )
        assert observe(rollback_memory) == before

    def test_reads_an_upper_case_table_argument_as_the_lower_case_table(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = rollback(
            config_path,
            "--apply",
            table=TABLE_ARGUMENT.upper(),
            environment=rollback_environment,
        )

        assert run.exit_code == 0
        assert schema_of(rollback_memory) == INVENTORY_SCHEMA

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_table_that_is_in_the_config_but_missing_from_the_catalog(
        self,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        memory = lake_with_inventory_change(with_rates_table=False)
        record_change_of_another_table(memory, RATES_CHANGE_ID)
        before = observe(memory)

        run = rollback(
            config_path,
            *options,
            table=f"{DATABASE}.{RATES}",
            change_id=RATES_CHANGE_ID,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: table {DATABASE}.{RATES} is not in the catalog\n"
        )
        assert observe(memory) == before


class TestRollbackChangeStatus:
    @pytest.mark.parametrize("status", NOT_APPLIED_STATUSES)
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_change_that_is_not_applied(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
        status: ChangeStatus,
    ) -> None:
        record_with_status(rollback_memory, "other-change", status)
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            change_id="other-change",
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: change 'other-change' is {status.value}; "
            f"only applied changes can be rolled back\n"
        )
        assert observe(rollback_memory) == before

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_an_applied_change_without_a_previous_snapshot(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        record_without_snapshot(rollback_memory, "bare-change")
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            change_id="bare-change",
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == (
            "crawlio rollback: change 'bare-change' has no previous snapshot\n"
        )
        assert observe(rollback_memory) == before

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_to_roll_back_a_rollback(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        rollback(config_path, "--apply", environment=rollback_environment)
        rollback_id = rollback_record_of(rollback_memory).id
        before = observe(rollback_memory)

        run = rollback(
            config_path,
            *options,
            change_id=rollback_id,
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == (
            f"crawlio rollback: change {rollback_id!r} rolls back change "
            f"{CHANGE_ID!r} and cannot be rolled back\n"
        )
        assert observe(rollback_memory) == before

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_change_that_a_later_applied_change_followed(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        rollback_memory.clock.advance(ONE_HOUR)
        record_change_after(
            rollback_memory, INVENTORY_REF, SECOND_CHANGE_ID, PRICED_SCHEMA
        )
        before = observe(rollback_memory)

        run = rollback(config_path, *options, environment=rollback_environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: change {CHANGE_ID!r} was followed by changes "
            f"{[SECOND_CHANGE_ID]}; roll those back first\n"
        )
        assert observe(rollback_memory) == before

    def test_rolls_back_a_chain_of_changes_newest_first_with_one_id_each(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        rollback_memory.clock.advance(ONE_HOUR)
        record_change_after(
            rollback_memory, INVENTORY_REF, SECOND_CHANGE_ID, PRICED_SCHEMA
        )
        environment = resourced_environment(rollback_memory)

        newest = rollback(
            config_path,
            "--apply",
            change_id=SECOND_CHANGE_ID,
            environment=environment,
        )
        oldest = rollback(config_path, "--apply", environment=environment)

        assert newest.exit_code == 0
        assert oldest.exit_code == 0
        assert schema_of(rollback_memory) == INVENTORY_SCHEMA
        correlation_ids = [
            envelope.correlation_id for envelope in rollback_memory.log.published
        ]
        assert correlation_ids == ["cli-1", "cli-2"]
        for change_id in (CHANGE_ID, SECOND_CHANGE_ID):
            rolled_back = recorded_change(rollback_memory, change_id).status
            assert rolled_back is ChangeStatus.ROLLED_BACK


class TestRollbackDryRun:
    def test_treats_an_abbreviated_apply_flag_as_a_usage_error_and_writes_nothing(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        before = observe(rollback_memory)

        run = rollback(
            config_path, "--ap", environment=resourced_environment(rollback_memory)
        )

        assert run.exit_code == 2
        assert observe(rollback_memory) == before

    def test_draws_no_correlation_id_and_delivers_nothing(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = CorrelationCountingEnvironment(
            rollback_memory, RESOURCE_ENVIRONMENT
        )
        before = observe(rollback_memory)

        run = rollback(config_path, environment=environment)

        assert run.exit_code == 0
        assert environment.correlation_ids_drawn == []
        assert observe(rollback_memory) == before

    def test_succeeds_while_the_event_bus_is_unreachable(
        self, rollback_memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        environment = BusOutageEnvironment(rollback_memory, RESOURCE_ENVIRONMENT)
        before = observe(rollback_memory)

        run = rollback(bus_config_path, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines[: len(ROLLBACK_PLAN_HEAD)] == ROLLBACK_PLAN_HEAD
        assert observe(rollback_memory) == before

    def test_gives_the_same_report_every_time_it_is_run(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        first = rollback(config_path, "--json", environment=rollback_environment)

        second = rollback(config_path, "--json", environment=rollback_environment)

        assert first.exit_code == second.exit_code == 0
        assert first.report() == second.report()

    def test_reports_a_plan_for_a_table_another_deployment_owns_without_writing(
        self, config_path: str
    ) -> None:
        memory = foreign_owned_lake()
        before = observe(memory)

        run = rollback(config_path, environment=resourced_environment(memory))

        assert run.exit_code == 0
        assert run.stdout_lines[0] == f"change {CHANGE_ID} (applied)"
        assert observe(memory) == before


class TestRollbackApply:
    def test_draws_exactly_one_correlation_id_and_stamps_the_event_with_it(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = CorrelationCountingEnvironment(
            rollback_memory, RESOURCE_ENVIRONMENT
        )

        run = rollback(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert environment.correlation_ids_drawn == ["cli-1"]
        [envelope] = rollback_memory.log.published
        assert envelope.correlation_id == "cli-1"

    def test_a_dry_run_before_the_apply_does_not_consume_a_correlation_id(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = CorrelationCountingEnvironment(
            rollback_memory, RESOURCE_ENVIRONMENT
        )
        rollback(config_path, environment=environment)
        rollback(config_path, environment=environment)

        rollback(config_path, "--apply", environment=environment)

        [envelope] = rollback_memory.log.published
        assert envelope.correlation_id == "cli-1"

    def test_keeps_stdout_one_document_at_the_most_verbose_log_level(
        self, rollback_environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = rollback(
            config_path,
            "--apply",
            "--json",
            "--log-level",
            "DEBUG",
            environment=rollback_environment,
        )

        assert run.exit_code == 0
        assert run.stdout.count("\n") == 1
        assert run.report()["applied"] is True
        assert run.logged_records() == []

    def test_places_the_json_and_log_flags_after_the_last_option(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "rollback",
            config_path,
            *ROLLBACK_WORDS,
            "--apply",
            "--json",
            "--log-level",
            "ERROR",
            environment=rollback_environment,
        )

        assert run.exit_code == 0
        assert run.report()["lines"] == [*ROLLBACK_PLAN_HEAD, NO_PARTITIONS_LINE]
        assert schema_of(rollback_memory) == INVENTORY_SCHEMA


class TestRollbackPartitions:
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_lists_only_cataloged_partitions_created_at_or_after_the_change(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        after = NOW + ONE_HOUR
        save_partition(
            rollback_memory, INVENTORY_REF, "eu", PartitionStatus.REGISTERED, NOW
        )
        save_partition(
            rollback_memory, INVENTORY_REF, "fr", PartitionStatus.EMPTY_CANDIDATE, after
        )
        save_partition(
            rollback_memory, INVENTORY_REF, "us", PartitionStatus.QUARANTINED, after
        )
        save_partition(
            rollback_memory, INVENTORY_REF, "de", PartitionStatus.REMOVED, after
        )
        save_partition(
            rollback_memory, RATES_REF, "es", PartitionStatus.REGISTERED, after
        )

        run = rollback(config_path, *options, environment=rollback_environment)

        assert run.exit_code == 0
        assert run.stdout_lines[len(ROLLBACK_PLAN_HEAD) :] == [
            "partitions created after the change (they stay as they are):",
            partition_line("eu"),
            partition_line("fr"),
        ]


class TestRollbackDeliveryFailure:
    def test_leaves_the_rollback_pending_and_the_change_applied(
        self, rollback_memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        environment = BusOutageEnvironment(rollback_memory, RESOURCE_ENVIRONMENT)

        with pytest.raises(DeliveryFailed):
            rollback(bus_config_path, "--apply", environment=environment)

        original = recorded_change(rollback_memory, CHANGE_ID)
        assert original.status is ChangeStatus.APPLIED
        assert rollback_record_of(rollback_memory).status is ChangeStatus.APPLYING
        assert schema_of(rollback_memory) == INVENTORY_SCHEMA
        assert rollback_memory.bus(BUS_NAME).published == ()

    def test_writes_no_report_to_stdout_in_json_mode(
        self, rollback_memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        environment = BusOutageEnvironment(rollback_memory, RESOURCE_ENVIRONMENT)
        stdout = StringIO()

        with pytest.raises(DeliveryFailed):
            main(
                ["rollback", bus_config_path, *ROLLBACK_WORDS, "--apply", "--json"],
                environment=environment,
                stdout=stdout,
                stderr=StringIO(),
            )

        assert stdout.getvalue() == ""


class TestRollbackJson:
    def test_reports_a_change_that_is_not_applied_as_a_json_error(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        record_with_status(rollback_memory, "other-change", ChangeStatus.PROPOSED)

        run = rollback(
            config_path,
            "--json",
            change_id="other-change",
            environment=rollback_environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.stdout.count("\n") == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "rollback",
            "ok": False,
            "error": {
                "type": "RollbackError",
                "message": (
                    "change 'other-change' is proposed; "
                    "only applied changes can be rolled back"
                ),
            },
        }

    def test_reports_a_table_missing_from_the_catalog_as_a_json_error(
        self, config_path: str
    ) -> None:
        memory = lake_with_inventory_change(with_rates_table=False)
        record_change_of_another_table(memory, RATES_CHANGE_ID)

        run = rollback(
            config_path,
            "--json",
            table=f"{DATABASE}.{RATES}",
            change_id=RATES_CHANGE_ID,
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.reported_error() == {
            "type": "RollbackError",
            "message": f"table {DATABASE}.{RATES} is not in the catalog",
        }

    def test_reports_missing_resources_as_a_json_error(
        self, rollback_memory: InMemoryPorts, config_path: str
    ) -> None:
        run = rollback(
            config_path, "--json", environment=memory_environment(rollback_memory)
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.reported_error() == {
            "type": "CliResourcesError",
            "message": str(resource_problems()),
        }

    def test_reports_a_config_that_cannot_be_read_as_a_json_error(
        self,
        rollback_environment: MemoryCliEnvironment,
        tmp_path: Path,
    ) -> None:
        absent = str(tmp_path / "absent.json")

        run = rollback(absent, "--json", environment=rollback_environment)

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report()["ok"] is False

    def test_reports_the_partitions_of_a_dry_run_in_the_lines(
        self,
        rollback_memory: InMemoryPorts,
        rollback_environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        save_partition(
            rollback_memory,
            INVENTORY_REF,
            "eu",
            PartitionStatus.REGISTERED,
            NOW + ONE_HOUR,
        )

        run = rollback(config_path, "--json", environment=rollback_environment)

        assert run.exit_code == 0
        assert run.report()["lines"] == [
            *ROLLBACK_PLAN_HEAD,
            "partitions created after the change (they stay as they are):",
            partition_line("eu"),
        ]

    def test_leaves_a_usage_error_as_text_on_stderr(
        self, rollback_environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "rollback",
            config_path,
            "--table",
            TABLE_ARGUMENT,
            "--json",
            environment=rollback_environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith("usage: crawlio rollback")
        assert "--change" in run.stderr


class TestRollbackParser:
    @pytest.mark.parametrize(
        "arguments",
        [
            pytest.param((), id="no-arguments"),
            pytest.param(("--apply",), id="only-a-flag"),
            pytest.param(("crawlio.config.json", "extra", *ROLLBACK_WORDS), id="extra"),
            pytest.param(
                ("crawlio.config.json", *ROLLBACK_WORDS, "--frobnicate"),
                id="unknown-option",
            ),
            pytest.param(
                ("crawlio.config.json", *ROLLBACK_WORDS, "--log-level", "LOUD"),
                id="unknown-log-level",
            ),
            pytest.param(
                ("crawlio.config.json", *ROLLBACK_WORDS, "--change", "--apply"),
                id="change-without-a-value",
            ),
        ],
    )
    def test_returns_two_with_the_usage_on_stderr_and_no_aws_session(
        self, sessions: CountingSessions, arguments: tuple[str, ...]
    ) -> None:
        run = run_cli(
            "rollback", *arguments, environment=AwsCliEnvironment({}, sessions)
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert run.stderr.startswith("usage: crawlio")
        assert sessions.created == 0
