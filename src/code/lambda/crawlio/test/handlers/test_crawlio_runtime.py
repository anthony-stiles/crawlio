import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.application.explain import Explainer
from crawlio.application.ingest import IngestService
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairError,
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.application.readmission import Readmission
from crawlio.application.reconcile import ReconcilePlanner, ReconcileScope
from crawlio.application.rollback import RollbackError, RollbackService
from crawlio.application.schema_committer import CommitDecision
from crawlio.application.schema_refresh import (
    RefreshFileOutcome,
    RefreshFrom,
    SchemaRefresh,
)
from crawlio.application.versions import VersionPruner
from crawlio.config.document import CrawlioConfig
from crawlio.config.registry import ContractRegistry, RegistryError, ResolutionKind
from crawlio.domain.catalog import CHANGE_ID_PARAMETER, OWNER_PARAMETER
from crawlio.domain.contract import TableMode
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.domain.evolution import EvolutionOutcome
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.runtime import CrawlioRuntime

from .runtime_fixtures import (
    BOOTSTRAP_EVENT_TYPES,
    BUCKET,
    BUS_NAME,
    CORRELATION_ID,
    CRAWLIO_VERSION,
    CUSTOMERS,
    DATABASE,
    DEPLOYMENT,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    OTHER_BUS_NAME,
    OTHER_DATABASE,
    RATES,
    REGION_VALUES,
    SHADOW_REF,
    FlakySink,
    SinkFactoryCalls,
    UnreachableSink,
    additive_config,
    bootstrapping_config,
    build_runtime,
    change_schema_outside_crawlio,
    config_document,
    contract_named,
    create_inventory_table,
    created_event,
    daily_inventory_config,
    event_bus_sink,
    filtered_sink,
    inventory_config,
    inventory_key,
    inventory_mode_config,
    inventory_parquet,
    inventory_with_numeric_name_parquet,
    inventory_with_quantity_parquet,
    log_sink,
    memory_ports_with_droppable_catalog,
    new_memory_ports,
    overlapping_config,
    parse_config,
    put_daily_inventory_object,
    put_inventory_object,
    register_item,
    register_item_for_region,
    table_entry,
    with_event_bus_sink,
)

RUNTIME_LOGGER = "crawlio.handlers.runtime"
STRICT_EVOLUTION = {"preset": "strict"}
OPERATOR_CORRELATION_ID = "operator-1"
REFRESH_SERVICES: tuple[tuple[str, type[object]], ...] = (
    ("refresh", SchemaRefresh),
    ("readmission", Readmission),
)
SINK_FAILURE_MESSAGE = "event sink failed"
UNREACHABLE_SINK_NAME = f"eventbridge:{BUS_NAME}"
UNREACHABLE_REASON = "bus unreachable"
SERVICES: tuple[tuple[str, type[object]], ...] = (
    ("registry", ContractRegistry),
    ("ingest", IngestService),
    ("planner", ReconcilePlanner),
    ("repair", PartitionRepair),
    ("explainer", Explainer),
    ("pruner", VersionPruner),
    ("rollback", RollbackService),
)


def ingest_new_object(
    memory: InMemoryPorts, runtime: CrawlioRuntime
) -> Mapping[ObjectEvent, IngestOutcome]:
    event = created_event(put_inventory_object(memory))

    return runtime.ingest.handle_batch([event])


def published_types(sink: RecordingSink | FlakySink) -> list[EventType]:
    return [envelope.type for envelope in sink.published]


def runtime_with_unreachable_bus(
    memory: InMemoryPorts, config_sinks: list[dict[str, object]]
) -> CrawlioRuntime:
    config = bootstrapping_config(config_sinks)
    ports = with_event_bus_sink(
        memory.ports(), UnreachableSink(UNREACHABLE_SINK_NAME, UNREACHABLE_REASON)
    )

    return CrawlioRuntime(config, ports, False, CRAWLIO_VERSION)


def sink_failure_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == RUNTIME_LOGGER and record.getMessage() == SINK_FAILURE_MESSAGE
    ]


class TestRuntimeRegistry:
    def test_holds_a_contract_for_every_configured_table_in_config_order(self) -> None:
        config = parse_config(
            config_document(
                tables=[
                    table_entry(RATES),
                    table_entry(INVENTORY),
                    table_entry(CUSTOMERS),
                ]
            )
        )

        runtime = build_runtime(new_memory_ports(), config)

        assert [contract.name for contract in runtime.registry.contracts] == [
            RATES,
            INVENTORY,
            CUSTOMERS,
        ]

    def test_takes_each_database_from_the_defaults_unless_the_table_overrides_it(
        self,
    ) -> None:
        config = parse_config(
            config_document(
                tables=[
                    table_entry(INVENTORY),
                    table_entry(RATES, database=OTHER_DATABASE),
                ]
            )
        )

        runtime = build_runtime(new_memory_ports(), config)

        assert [
            (contract.database, contract.name)
            for contract in runtime.registry.contracts
        ] == [(DATABASE, INVENTORY), (OTHER_DATABASE, RATES)]

    def test_rejects_a_config_whose_table_locations_overlap(self) -> None:
        config = overlapping_config()

        with pytest.raises(RegistryError, match="overlap"):
            build_runtime(new_memory_ports(), config)


class TestRuntimeInputs:
    def test_exposes_the_config_it_was_built_from(self) -> None:
        config = inventory_config()

        runtime = build_runtime(new_memory_ports(), config)

        assert runtime.config is config

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_exposes_the_dry_run_flag_it_was_built_with(self, dry_run: bool) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config(), dry_run)

        assert runtime.dry_run is dry_run

    def test_exposes_the_archive_and_clock_of_its_ports(self) -> None:
        memory = new_memory_ports()

        runtime = build_runtime(memory, inventory_config())

        assert runtime.archive is memory.archive
        assert runtime.clock is memory.clock

    def test_exposes_the_state_store_of_its_ports(self) -> None:
        memory = new_memory_ports()

        runtime = build_runtime(memory, inventory_config())

        assert runtime.state is memory.state


