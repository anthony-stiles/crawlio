from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from crawlio.application.event_delivery import DeliveryFailed
from crawlio.application.rollback import rollback_change_id
from crawlio.cli.environment import CliEnvironment, CliResources
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.domain.evolution import (
    EvolutionAction,
    ResolutionMode,
    ResolvedChange,
    SchemaComparator,
)
from crawlio.domain.identity import ObjectVersion, PartitionRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema
from crawlio.domain.state import (
    ChangeRecord,
    ChangeStatus,
    InlineSnapshot,
    PartitionState,
    PartitionStatus,
)
from crawlio.handlers.memory_runtime import InMemoryPorts
from crawlio.handlers.runtime import RuntimePorts
from crawlio.ports.catalog import NotOwned

from ..handlers.aws_fixtures import ARCHIVE_URI, OBJECTS_TABLE, STATE_TABLE
from ..handlers.runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    DEPLOYMENT,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    UnreachableSink,
    config_document,
    create_inventory_table,
    event_bus_sink,
    inventory_config,
    inventory_key,
    log_sink,
    new_memory_ports,
    parse_config,
    with_event_bus_sink,
)
from .cli_fixtures import (
    RESOURCE_ENVIRONMENT,
    TABLE_ARGUMENT,
    UNKNOWN_TABLE_ARGUMENT,
    CliRun,
    ResourceRecordingEnvironment,
    memory_environment,
    put_config_object,
    resource_problems,
    resourced_environment,
    run_cli,
    write_config,
)

CHANGE_ID = "change-1"
UNKNOWN_CHANGE_ID = "change-9"
FOREIGN_DEPLOYMENT = "other-prod"
ONE_HOUR = timedelta(hours=1)
SAMPLE_SIZE = 2048
SAMPLE_ETAG = "etag-1"
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
FLAG_STATE_TABLE = "flag-state"
FLAG_OBJECTS_TABLE = "flag-objects"
FLAG_ARCHIVE_URI = "s3://flag-lake/archive/"
COMPARATOR = SchemaComparator(ResolutionMode.BY_NAME)
CHANGE_LINES = [
    f"change {CHANGE_ID} (applied)",
    "  column_added quantity (- -> int)",
    "current table version 2",
]
NO_PARTITIONS_LINE = "no partitions were created after the change"
PLAN_LINES = [*CHANGE_LINES, NO_PARTITIONS_LINE]
PARTITION_LINES = [
    *CHANGE_LINES,
    "partitions created after the change (they stay as they are):",
    f"  de at s3://{BUCKET}/lake/inventory/region=de/",
    f"  us at s3://{BUCKET}/lake/inventory/region=us/",
]
DRY_RUN_AND_APPLY = [
    pytest.param((), id="dry-run"),
    pytest.param(("--apply",), id="apply"),
]


@dataclass(frozen=True, slots=True)
class Observed:
    table: CatalogTable | None
    changes: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]


class BusOutageEnvironment(MemoryCliEnvironment):
    def full_ports(self, resources: CliResources) -> RuntimePorts:
        unreachable = UnreachableSink(BUS_SINK_NAME, "bus unreachable")

        return with_event_bus_sink(super().full_ports(resources), unreachable)


def resolved_additions() -> tuple[ResolvedChange, ...]:
    difference = COMPARATOR.compare(INVENTORY_SCHEMA, INVENTORY_WITH_QUANTITY)

    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in difference.changes
    )


def evolve_inventory(memory: InMemoryPorts) -> None:
    before = memory.catalog.get_table(INVENTORY_REF)
    assert before is not None
    memory.catalog.update_schema(before, INVENTORY_WITH_QUANTITY)
    memory.state.record_change(
        ChangeRecord(
            id=CHANGE_ID,
            table=INVENTORY_REF,
            status=ChangeStatus.APPLIED,
            changes=resolved_additions(),
            observed_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
            sample_object=ObjectVersion(inventory_key(), SAMPLE_SIZE, SAMPLE_ETAG),
            previous_snapshot=InlineSnapshot.of(before.snapshot),
            created_at=memory.clock.now(),
            base_version_id=before.version_id,
            target_fingerprint=INVENTORY_WITH_QUANTITY.fingerprint(),
        )
    )


def register_partition(memory: InMemoryPorts, region: str, at: datetime) -> None:
    partition = PartitionRef(INVENTORY_REF, ("region",), (region,))
    location = S3Location(BUCKET, f"lake/inventory/region={region}/")
    memory.state.save_partition(
        PartitionState(partition, PartitionStatus.REGISTERED, location, None, at)
    )


def register_partitions_around_the_change(memory: InMemoryPorts) -> None:
    register_partition(memory, "eu", NOW - ONE_HOUR)
    register_partition(memory, "us", NOW + ONE_HOUR)
    register_partition(memory, "de", NOW + ONE_HOUR)


def foreign_owned_memory() -> InMemoryPorts:
    memory = new_memory_ports()
    foreign = parse_config({**config_document(), "deployment": FOREIGN_DEPLOYMENT})
    create_inventory_table(memory, foreign)
    evolve_inventory(memory)

    return memory


def not_owned_by_this_deployment() -> NotOwned:
    return NotOwned(INVENTORY_REF, FOREIGN_DEPLOYMENT, DEPLOYMENT)


def recorded_change(memory: InMemoryPorts, change_id: str) -> ChangeRecord:
    change = memory.state.find_change(INVENTORY_REF, change_id)
    assert change is not None

    return change


def rollback_record_of(memory: InMemoryPorts) -> ChangeRecord:
    original = recorded_change(memory, CHANGE_ID)

    return recorded_change(memory, rollback_change_id(original))


def inventory_schema_of(memory: InMemoryPorts) -> Schema:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return table.schema


def observe(memory: InMemoryPorts) -> Observed:
    return Observed(
        memory.catalog.get_table(INVENTORY_REF),
        tuple(memory.state.changes(INVENTORY_REF)),
        memory.log.published,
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
def memory() -> InMemoryPorts:
    memory = new_memory_ports()
    create_inventory_table(memory, inventory_config())
    evolve_inventory(memory)

    return memory


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return resourced_environment(memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path, config_document(sinks=[log_sink()])))