class TestRuntimeIngest:
    def test_registers_a_new_partition_of_an_existing_table(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        event = created_event(put_inventory_object(memory))
        runtime = build_runtime(memory, config)

        outcomes = runtime.ingest.handle_batch([event])

        descriptor = memory.catalog.partition_descriptor(INVENTORY_REF, REGION_VALUES)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert descriptor.location.uri == f"s3://{BUCKET}/lake/inventory/region=us/"

    def test_evolves_an_existing_table_when_the_config_allows_additive_changes(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = additive_config()
        create_inventory_table(memory, config)
        data = inventory_with_quantity_parquet()
        event = created_event(put_inventory_object(memory, data=data))
        runtime = build_runtime(memory, config)

        outcomes = runtime.ingest.handle_batch([event])

        table = memory.catalog.get_table(INVENTORY_REF)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert set(published_types(memory.log)) == {
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        }

    def test_creates_a_missing_table_when_the_config_bootstraps_it(self) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())

        outcomes = ingest_new_object(memory, runtime)

        table = memory.catalog.get_table(INVENTORY_REF)
        assert list(outcomes.values()) == [IngestOutcome.REGISTERED]
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert table.is_owned_by(DEPLOYMENT)

    def test_announces_the_bootstrap_of_a_table_as_a_schema_change_before_its_partition(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())

        ingest_new_object(memory, runtime)

        schema_changed = memory.log.published[0]
        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES
        assert schema_changed.detail["cause"] == "bootstrap"
        assert schema_changed.detail["previousFingerprint"] is None
        assert schema_changed.detail["changes"] == [
            {
                "kind": "columnAdded",
                "path": column.name,
                "catalogType": None,
                "observedType": column.type.render(),
            }
            for column in INVENTORY_SCHEMA.columns
        ]

    def test_quarantines_an_object_of_a_missing_table_when_bootstrap_is_off(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, inventory_config())

        outcomes = ingest_new_object(memory, runtime)

        [quarantine] = memory.log.published
        assert list(outcomes.values()) == [IngestOutcome.QUARANTINED]
        assert memory.catalog.get_table(INVENTORY_REF) is None
        assert quarantine.type is EventType.SCHEMA_QUARANTINED
        assert quarantine.detail["reason"] == "tableMissing"

    def test_stamps_every_event_of_a_bootstrap_with_the_deployment_and_version(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())

        ingest_new_object(memory, runtime)

        assert [
            (
                envelope.type,
                envelope.deployment,
                envelope.crawlio_version,
                envelope.origin,
                envelope.database,
                envelope.table,
                envelope.correlation_id,
            )
            for envelope in memory.log.published
        ] == [
            (
                event_type,
                DEPLOYMENT,
                CRAWLIO_VERSION,
                EventOrigin.NOTIFICATION,
                DATABASE,
                INVENTORY,
                CORRELATION_ID,
            )
            for event_type in BOOTSTRAP_EVENT_TYPES
        ]

    def test_stamps_events_with_the_time_of_its_clock(self) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        memory.clock.advance(timedelta(hours=1))

        ingest_new_object(memory, runtime)

        assert [
            (envelope.type, envelope.occurred_at) for envelope in memory.log.published
        ] == [
            (event_type, NOW + timedelta(hours=1))
            for event_type in BOOTSTRAP_EVENT_TYPES
        ]

    def test_treats_a_redelivered_object_as_a_duplicate_across_invocations(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        version = put_inventory_object(memory)
        runtime.ingest.handle_batch([created_event(version)])
        runtime.start_invocation()
        published_before_redelivery = memory.log.published
        redelivery = created_event(version, "message-2")

        outcomes = runtime.ingest.handle_batch([redelivery])

        assert outcomes == {redelivery: IngestOutcome.DUPLICATE}
        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES
        assert memory.log.published == published_before_redelivery


class TestRuntimeSinks:
    def test_publishes_to_the_log_sink_when_no_sinks_are_configured(self) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())

        ingest_new_object(memory, runtime)

        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES
        assert memory.bus(BUS_NAME).published == ()

    def test_routes_to_the_bus_of_an_eventbridge_sink_instead_of_the_log(self) -> None:
        memory = new_memory_ports()
        bus = memory.bus(BUS_NAME)
        runtime = build_runtime(memory, bootstrapping_config([event_bus_sink()]))

        ingest_new_object(memory, runtime)

        assert published_types(bus) == BOOTSTRAP_EVENT_TYPES
        assert memory.log.published == ()

    def test_routes_to_every_configured_sink(self) -> None:
        memory = new_memory_ports()
        bus = memory.bus(BUS_NAME)
        audit_bus = memory.bus(OTHER_BUS_NAME)
        sinks = [log_sink(), event_bus_sink(), event_bus_sink(OTHER_BUS_NAME)]
        runtime = build_runtime(memory, bootstrapping_config(sinks))

        ingest_new_object(memory, runtime)

        delivered = [
            [envelope.id for envelope in sink.published]
            for sink in (memory.log, bus, audit_bus)
        ]
        assert len(delivered[0]) == len(BOOTSTRAP_EVENT_TYPES)
        assert delivered[0] == delivered[1] == delivered[2]

    def test_reports_a_sink_that_raises_as_a_warning_naming_the_sink_and_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        memory = new_memory_ports()
        runtime = runtime_with_unreachable_bus(memory, [event_bus_sink()])
        caplog.set_level(logging.WARNING, logger=RUNTIME_LOGGER)

        ingest_new_object(memory, runtime)

        [record] = sink_failure_records(caplog)
        assert record.levelno == logging.WARNING
        assert vars(record)["sink"] == UNREACHABLE_SINK_NAME
        assert vars(record)["error"] == UNREACHABLE_REASON

    def test_attaches_the_sink_error_to_the_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        memory = new_memory_ports()
        runtime = runtime_with_unreachable_bus(memory, [event_bus_sink()])
        caplog.set_level(logging.WARNING, logger=RUNTIME_LOGGER)

        ingest_new_object(memory, runtime)

        [record] = sink_failure_records(caplog)
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], ConnectionError)

    def test_asks_for_a_retry_instead_of_crashing_when_a_sink_raises(self) -> None:
        memory = new_memory_ports()
        runtime = runtime_with_unreachable_bus(memory, [event_bus_sink()])

        outcomes = ingest_new_object(memory, runtime)

        assert list(outcomes.values()) == [IngestOutcome.RETRY]

    def test_keeps_delivering_to_the_other_sinks_when_one_raises(self) -> None:
        memory = new_memory_ports()
        runtime = runtime_with_unreachable_bus(memory, [log_sink(), event_bus_sink()])

        ingest_new_object(memory, runtime)

        assert published_types(memory.log) == BOOTSTRAP_EVENT_TYPES

    def test_stays_silent_when_every_sink_accepts_the_events(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config([event_bus_sink()]))
        caplog.set_level(logging.WARNING, logger=RUNTIME_LOGGER)

        ingest_new_object(memory, runtime)

        assert sink_failure_records(caplog) == []