class TestRollbackDryRun:
    def test_prints_the_plan_of_the_rollback(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = rollback(config_path, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert run.stderr == ""

    def test_writes_nothing_to_the_catalog_the_state_store_or_the_sinks(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        run = rollback(config_path, environment=environment)

        assert run.exit_code == 0
        assert observe(memory) == before

    def test_reports_the_plan_as_not_applied_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = rollback(config_path, "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "rollback",
            "ok": True,
            "applied": False,
            "lines": PLAN_LINES,
        }


class TestRollbackPartitions:
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_lists_the_partitions_created_after_the_change(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        register_partitions_around_the_change(memory)

        run = rollback(config_path, *options, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PARTITION_LINES

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_says_so_when_no_partition_was_created_after_the_change(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        register_partition(memory, "eu", NOW - ONE_HOUR)

        run = rollback(config_path, *options, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines[-1] == NO_PARTITIONS_LINE


class TestRollbackApply:
    def test_restores_the_snapshot_taken_before_the_change(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = rollback(config_path, "--apply", environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == PLAN_LINES
        assert run.stderr == ""
        assert inventory_schema_of(memory) == INVENTORY_SCHEMA

    def test_records_the_rollback_and_marks_the_change_rolled_back(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        rollback(config_path, "--apply", environment=environment)

        assert recorded_change(memory, CHANGE_ID).status is ChangeStatus.ROLLED_BACK
        assert rollback_record_of(memory).status is ChangeStatus.APPLIED

    def test_delivers_a_schema_change_caused_by_the_rollback_with_the_correlation_id(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        rollback(config_path, "--apply", environment=environment)

        [envelope] = memory.log.published
        assert envelope.type is EventType.SCHEMA_CHANGED
        assert envelope.detail["cause"] == "rollback"
        assert envelope.detail["changeId"] == rollback_record_of(memory).id
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == "cli-1"
        assert (envelope.database, envelope.table) == ("example_db", "inventory")

    def test_reports_the_applied_rollback_in_json(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = rollback(config_path, "--apply", "--json", environment=environment)

        assert run.exit_code == 0
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "rollback",
            "ok": True,
            "applied": True,
            "lines": PLAN_LINES,
        }

    def test_accepts_the_flags_before_the_arguments(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "rollback",
            "--apply",
            "--json",
            config_path,
            "--table",
            TABLE_ARGUMENT,
            "--change",
            CHANGE_ID,
            environment=environment,
        )

        assert run.exit_code == 0
        assert run.report()["applied"] is True
        assert inventory_schema_of(memory) == INVENTORY_SCHEMA

    def test_reads_the_config_from_an_object(self, memory: InMemoryPorts) -> None:
        config_uri = put_config_object(memory, config_document(sinks=[log_sink()]))

        run = rollback(config_uri, "--apply", environment=resourced_environment(memory))

        assert run.exit_code == 0
        assert inventory_schema_of(memory) == INVENTORY_SCHEMA


class TestRollbackRefusals:
    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_refuses_a_change_the_table_does_not_have_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
        options: tuple[str, ...],
    ) -> None:
        before = observe(memory)

        run = rollback(
            config_path,
            *options,
            change_id=UNKNOWN_CHANGE_ID,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: table {TABLE_ARGUMENT} "
            f"has no change {UNKNOWN_CHANGE_ID!r}\n"
        )
        assert observe(memory) == before

    def test_refuses_a_change_that_was_already_rolled_back(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        rollback(config_path, "--apply", environment=environment)
        before = observe(memory)

        run = rollback(config_path, "--apply", environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: change {CHANGE_ID!r} is rolled_back; "
            f"only applied changes can be rolled back\n"
        )
        assert observe(memory) == before

    def test_refuses_a_table_that_is_not_in_the_config_and_writes_nothing(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        before = observe(memory)

        run = rollback(
            config_path,
            "--apply",
            table=UNKNOWN_TABLE_ARGUMENT,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio rollback: table {UNKNOWN_TABLE_ARGUMENT} is not in the config\n"
        )
        assert observe(memory) == before

    def test_reports_a_refusal_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = rollback(
            config_path,
            "--apply",
            "--json",
            change_id=UNKNOWN_CHANGE_ID,
            environment=environment,
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "rollback",
            "ok": False,
            "error": {
                "type": "RollbackError",
                "message": f"table {TABLE_ARGUMENT} has no change {UNKNOWN_CHANGE_ID!r}",
            },
        }

    def test_refuses_a_table_owned_by_another_deployment_and_writes_nothing(
        self, config_path: str
    ) -> None:
        memory = foreign_owned_memory()
        before = observe(memory)

        run = rollback(
            config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio rollback: {not_owned_by_this_deployment()}\n"
        assert observe(memory) == before

    def test_reports_a_table_owned_by_another_deployment_as_a_json_error(
        self, config_path: str
    ) -> None:
        memory = foreign_owned_memory()
        before = observe(memory)

        run = rollback(
            config_path,
            "--apply",
            "--json",
            environment=resourced_environment(memory),
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "rollback",
            "ok": False,
            "error": {
                "type": "NotOwned",
                "message": str(not_owned_by_this_deployment()),
            },
        }
        assert observe(memory) == before


class TestRollbackDeliveryFailure:
    @pytest.fixture
    def bus_config_path(self, tmp_path: Path) -> str:
        return str(write_config(tmp_path, config_document(sinks=[event_bus_sink()])))

    def test_lets_a_failed_delivery_propagate(
        self, memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        environment = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)

        with pytest.raises(DeliveryFailed):
            rollback(bus_config_path, "--apply", environment=environment)

    def test_completes_the_rollback_when_the_apply_is_rerun_after_the_outage(
        self, memory: InMemoryPorts, bus_config_path: str
    ) -> None:
        outage = BusOutageEnvironment(memory, RESOURCE_ENVIRONMENT)
        with pytest.raises(DeliveryFailed):
            rollback(bus_config_path, "--apply", environment=outage)

        run = rollback(
            bus_config_path, "--apply", environment=resourced_environment(memory)
        )

        assert run.exit_code == 0
        assert recorded_change(memory, CHANGE_ID).status is ChangeStatus.ROLLED_BACK
        assert rollback_record_of(memory).status is ChangeStatus.APPLIED
        [envelope] = memory.bus(BUS_NAME).published
        assert envelope.detail["cause"] == "rollback"
        assert envelope.correlation_id == "cli-1"


class TestRollbackResources:
    def test_resolves_each_resource_from_its_own_flag_or_variable(
        self, memory: InMemoryPorts, config_path: str
    ) -> None:
        environment = ResourceRecordingEnvironment(memory, RESOURCE_ENVIRONMENT)

        run = rollback(
            config_path,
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

        rollback(
            config_path,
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

        rollback(config_path, "--apply", environment=environment)

        assert environment.resources_seen == [
            CliResources(STATE_TABLE, OBJECTS_TABLE, S3Location.parse(ARCHIVE_URI))
        ]

    @pytest.mark.parametrize("options", DRY_RUN_AND_APPLY)
    def test_lists_every_missing_resource_before_writing_anything(
        self, memory: InMemoryPorts, config_path: str, options: tuple[str, ...]
    ) -> None:
        before = observe(memory)

        run = rollback(config_path, *options, environment=memory_environment(memory))

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == f"crawlio rollback: {resource_problems()}\n"
        assert observe(memory) == before


class TestRollbackArguments:
    def test_requires_a_config(self, environment: MemoryCliEnvironment) -> None:
        run = run_cli(
            "rollback",
            "--table",
            TABLE_ARGUMENT,
            "--change",
            CHANGE_ID,
            environment=environment,
        )

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "config" in run.stderr

    @pytest.mark.parametrize("missing", ["--table", "--change"])
    def test_requires_a_table_and_a_change(
        self, environment: MemoryCliEnvironment, config_path: str, missing: str
    ) -> None:
        options = {"--table": TABLE_ARGUMENT, "--change": CHANGE_ID}
        del options[missing]
        words = [word for pair in options.items() for word in pair]

        run = run_cli("rollback", config_path, *words, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert missing in run.stderr

    @pytest.mark.parametrize("table", ["inventory", "example_db.inventory.extra", ""])
    def test_rejects_a_malformed_table(
        self, environment: MemoryCliEnvironment, config_path: str, table: str
    ) -> None:
        run = rollback(config_path, table=table, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "argument --table:" in run.stderr