class TestRuntimePlanner:
    @pytest.mark.parametrize("apply", [True, False])
    def test_plans_registration_of_a_stored_partition_missing_from_the_catalog(
        self, apply: bool
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)

        items = list(
            runtime.planner.plan(
                contract_named(config, INVENTORY), ReconcileScope.all(), apply
            )
        )

        assert items == [register_item(apply)]

    def test_plans_nothing_once_the_partition_has_been_ingested(self) -> None:
        memory = new_memory_ports()
        config = bootstrapping_config()
        runtime = build_runtime(memory, config)
        ingest_new_object(memory, runtime)

        items = list(
            runtime.planner.plan(
                contract_named(config, INVENTORY), ReconcileScope.all(), apply=False
            )
        )

        assert items == []


class TestRuntimeExplainer:
    def test_explains_a_stored_object_against_the_catalog_table(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)

        explanation = runtime.explainer.explain(inventory_key())

        assert explanation.resolution is ResolutionKind.LOCATED
        assert explanation.table == INVENTORY_REF
        assert explanation.partition == REGION_VALUES
        assert explanation.observed == INVENTORY_SCHEMA
        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.owned is True

    def test_explains_an_object_outside_every_table_as_untracked(self) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, inventory_config())

        explanation = runtime.explainer.explain(
            ObjectKey(BUCKET, "elsewhere/a.parquet")
        )

        assert explanation.resolution is ResolutionKind.UNTRACKED
        assert explanation.table is None


class TestRuntimePruner:
    def test_plans_nothing_to_prune_when_there_are_fewer_versions_than_kept(
        self,
    ) -> None:
        memory = new_memory_ports()
        version = memory.table_versions.add(INVENTORY_REF, "snapshot-1")
        runtime = build_runtime(memory, inventory_config())

        plan = runtime.pruner.plan(INVENTORY_REF, keep=2)

        assert plan.keep == (version.version_id,)
        assert plan.prune == ()

    def test_archives_and_removes_the_versions_beyond_those_kept(self) -> None:
        memory = new_memory_ports()
        oldest = memory.table_versions.add(INVENTORY_REF, "snapshot-1")
        memory.table_versions.add(INVENTORY_REF, "snapshot-2")
        memory.table_versions.add(INVENTORY_REF, "snapshot-3")
        runtime = build_runtime(memory, inventory_config())

        plan = runtime.pruner.apply(INVENTORY_REF, keep=2)

        archived = memory.archive.get(
            f"{DEFAULT_ARCHIVE_LOCATION.uri}"
            f"versions/{DATABASE}/{INVENTORY}/{oldest.version_id}.json"
        )
        assert plan.prune == (oldest.version_id,)
        assert archived == b"snapshot-1"
        assert runtime.pruner.plan(INVENTORY_REF, keep=2).prune == ()


class TestRuntimeRollback:
    def test_refuses_to_roll_back_a_change_that_does_not_exist(self) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())

        with pytest.raises(RollbackError, match="no change"):
            runtime.rollback.plan(INVENTORY_REF, "unknown-change")

    def test_restores_the_table_schema_from_before_an_applied_change(self) -> None:
        memory = new_memory_ports()
        config = additive_config()
        create_inventory_table(memory, config)
        runtime = build_runtime(memory, config)
        data = inventory_with_quantity_parquet()
        event = created_event(put_inventory_object(memory, data=data))
        runtime.ingest.handle_batch([event])
        [change] = memory.state.changes(INVENTORY_REF)

        runtime.rollback.apply(INVENTORY_REF, change.id, CORRELATION_ID)

        table = memory.catalog.get_table(INVENTORY_REF)
        rolled_back = memory.state.find_change(INVENTORY_REF, change.id)
        assert table is not None
        assert table.schema == INVENTORY_SCHEMA
        assert rolled_back is not None
        assert rolled_back.status is ChangeStatus.ROLLED_BACK


class TestRuntimeRepair:
    def test_reports_a_dry_run_without_touching_the_catalog_or_sinks(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)

        outcome = runtime.repair.apply(register_item(apply=False), CORRELATION_ID)

        assert outcome is RepairOutcome.DRY_RUN
        assert memory.catalog.partition_indexes(INVENTORY_REF) == ()
        assert memory.log.published == ()

    def test_registers_the_partition_and_announces_it_as_reconcile_output(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)

        outcome = runtime.repair.apply(register_item(apply=True), CORRELATION_ID)

        assert outcome is RepairOutcome.REGISTERED
        assert [
            (
                envelope.type,
                envelope.origin,
                envelope.deployment,
                envelope.crawlio_version,
            )
            for envelope in memory.log.published
        ] == [
            (
                EventType.PARTITION_AVAILABLE,
                EventOrigin.RECONCILE,
                DEPLOYMENT,
                CRAWLIO_VERSION,
            )
        ]

    def test_refuses_an_item_for_a_table_the_config_does_not_define(self) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())
        item = register_item(apply=True, table=TableRef(DATABASE, RATES))

        with pytest.raises(RepairError):
            runtime.repair.apply(item, CORRELATION_ID)


class TestRuntimeStartInvocation:
    def test_observes_a_table_created_outside_the_runtime_after_a_new_invocation(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)
        before = runtime.repair.apply(register_item(apply=True), CORRELATION_ID)
        create_inventory_table(memory, config)

        runtime.start_invocation()
        after = runtime.repair.apply(register_item(apply=True), "message-2")

        assert before is RepairOutcome.QUARANTINED
        assert after is RepairOutcome.REGISTERED


class TestRuntimeServices:
    @pytest.mark.parametrize(("name", "service_type"), SERVICES)
    def test_provides_each_service_with_its_application_type(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())

        service = getattr(runtime, name)

        assert isinstance(service, service_type)

    @pytest.mark.parametrize(("name", "service_type"), SERVICES)
    def test_returns_the_same_service_on_every_access(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())

        first = getattr(runtime, name)
        second = getattr(runtime, name)

        assert first is second
        assert isinstance(first, service_type)

    @pytest.mark.parametrize(("name", "service_type"), SERVICES)
    def test_keeps_the_same_service_across_invocations(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())
        before = getattr(runtime, name)

        runtime.start_invocation()

        assert getattr(runtime, name) is before
        assert isinstance(before, service_type)


def create_recorded_inventory_table(
    memory: InMemoryPorts, config: CrawlioConfig, change_id: str
) -> None:
    contract = contract_named(config, INVENTORY)
    new_table = StorageFormats().new_table(contract, INVENTORY_SCHEMA)
    parameters = {
        **new_table.parameters,
        OWNER_PARAMETER: DEPLOYMENT,
        CHANGE_ID_PARAMETER: change_id,
    }
    memory.catalog.create_table(replace(new_table, parameters=parameters))
    sample = put_inventory_object(memory)
    memory.state.remember_schema(INVENTORY_REF, INVENTORY_SCHEMA, sample, NOW)
    memory.state.record_change(
        ChangeRecord(
            change_id,
            INVENTORY_REF,
            ChangeStatus.APPLIED,
            (),
            INVENTORY_SCHEMA.fingerprint(),
            sample,
            None,
            NOW,
        )
    )


class TestRuntimeStateComparison:
    def test_compares_the_catalog_table_with_the_state_the_runtime_was_built_over(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_recorded_inventory_table(memory, config, "change-1")
        runtime = build_runtime(memory, config)

        comparison = runtime.comparison.compare(contract_named(config, INVENTORY))

        assert comparison.findings == ()
        assert comparison.in_sync
        assert comparison.catalog_change_id == "change-1"


def evolve_through_ingest(memory: InMemoryPorts) -> None:
    config = additive_config()
    create_inventory_table(memory, config)
    data = inventory_with_quantity_parquet()
    event = created_event(put_inventory_object(memory, data=data))

    build_runtime(memory, config).ingest.handle_batch([event])


def quarantine_through_ingest(memory: InMemoryPorts) -> None:
    config = inventory_config()
    create_inventory_table(memory, config)
    data = inventory_with_numeric_name_parquet()
    event = created_event(put_inventory_object(memory, data=data))

    build_runtime(memory, config).ingest.handle_batch([event])


def reject_through_ingest(memory: InMemoryPorts) -> None:
    config = bootstrapping_config()
    event = created_event(put_inventory_object(memory, data=b"not a parquet file"))

    build_runtime(memory, config).ingest.handle_batch([event])


def misplace_through_ingest(memory: InMemoryPorts) -> None:
    misplaced = ObjectKey(BUCKET, "lake/inventory/zone=us/part-0.parquet")
    event = created_event(memory.objects.put(misplaced, inventory_parquet()))

    build_runtime(memory, bootstrapping_config()).ingest.handle_batch([event])


def evolve_through_repair(memory: InMemoryPorts) -> None:
    config = additive_config()
    create_inventory_table(memory, config)
    put_inventory_object(memory, data=inventory_with_quantity_parquet())

    build_runtime(memory, config).repair.apply(register_item(True), CORRELATION_ID)


ENVELOPE_SCENARIOS = [
    pytest.param(evolve_through_ingest, EventType.SCHEMA_CHANGED, id="evolution"),
    pytest.param(
        quarantine_through_ingest, EventType.SCHEMA_QUARANTINED, id="quarantine"
    ),
    pytest.param(reject_through_ingest, EventType.OBJECT_REJECTED, id="rejection"),
    pytest.param(
        misplace_through_ingest, EventType.LAYOUT_VIOLATION, id="layout-violation"
    ),
    pytest.param(
        evolve_through_repair, EventType.SCHEMA_CHANGED, id="repaired-evolution"
    ),
]
TABLE_MODES = [
    pytest.param(
        None,
        {"mode": "shadow", "database": OTHER_DATABASE},
        TableMode.SHADOW,
        id="table",
    ),
    pytest.param(
        "shadow", {"database": OTHER_DATABASE}, TableMode.SHADOW, id="defaults"
    ),
    pytest.param(
        "shadow", {"mode": "active"}, TableMode.ACTIVE, id="table-overrides-defaults"
    ),
    pytest.param(None, {}, TableMode.ACTIVE, id="unspecified"),
]


class TestRuntimeWarmIngest:
    def test_registers_an_object_of_a_table_created_outside_crawlio_after_a_quarantine(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        runtime = build_runtime(memory, config)
        first = ingest_new_object(memory, runtime)
        create_inventory_table(memory, config)
        event = created_event(
            put_inventory_object(memory, "part-1.parquet"), "message-2"
        )

        outcomes = runtime.ingest.handle_batch([event])

        assert list(first.values()) == [IngestOutcome.QUARANTINED]
        assert outcomes == {event: IngestOutcome.REGISTERED}

    def test_leaves_alone_a_column_added_outside_crawlio_between_invocations(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = additive_config()
        create_inventory_table(memory, config)
        runtime = build_runtime(memory, config)
        ingest_new_object(memory, runtime)
        change_schema_outside_crawlio(memory)
        data = inventory_with_quantity_parquet()
        event = created_event(
            put_inventory_object(memory, "part-1.parquet", data), "message-2"
        )

        outcomes = runtime.ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert list(memory.state.changes(INVENTORY_REF)) == []
        assert EventType.SCHEMA_CHANGED not in published_types(memory.log)

    def test_evolves_again_a_table_reverted_outside_crawlio_between_invocations(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = additive_config()
        create_inventory_table(memory, config)
        runtime = build_runtime(memory, config)
        data = inventory_with_quantity_parquet()
        runtime.ingest.handle_batch(
            [created_event(put_inventory_object(memory, data=data))]
        )
        change_schema_outside_crawlio(memory, INVENTORY_SCHEMA)
        event = created_event(
            put_inventory_object(memory, "part-1.parquet", data), "message-2"
        )

        outcomes = runtime.ingest.handle_batch([event])

        table = memory.catalog.get_table(INVENTORY_REF)
        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert table is not None
        assert table.schema == INVENTORY_WITH_QUANTITY
        assert published_types(memory.log).count(EventType.SCHEMA_CHANGED) == 2

    def test_bootstraps_again_a_table_deleted_outside_crawlio_between_invocations(
        self,
    ) -> None:
        memory, catalog = memory_ports_with_droppable_catalog()
        runtime = build_runtime(memory, bootstrapping_config())
        ingest_new_object(memory, runtime)
        catalog.drop_table(INVENTORY_REF)
        event = created_event(
            put_inventory_object(memory, "part-1.parquet"), "message-2"
        )

        outcomes = runtime.ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert memory.catalog.get_table(INVENTORY_REF) is not None

    def test_bootstraps_a_table_deleted_outside_crawlio_when_the_process_is_fresh(
        self,
    ) -> None:
        memory, catalog = memory_ports_with_droppable_catalog()
        config = bootstrapping_config()
        ingest_new_object(memory, build_runtime(memory, config))
        catalog.drop_table(INVENTORY_REF)
        event = created_event(
            put_inventory_object(memory, "part-1.parquet"), "message-2"
        )

        outcomes = build_runtime(memory, config).ingest.handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert memory.catalog.get_table(INVENTORY_REF) is not None

    def test_delivers_the_schema_change_of_a_retried_object_once_the_sink_recovers(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config([event_bus_sink()], {"preset": "additive"})
        create_inventory_table(memory, config)
        bus = FlakySink(UNREACHABLE_SINK_NAME, failures=1)
        ports = with_event_bus_sink(memory.ports(), bus)
        runtime = CrawlioRuntime(config, ports, False, CRAWLIO_VERSION)
        data = inventory_with_quantity_parquet()
        version = put_inventory_object(memory, data=data)
        first = runtime.ingest.handle_batch([created_event(version)])
        redelivery = created_event(version, "message-2")

        second = runtime.ingest.handle_batch([redelivery])

        assert list(first.values()) == [IngestOutcome.RETRY]
        assert second == {redelivery: IngestOutcome.REGISTERED}
        assert set(published_types(bus)) == {
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        }
        assert {change.status for change in memory.state.changes(INVENTORY_REF)} == {
            ChangeStatus.APPLIED
        }


class TestRuntimeWarmRepair:
    def test_leaves_alone_a_column_added_outside_crawlio_before_the_next_invocation(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = additive_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)
        runtime.repair.apply(register_item(apply=True), CORRELATION_ID)
        change_schema_outside_crawlio(memory)
        data = inventory_with_quantity_parquet()
        put_inventory_object(memory, data=data, region="eu")
        runtime.start_invocation()

        outcome = runtime.repair.apply(register_item_for_region("eu"), "message-2")

        assert outcome is RepairOutcome.REGISTERED
        assert list(memory.state.changes(INVENTORY_REF)) == []
        assert EventType.SCHEMA_CHANGED not in published_types(memory.log)

    def test_delivers_the_schema_change_of_a_failed_repair_in_the_next_invocation(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config([event_bus_sink()], {"preset": "additive"})
        create_inventory_table(memory, config)
        bus = FlakySink(UNREACHABLE_SINK_NAME, failures=1)
        ports = with_event_bus_sink(memory.ports(), bus)
        runtime = CrawlioRuntime(config, ports, False, CRAWLIO_VERSION)
        put_inventory_object(memory, data=inventory_with_quantity_parquet())
        with pytest.raises(RepairPublishFailed):
            runtime.repair.apply(register_item(apply=True), CORRELATION_ID)
        runtime.start_invocation()

        outcome = runtime.repair.apply(register_item(apply=True), "message-2")

        assert outcome is RepairOutcome.REGISTERED
        assert EventType.SCHEMA_CHANGED in published_types(bus)
        assert {change.status for change in memory.state.changes(INVENTORY_REF)} == {
            ChangeStatus.APPLIED
        }


class TestRuntimeSinkConstruction:
    def test_builds_each_configured_sink_once_when_the_runtime_is_constructed(
        self,
    ) -> None:
        calls = SinkFactoryCalls(new_memory_ports())
        sinks = [log_sink(), event_bus_sink(), event_bus_sink(OTHER_BUS_NAME)]

        CrawlioRuntime(bootstrapping_config(sinks), calls.ports(), False, "1.0.0")

        assert calls.log_sink_count == 1
        assert calls.bus_names == [BUS_NAME, OTHER_BUS_NAME]

    def test_builds_only_the_default_log_sink_when_no_sinks_are_configured(
        self,
    ) -> None:
        calls = SinkFactoryCalls(new_memory_ports())

        CrawlioRuntime(bootstrapping_config(), calls.ports(), False, "1.0.0")

        assert calls.log_sink_count == 1
        assert calls.bus_names == []

    def test_reuses_the_built_sinks_for_every_batch_and_invocation(self) -> None:
        memory = new_memory_ports()
        calls = SinkFactoryCalls(memory)
        config = bootstrapping_config([log_sink(), event_bus_sink()])
        runtime = CrawlioRuntime(config, calls.ports(), False, CRAWLIO_VERSION)
        expected_types = [*BOOTSTRAP_EVENT_TYPES, *[EventType.PARTITION_AVAILABLE] * 2]
        ingest_new_object(memory, runtime)
        runtime.start_invocation()
        second = created_event(put_inventory_object(memory, "part-1.parquet"), "m-2")
        runtime.ingest.handle_batch([second])
        put_inventory_object(memory, region="eu")
        runtime.repair.apply(register_item_for_region("eu"), "m-3")

        assert calls.log_sink_count == 1
        assert calls.bus_names == [BUS_NAME]
        assert published_types(memory.log) == expected_types
        assert published_types(memory.bus(BUS_NAME)) == expected_types


class TestRuntimeSinkFilters:
    def test_delivers_only_the_event_types_a_sink_asks_for(self) -> None:
        memory = new_memory_ports()
        sinks = [log_sink(), filtered_sink(event_bus_sink(), events=["SchemaChanged"])]
        config = inventory_config(sinks, {"preset": "additive"})
        create_inventory_table(memory, config)
        data = inventory_with_quantity_parquet()
        event = created_event(put_inventory_object(memory, data=data))

        build_runtime(memory, config).ingest.handle_batch([event])

        assert published_types(memory.bus(BUS_NAME)) == [EventType.SCHEMA_CHANGED]
        assert set(published_types(memory.log)) == {
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
        }

    def test_delivers_reconcile_events_only_to_a_sink_that_asks_for_that_origin(
        self,
    ) -> None:
        memory = new_memory_ports()
        sinks = [log_sink(), filtered_sink(event_bus_sink(), origins=["reconcile"])]
        config = inventory_config(sinks)
        create_inventory_table(memory, config)
        runtime = build_runtime(memory, config)
        runtime.ingest.handle_batch([created_event(put_inventory_object(memory))])
        put_inventory_object(memory, region="eu")

        runtime.repair.apply(register_item_for_region("eu"), "message-2")

        assert [envelope.origin for envelope in memory.log.published] == [
            EventOrigin.NOTIFICATION,
            EventOrigin.RECONCILE,
        ]
        assert [envelope.origin for envelope in memory.bus(BUS_NAME).published] == [
            EventOrigin.RECONCILE
        ]


class TestRuntimeTableModes:
    @pytest.mark.parametrize(("default_mode", "table_settings", "mode"), TABLE_MODES)
    def test_stamps_ingested_envelopes_with_the_mode_of_the_table(
        self,
        default_mode: str | None,
        table_settings: dict[str, object],
        mode: TableMode,
    ) -> None:
        memory = new_memory_ports()
        config = inventory_mode_config(table_settings, default_mode)
        runtime = build_runtime(memory, config)

        ingest_new_object(memory, runtime)

        assert [
            (envelope.type, envelope.mode) for envelope in memory.log.published
        ] == [(event_type, mode) for event_type in BOOTSTRAP_EVENT_TYPES]

    def test_stamps_repair_envelopes_with_the_shadow_mode_of_the_table(self) -> None:
        memory = new_memory_ports()
        config = inventory_mode_config({"mode": "shadow", "database": OTHER_DATABASE})
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config)

        runtime.repair.apply(register_item(True, SHADOW_REF), CORRELATION_ID)

        assert [
            (envelope.mode, envelope.origin) for envelope in memory.log.published
        ] == [(TableMode.SHADOW, EventOrigin.RECONCILE)]

    @pytest.mark.parametrize(
        ("table_settings", "mode_of_log", "mode_of_bus"),
        [
            pytest.param(
                {"mode": "shadow", "database": OTHER_DATABASE},
                TableMode.ACTIVE,
                TableMode.SHADOW,
                id="shadow",
            ),
            pytest.param({}, TableMode.SHADOW, TableMode.ACTIVE, id="active"),
        ],
    )
    def test_delivers_envelopes_only_to_the_sinks_that_admit_their_mode(
        self,
        table_settings: dict[str, object],
        mode_of_log: TableMode,
        mode_of_bus: TableMode,
    ) -> None:
        memory = new_memory_ports()
        sinks = [
            filtered_sink(log_sink(), modes=[mode_of_log.value]),
            filtered_sink(event_bus_sink(), modes=[mode_of_bus.value]),
        ]
        config = inventory_mode_config(table_settings, sinks=sinks)
        runtime = build_runtime(memory, config)

        ingest_new_object(memory, runtime)

        assert memory.log.published == ()
        assert published_types(memory.bus(BUS_NAME)) == BOOTSTRAP_EVENT_TYPES


class TestRuntimeEnvelopeStamps:
    @pytest.mark.parametrize(("scenario", "event_type"), ENVELOPE_SCENARIOS)
    def test_stamps_every_envelope_with_the_deployment_and_version(
        self, scenario: Callable[[InMemoryPorts], None], event_type: EventType
    ) -> None:
        memory = new_memory_ports()

        scenario(memory)

        assert event_type in published_types(memory.log)
        assert {
            (envelope.deployment, envelope.crawlio_version)
            for envelope in memory.log.published
        } == {(DEPLOYMENT, CRAWLIO_VERSION)}


class TestRuntimeDryRun:
    @pytest.mark.parametrize("dry_run", [True, False])
    def test_leaves_the_decision_to_apply_to_the_repair_item(
        self, dry_run: bool
    ) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config, dry_run)

        planned = runtime.repair.apply(register_item(apply=False), CORRELATION_ID)
        applied = runtime.repair.apply(register_item(apply=True), "message-2")

        assert (planned, applied) == (RepairOutcome.DRY_RUN, RepairOutcome.REGISTERED)
        descriptor = memory.catalog.partition_descriptor(INVENTORY_REF, REGION_VALUES)
        assert descriptor.location.uri == f"s3://{BUCKET}/lake/inventory/region=us/"

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_plans_items_marked_as_the_caller_asked(self, dry_run: bool) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        create_inventory_table(memory, config)
        put_inventory_object(memory)
        runtime = build_runtime(memory, config, dry_run)
        contract = contract_named(config, INVENTORY)

        items = list(runtime.planner.plan(contract, ReconcileScope.all(), apply=True))

        assert items == [register_item(apply=True)]

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_ingests_for_real_because_handlers_enforce_the_dry_run(
        self, dry_run: bool
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config(), dry_run)

        outcomes = ingest_new_object(memory, runtime)

        assert list(outcomes.values()) == [IngestOutcome.REGISTERED]
        assert memory.catalog.get_table(INVENTORY_REF) is not None


class TestRuntimeLookbackPlanning:
    def test_plans_only_the_partitions_inside_the_lookback_ending_at_its_clock(
        self,
    ) -> None:
        memory = new_memory_ports()
        config = daily_inventory_config(lookback_hours=24)
        contract = contract_named(config, INVENTORY)
        put_daily_inventory_object(memory, "2026", "10", "28")
        put_daily_inventory_object(memory, "2026", "10", "20")
        runtime = build_runtime(memory, config)
        scope = ReconcileScope.recent(contract.reconcile_lookback)

        items = list(runtime.planner.plan(contract, scope, apply=True))

        assert [item.values for item in items] == [("2026", "10", "28")]

    def test_moves_the_lookback_window_with_the_clock_of_the_ports(self) -> None:
        memory = new_memory_ports()
        config = daily_inventory_config(lookback_hours=24)
        contract = contract_named(config, INVENTORY)
        put_daily_inventory_object(memory, "2026", "10", "28")
        runtime = build_runtime(memory, config)
        scope = ReconcileScope.recent(contract.reconcile_lookback)
        memory.clock.advance(timedelta(days=2))

        recent = list(runtime.planner.plan(contract, scope, apply=True))
        everything = list(runtime.planner.plan(contract, ReconcileScope.all(), True))

        assert recent == []
        assert [item.values for item in everything] == [("2026", "10", "28")]


class TestRuntimeExplainerWithoutTable:
    def test_explains_what_it_would_create_for_an_object_of_a_table_not_created_yet(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        put_inventory_object(memory)

        explanation = runtime.explainer.explain(inventory_key())

        assert explanation.resolution is ResolutionKind.LOCATED
        assert explanation.decision is EvolutionOutcome.CREATE
        assert explanation.catalog_fingerprint is None
        assert explanation.owned is None

    def test_writes_nothing_while_explaining_an_object_of_a_table_not_created_yet(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = build_runtime(memory, bootstrapping_config())
        put_inventory_object(memory)

        runtime.explainer.explain(inventory_key())

        assert memory.catalog.get_table(INVENTORY_REF) is None
        assert list(memory.state.changes(INVENTORY_REF)) == []
        assert memory.log.published == ()

    def test_explains_against_the_catalog_as_it_is_on_every_call(self) -> None:
        memory = new_memory_ports()
        config = inventory_config()
        runtime = build_runtime(memory, config)
        put_inventory_object(memory)
        before = runtime.explainer.explain(inventory_key())
        create_inventory_table(memory, config)

        after = runtime.explainer.explain(inventory_key())

        assert before.decision is not EvolutionOutcome.UNCHANGED
        assert after.decision is EvolutionOutcome.UNCHANGED


def strict_config() -> CrawlioConfig:
    return inventory_config(sinks=[log_sink()], evolution=STRICT_EVOLUTION)


def strict_runtime(memory: InMemoryPorts) -> CrawlioRuntime:
    config = strict_config()
    create_inventory_table(memory, config)

    return build_runtime(memory, config)


def quarantine_quantity_file(
    memory: InMemoryPorts, runtime: CrawlioRuntime
) -> ObjectVersion:
    version = put_inventory_object(memory, data=inventory_with_quantity_parquet())
    [outcome] = runtime.ingest.handle_batch([created_event(version)]).values()
    assert outcome is IngestOutcome.QUARANTINED

    return version


def catalog_schema_of(memory: InMemoryPorts) -> Schema:
    table = memory.catalog.get_table(INVENTORY_REF)
    assert table is not None

    return table.schema


def published_of_type(memory: InMemoryPorts, event_type: EventType) -> list[Envelope]:
    return [
        envelope for envelope in memory.log.published if envelope.type is event_type
    ]


class TestRuntimeSchemaRefreshAndReadmission:
    @pytest.mark.parametrize(("name", "service_type"), REFRESH_SERVICES)
    def test_provides_each_service_with_its_application_type(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())

        service = getattr(runtime, name)

        assert isinstance(service, service_type)

    @pytest.mark.parametrize(("name", "service_type"), REFRESH_SERVICES)
    def test_returns_the_same_service_on_every_access(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())

        first = getattr(runtime, name)
        second = getattr(runtime, name)

        assert first is second
        assert isinstance(first, service_type)

    @pytest.mark.parametrize(("name", "service_type"), REFRESH_SERVICES)
    def test_keeps_the_same_service_across_invocations(
        self, name: str, service_type: type[object]
    ) -> None:
        runtime = build_runtime(new_memory_ports(), inventory_config())
        before = getattr(runtime, name)

        runtime.start_invocation()

        assert getattr(runtime, name) is before
        assert isinstance(before, service_type)

    def test_plans_a_merge_on_a_memory_table_without_writing_anything(self) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = put_inventory_object(memory, data=inventory_with_quantity_parquet())

        plan = runtime.refresh.plan(INVENTORY_REF, RefreshFrom((version.key,)))

        assert [file.outcome for file in plan.files] == [RefreshFileOutcome.MERGED]
        assert plan.target == INVENTORY_WITH_QUANTITY
        assert catalog_schema_of(memory) == INVENTORY_SCHEMA
        assert list(memory.state.changes(INVENTORY_REF)) == []
        assert memory.log.published == ()

    def test_applies_a_merge_and_delivers_the_schema_change_to_the_sinks(self) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = put_inventory_object(memory, data=inventory_with_quantity_parquet())

        result = runtime.refresh.apply(
            INVENTORY_REF, RefreshFrom((version.key,)), OPERATOR_CORRELATION_ID
        )

        assert result.decision is CommitDecision.EVOLVED
        assert result.readmits
        assert catalog_schema_of(memory) == INVENTORY_WITH_QUANTITY
        [envelope] = published_of_type(memory, EventType.SCHEMA_CHANGED)
        assert envelope.detail["cause"] == "refresh"
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == OPERATOR_CORRELATION_ID
        assert envelope.deployment == DEPLOYMENT
        assert envelope.crawlio_version == CRAWLIO_VERSION

    def test_plans_the_readmission_of_a_quarantined_object(self) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = quarantine_quantity_file(memory, runtime)

        planned = runtime.readmission.plan(INVENTORY_REF)

        assert planned == (version,)
        assert memory.receipts.reopened_for_table(INVENTORY_REF) == ()

    def test_plans_nothing_to_readmit_for_a_table_without_quarantined_objects(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)

        assert runtime.readmission.plan(INVENTORY_REF) == ()

    def test_readmits_a_quarantined_object_through_the_ingest_of_the_runtime(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = quarantine_quantity_file(memory, runtime)
        runtime.refresh.apply(
            INVENTORY_REF, RefreshFrom((version.key,)), OPERATOR_CORRELATION_ID
        )

        outcomes = runtime.readmission.readmit(INVENTORY_REF, OPERATOR_CORRELATION_ID)

        assert outcomes == {version: IngestOutcome.REGISTERED}
        assert runtime.readmission.plan(INVENTORY_REF) == ()
        [envelope] = published_of_type(memory, EventType.PARTITION_AVAILABLE)
        assert envelope.origin is EventOrigin.OPERATOR
        assert envelope.correlation_id == OPERATOR_CORRELATION_ID

    def test_readmits_a_quarantined_object_again_when_the_refresh_changed_nothing(
        self,
    ) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = quarantine_quantity_file(memory, runtime)
        plain = put_inventory_object(memory, "plain.parquet", inventory_parquet())
        result = runtime.refresh.apply(
            INVENTORY_REF, RefreshFrom((plain.key,)), OPERATOR_CORRELATION_ID
        )

        outcomes = runtime.readmission.readmit(INVENTORY_REF, OPERATOR_CORRELATION_ID)

        assert result.decision is CommitDecision.UNCHANGED
        assert outcomes == {version: IngestOutcome.QUARANTINED}
        assert runtime.readmission.plan(INVENTORY_REF) == (version,)

    def test_resumes_nothing_when_no_readmission_was_interrupted(self) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        quarantine_quantity_file(memory, runtime)

        outcomes = runtime.readmission.resume(INVENTORY_REF, OPERATOR_CORRELATION_ID)

        assert outcomes == {}

    def test_resumes_an_object_a_readmission_reopened_but_never_ingested(self) -> None:
        memory = new_memory_ports()
        runtime = strict_runtime(memory)
        version = quarantine_quantity_file(memory, runtime)
        runtime.refresh.apply(
            INVENTORY_REF, RefreshFrom((version.key,)), OPERATOR_CORRELATION_ID
        )
        assert memory.receipts.reopen(version)

        outcomes = runtime.readmission.resume(INVENTORY_REF, OPERATOR_CORRELATION_ID)

        assert outcomes == {version: IngestOutcome.REGISTERED}
        assert memory.receipts.reopened_for_table(INVENTORY_REF) == ()
