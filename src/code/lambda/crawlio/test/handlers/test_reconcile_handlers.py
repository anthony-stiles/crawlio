import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.application.partition_repair import RepairOutcome, RepairPublishFailed
from crawlio.application.reconcile import ReconcileScope
from crawlio.config.document import CrawlioConfig
from crawlio.domain.events import EventOrigin
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.plan_codec import PlanFile, ReconcilePlanCodec
from crawlio.handlers.reconcile import (
    PlanResponse,
    ReconcileHandlers,
    ReconcileInputError,
    ScopeName,
    TablesResponse,
    apply_partition,
    list_tables,
    plan_table,
)
from crawlio.handlers.runtime import CrawlioRuntime

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    CUSTOMERS,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    OTHER_DATABASE,
    RATES,
    REGION_VALUES,
    SHADOW_REF,
    FlakySink,
    config_document,
    create_inventory_table,
    daily_inventory_config,
    event_bus_sink,
    inventory_config,
    inventory_parquet,
    log_sink,
    new_memory_ports,
    parse_config,
    put_daily_inventory_object,
    put_inventory_object,
    register_item,
    table_entry,
    with_event_bus_sink,
)

RECONCILE_LOGGER = "crawlio.handlers.reconcile"
PLAN_WRITTEN_MESSAGE = "reconcile plan written"
ITEM_APPLIED_MESSAGE = "reconcile item applied"
REQUEST_ID = "request-1"
OTHER_REQUEST_ID = "request-2"
FIRST_INVOCATION_MILLISECONDS = 90_000
SECOND_INVOCATION_MILLISECONDS = 45_000
PLAN_STAMP = "20261028T153000Z"
ARCHIVE = DEFAULT_ARCHIVE_LOCATION
SCOPES = [ScopeName.RECENT.value, ScopeName.ALL.value]
NOT_MAPPING_EVENTS = ["[]", "null", '"inventory"', "42"]
STRAY_DIRECTORY = S3Location(BUCKET, "lake/inventory/stray/")
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
CODEC = ReconcilePlanCodec()


@dataclass(frozen=True, slots=True)
class ReconcileHarness:
    memory: InMemoryPorts
    runtime: CrawlioRuntime
    handlers: ReconcileHandlers

    def list_tables(self, event: Mapping[str, object]) -> TablesResponse:
        return self.handlers.list_tables(event)

    def plan_table(
        self, event: Mapping[str, object], request_id: str = REQUEST_ID
    ) -> PlanResponse:
        return self.handlers.plan_table(
            event, FakeLambdaContext(aws_request_id=request_id)
        )

    def apply_partition(
        self, event: Mapping[str, object], request_id: str = REQUEST_ID
    ) -> Mapping[str, object]:
        return self.handlers.apply_partition(
            event, FakeLambdaContext(aws_request_id=request_id)
        )

    def archived_payload(self, response: PlanResponse) -> bytes:
        return self.memory.archive.get(f"s3://{response['bucket']}/{response['key']}")

    def archived_items(self, response: PlanResponse) -> tuple[ReconcileItem, ...]:
        return CODEC.decode(self.archived_payload(response))

    def planned_items(
        self, scope: ReconcileScope, apply: bool, table: TableRef = INVENTORY_REF
    ) -> tuple[ReconcileItem, ...]:
        contract = self.runtime.registry.contract(table.database, table.name)
        assert contract is not None

        return tuple(self.runtime.planner.plan(contract, scope, apply))

    def is_registered(self) -> bool:
        table = self.memory.catalog.get_table(INVENTORY_REF)
        assert table is not None

        return REGION_VALUES in self.memory.catalog.get_partitions(
            table, [REGION_VALUES]
        )


HandlerCall = Callable[[ReconcileHarness, Mapping[str, object]], object]


class ReconcileLog:
    def __init__(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger=RECONCILE_LOGGER)
        self._caplog = caplog

    def records(self, message: str) -> list[logging.LogRecord]:
        return [
            record
            for record in self._caplog.records
            if record.name == RECONCILE_LOGGER and record.getMessage() == message
        ]

    def single(self, message: str) -> logging.LogRecord:
        [record] = self.records(message)

        return record


class InvocationSpy:
    def __init__(self, runtime: CrawlioRuntime) -> None:
        self._delegate = runtime.start_invocation
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1
        self._delegate()


class RecordingCodec(ReconcilePlanCodec):
    def __init__(self) -> None:
        super().__init__()
        self.encoded_counts: list[int] = []
        self.items_read: list[Mapping[str, object]] = []

    def encode(self, items: Iterable[ReconcileItem]) -> PlanFile:
        plan = super().encode(items)
        self.encoded_counts.append(plan.item_count)

        return plan

    def item_from(self, data: Mapping[str, object]) -> ReconcileItem:
        self.items_read.append(data)

        return super().item_from(data)


def extra_of(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


def listing_event(**overrides: object) -> dict[str, object]:
    return {"apply": True, "scope": ScopeName.RECENT.value, **overrides}


def table_event(**overrides: object) -> dict[str, object]:
    return {
        "database": DATABASE,
        "table": INVENTORY,
        "apply": True,
        "scope": ScopeName.ALL.value,
        **overrides,
    }


def without(event: Mapping[str, object], field: str) -> dict[str, object]:
    return {name: value for name, value in event.items() if name != field}


def plan_name(
    database: str = DATABASE,
    table: str = INVENTORY,
    stamp: str = PLAN_STAMP,
    request_id: str = REQUEST_ID,
) -> str:
    return f"reconcile/{database}/{table}/{stamp}-{request_id}.json"


def harness_over(memory: InMemoryPorts, runtime: CrawlioRuntime) -> ReconcileHarness:
    return ReconcileHarness(memory, runtime, ReconcileHandlers(runtime))


def harness_for(
    config: CrawlioConfig,
    memory: InMemoryPorts | None = None,
    dry_run: bool = False,
) -> ReconcileHarness:
    ports = memory if memory is not None else new_memory_ports()

    return harness_over(ports, ports.runtime(config, dry_run))


def harness_with_failing_bus() -> ReconcileHarness:
    config = inventory_config([event_bus_sink()])
    memory = new_memory_ports()
    create_inventory_table(memory, config)
    put_inventory_object(memory)
    ports = with_event_bus_sink(memory.ports(), FlakySink(BUS_SINK_NAME, failures=1))

    return harness_over(memory, CrawlioRuntime(config, ports, False, CRAWLIO_VERSION))


def harness_with_inventory_table() -> ReconcileHarness:
    config = inventory_config(sinks=[log_sink()])
    harness = harness_for(config)
    create_inventory_table(harness.memory, config)
    put_inventory_object(harness.memory)

    return harness


def mixed_tables_config() -> CrawlioConfig:
    return parse_config(
        config_document(
            tables=[
                table_entry(RATES),
                table_entry(INVENTORY, mode="shadow", database=OTHER_DATABASE),
                table_entry(CUSTOMERS),
            ]
        )
    )


def inventory_and_rates_config() -> CrawlioConfig:
    return parse_config(
        config_document(
            tables=[
                table_entry(INVENTORY),
                table_entry(RATES, database=OTHER_DATABASE),
            ]
        )
    )


def stage_mixed_lake(memory: InMemoryPorts) -> None:
    put_inventory_object(memory)
    put_inventory_object(memory, region="eu")
    stray = ObjectKey(BUCKET, "lake/inventory/stray/part-0.parquet")
    memory.objects.put(stray, b"stray")


def listed_rows(response: TablesResponse) -> list[tuple[str, str, bool, str]]:
    return [
        (entry["database"], entry["table"], entry["apply"], entry["scope"])
        for entry in response["tables"]
    ]


def violation_item(apply: bool = True) -> ReconcileItem:
    return ReconcileItem(
        INVENTORY_REF, (), ReconcileAction.REPORT_VIOLATION, STRAY_DIRECTORY, apply
    )


REGISTER_EVENT = register_item(True).to_dict()
LISTING_VIOLATIONS = [
    pytest.param({"scope": "all"}, "apply", id="missing-apply"),
    pytest.param(listing_event(apply="true"), "apply", id="apply-as-text"),
    pytest.param(listing_event(apply=1), "apply", id="apply-as-one"),
    pytest.param(listing_event(apply=0), "apply", id="apply-as-zero"),
    pytest.param(listing_event(apply=None), "apply", id="apply-as-null"),
    pytest.param({"apply": True}, "scope", id="missing-scope"),
    pytest.param(listing_event(scope="everything"), "scope", id="unknown-scope"),
    pytest.param(listing_event(scope=""), "scope", id="empty-scope"),
    pytest.param(listing_event(scope=None), "scope", id="scope-as-null"),
    pytest.param(listing_event(scope=1), "scope", id="scope-as-number"),
]
ITEM_VIOLATIONS = [
    pytest.param(without(REGISTER_EVENT, "action"), "action", id="missing-action"),
    pytest.param({**REGISTER_EVENT, "action": "explode"}, "action", id="bad-action"),
    pytest.param(without(REGISTER_EVENT, "values"), "values", id="missing-values"),
    pytest.param({**REGISTER_EVENT, "values": "us"}, "values", id="values-as-text"),
    pytest.param({**REGISTER_EVENT, "values": []}, "values", id="no-values"),
    pytest.param(without(REGISTER_EVENT, "location"), "location", id="no-location"),
    pytest.param(
        {**REGISTER_EVENT, "location": "lake/inventory/"}, "location", id="not-a-uri"
    ),
    pytest.param(without(REGISTER_EVENT, "apply"), "apply", id="missing-apply"),
    pytest.param({**REGISTER_EVENT, "apply": "true"}, "apply", id="apply-as-text"),
    pytest.param(without(REGISTER_EVENT, "database"), "database", id="no-database"),
    pytest.param({**REGISTER_EVENT, "table": 3}, "table", id="table-as-number"),
]
INVOCATIONS = [
    pytest.param(ReconcileHarness.list_tables, listing_event(), id="list_tables"),
    pytest.param(ReconcileHarness.plan_table, table_event(), id="plan_table"),
    pytest.param(
        ReconcileHarness.apply_partition, register_item(False).to_dict(), id="apply"
    ),
]
EVERY_HANDLER = [
    pytest.param(ReconcileHarness.list_tables, id="list_tables"),
    pytest.param(ReconcileHarness.plan_table, id="plan_table"),
    pytest.param(ReconcileHarness.apply_partition, id="apply_partition"),
]

LambdaFunctionCall = Callable[[FakeLambdaContext], object]


def call_list_tables(context: FakeLambdaContext) -> object:
    return list_tables(listing_event(), context)


def call_plan_table(context: FakeLambdaContext) -> object:
    return plan_table(table_event(), context)


def call_apply_partition(context: FakeLambdaContext) -> object:
    return apply_partition(register_item(True).to_dict(), context)


EVERY_LAMBDA_FUNCTION = [
    pytest.param(call_list_tables, id="list_tables"),
    pytest.param(call_plan_table, id="plan_table"),
    pytest.param(call_apply_partition, id="apply_partition"),
]


@pytest.fixture
def harness() -> ReconcileHarness:
    return harness_for(inventory_config())


@pytest.fixture
def lake() -> ReconcileHarness:
    return harness_with_inventory_table()


@pytest.fixture
def reconcile_log(caplog: pytest.LogCaptureFixture) -> ReconcileLog:
    return ReconcileLog(caplog)


@pytest.fixture
def invocation_spy(
    harness: ReconcileHarness, monkeypatch: pytest.MonkeyPatch
) -> InvocationSpy:
    spy = InvocationSpy(harness.runtime)
    monkeypatch.setattr(harness.runtime, "start_invocation", spy)

    return spy


@pytest.fixture
def installed() -> Iterator[ReconcileHarness]:
    harness = harness_with_inventory_table()
    LAMBDA_RUNTIME.use(harness.runtime)

    yield harness

    LAMBDA_RUNTIME.reset()


class TestListTables:
    def test_lists_every_configured_table_in_config_order_shadow_tables_included(
        self,
    ) -> None:
        harness = harness_for(mixed_tables_config())

        response = harness.list_tables(listing_event())

        assert [(row[0], row[1]) for row in listed_rows(response)] == [
            (DATABASE, RATES),
            (OTHER_DATABASE, INVENTORY),
            (DATABASE, CUSTOMERS),
        ]

    @pytest.mark.parametrize("apply", [True, False])
    @pytest.mark.parametrize("scope", SCOPES)
    def test_echoes_the_apply_flag_and_scope_on_every_entry(
        self, apply: bool, scope: str
    ) -> None:
        harness = harness_for(mixed_tables_config())

        response = harness.list_tables(listing_event(apply=apply, scope=scope))

        assert {(row[2], row[3]) for row in listed_rows(response)} == {(apply, scope)}
        assert len(response["tables"]) == 3

    def test_answers_with_the_scope_as_plain_text(
        self, harness: ReconcileHarness
    ) -> None:
        response = harness.list_tables(listing_event(scope=ScopeName.ALL.value))

        assert [type(entry["scope"]) for entry in response["tables"]] == [str]

    def test_answers_with_the_four_fields_of_a_listed_table(
        self, harness: ReconcileHarness
    ) -> None:
        response = harness.list_tables(listing_event(apply=False, scope="all"))

        assert response == {
            "tables": [
                {
                    "database": DATABASE,
                    "table": INVENTORY,
                    "apply": False,
                    "scope": "all",
                }
            ]
        }

    def test_echoes_the_apply_flag_even_when_the_runtime_is_dry_running(self) -> None:
        harness = harness_for(inventory_config(), dry_run=True)

        response = harness.list_tables(listing_event(apply=True))

        assert [row[2] for row in listed_rows(response)] == [True]


class TestListTablesValidation:
    @pytest.mark.parametrize(("event", "field"), LISTING_VIOLATIONS)
    def test_rejects_an_event_that_violates_the_input(
        self, harness: ReconcileHarness, event: dict[str, object], field: str
    ) -> None:
        with pytest.raises(ReconcileInputError, match=field):
            harness.list_tables(event)


class TestPlanTableArchive:
    def test_writes_the_plan_under_the_table_and_the_request_in_the_archive(
        self, harness: ReconcileHarness
    ) -> None:
        response = harness.plan_table(table_event())

        assert response["key"] == ARCHIVE.key_for(plan_name())
        assert response["bucket"] == ARCHIVE.bucket

    def test_reports_the_bucket_and_key_of_the_configured_archive(self) -> None:
        location = S3Location("example-archive", "plans/nightly/")
        harness = harness_for(
            inventory_config(), InMemoryPorts(ManualClock(NOW), location)
        )

        response = harness.plan_table(table_event())

        assert response["bucket"] == "example-archive"
        assert response["key"] == f"plans/nightly/{plan_name()}"

    @pytest.mark.parametrize("request_id", [OTHER_REQUEST_ID, "7f3c-0b4e"])
    def test_names_the_plan_after_the_request_id_of_the_context(
        self, harness: ReconcileHarness, request_id: str
    ) -> None:
        response = harness.plan_table(table_event(), request_id)

        assert response["key"] == ARCHIVE.key_for(plan_name(request_id=request_id))

    def test_stamps_the_name_with_the_clock_of_the_runtime(
        self, harness: ReconcileHarness
    ) -> None:
        harness.memory.clock.advance(timedelta(hours=1, minutes=2, seconds=3))

        response = harness.plan_table(table_event())

        assert response["key"] == ARCHIVE.key_for(plan_name(stamp="20261028T163203Z"))

    def test_stamps_the_name_in_utc_whatever_the_zone_of_the_clock(self) -> None:
        moment = datetime(2026, 10, 29, 1, 30, tzinfo=timezone(timedelta(hours=10)))
        harness = harness_for(
            inventory_config(), InMemoryPorts(ManualClock(moment), ARCHIVE)
        )

        response = harness.plan_table(table_event())

        assert response["key"] == ARCHIVE.key_for(plan_name(stamp=PLAN_STAMP))

    def test_keeps_the_plan_of_an_earlier_run_of_the_same_table(
        self, lake: ReconcileHarness
    ) -> None:
        first = lake.plan_table(table_event())
        lake.memory.clock.advance(timedelta(minutes=1))

        second = lake.plan_table(table_event())

        assert first["key"] != second["key"]
        assert lake.archived_payload(first) == lake.archived_payload(second)

    def test_names_the_plan_after_the_database_and_table_it_covers(self) -> None:
        harness = harness_for(inventory_and_rates_config())

        response = harness.plan_table(table_event(database=OTHER_DATABASE, table=RATES))

        assert response["key"] == ARCHIVE.key_for(plan_name(OTHER_DATABASE, RATES))

    def test_plans_only_the_requested_table(self) -> None:
        harness = harness_for(inventory_and_rates_config())
        put_inventory_object(harness.memory)
        rates_object = ObjectKey(BUCKET, "lake/rates/region=us/part-0.parquet")
        harness.memory.objects.put(rates_object, inventory_parquet())

        response = harness.plan_table(table_event(database=OTHER_DATABASE, table=RATES))

        assert [item.table for item in harness.archived_items(response)] == [
            TableRef(OTHER_DATABASE, RATES)
        ]


class TestPlanTableContents:
    def test_archives_exactly_the_items_of_the_planner(
        self, harness: ReconcileHarness
    ) -> None:
        stage_mixed_lake(harness.memory)
        expected = harness.planned_items(ReconcileScope.all(), apply=True)

        response = harness.plan_table(table_event())

        assert len(expected) == 3
        assert harness.archived_items(response) == expected

    def test_reports_the_number_of_archived_items(
        self, harness: ReconcileHarness
    ) -> None:
        stage_mixed_lake(harness.memory)

        response = harness.plan_table(table_event())

        assert response["itemCount"] == 3

    def test_writes_an_empty_array_for_an_empty_plan(
        self, harness: ReconcileHarness
    ) -> None:
        response = harness.plan_table(table_event())

        assert harness.archived_payload(response) == b"[]"
        assert response["itemCount"] == 0

    @pytest.mark.parametrize(
        ("dry_run", "apply", "marked"),
        [
            (False, True, True),
            (False, False, False),
            (True, True, False),
            (True, False, False),
        ],
    )
    def test_marks_items_to_apply_only_when_asked_and_not_dry_running(
        self, dry_run: bool, apply: bool, marked: bool
    ) -> None:
        harness = harness_for(inventory_config(), dry_run=dry_run)
        stage_mixed_lake(harness.memory)

        response = harness.plan_table(table_event(apply=apply))

        items = harness.archived_items(response)
        assert items == harness.planned_items(ReconcileScope.all(), marked)
        assert {item.apply for item in items} == {marked}


class TestPlanTableScope:
    @pytest.fixture
    def daily(self) -> ReconcileHarness:
        harness = harness_for(daily_inventory_config(lookback_hours=24))
        put_daily_inventory_object(harness.memory, "2026", "10", "28")
        put_daily_inventory_object(harness.memory, "2026", "10", "20")

        return harness

    def test_plans_only_the_lookback_of_the_table_for_the_recent_scope(
        self, daily: ReconcileHarness
    ) -> None:
        response = daily.plan_table(table_event(scope="recent"))

        assert [item.values for item in daily.archived_items(response)] == [
            ("2026", "10", "28")
        ]
        assert response["itemCount"] == 1

    def test_plans_every_partition_for_the_all_scope(
        self, daily: ReconcileHarness
    ) -> None:
        response = daily.plan_table(table_event(scope="all"))

        assert [item.values for item in daily.archived_items(response)] == [
            ("2026", "10", "20"),
            ("2026", "10", "28"),
        ]
        assert response["itemCount"] == 2

    def test_widens_the_recent_scope_with_the_lookback_of_the_table(self) -> None:
        harness = harness_for(daily_inventory_config(lookback_hours=240))
        put_daily_inventory_object(harness.memory, "2026", "10", "28")
        put_daily_inventory_object(harness.memory, "2026", "10", "20")

        response = harness.plan_table(table_event(scope="recent"))

        assert response["itemCount"] == 2


class TestPlanTableValidation:
    @pytest.mark.parametrize("field", ["database", "table", "apply", "scope"])
    def test_rejects_an_event_missing_a_field(
        self, harness: ReconcileHarness, field: str
    ) -> None:
        with pytest.raises(ReconcileInputError, match=field):
            harness.plan_table(without(table_event(), field))

    @pytest.mark.parametrize("field", ["database", "table"])
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(None, id="null"),
            pytest.param(42, id="number"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="blank"),
            pytest.param(["inventory"], id="list"),
        ],
    )
    def test_rejects_a_name_that_is_not_a_non_blank_string(
        self, harness: ReconcileHarness, field: str, value: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match=field):
            harness.plan_table(table_event(**{field: value}))

    @pytest.mark.parametrize("value", ["true", "false", 1, 0, None, ""])
    def test_rejects_an_apply_flag_that_is_not_a_boolean(
        self, harness: ReconcileHarness, value: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match="apply"):
            harness.plan_table(table_event(apply=value))

    @pytest.mark.parametrize("value", ["everything", "", "recently", None, 1, True])
    def test_rejects_a_scope_that_is_not_a_known_scope(
        self, harness: ReconcileHarness, value: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match="scope"):
            harness.plan_table(table_event(scope=value))

    @pytest.mark.parametrize(
        ("database", "table"),
        [(DATABASE, "missing"), (OTHER_DATABASE, INVENTORY)],
    )
    def test_rejects_a_table_that_is_not_configured(
        self, harness: ReconcileHarness, database: str, table: str
    ) -> None:
        event = table_event(database=database, table=table)

        with pytest.raises(ReconcileInputError, match=f"{database}.{table}"):
            harness.plan_table(event)

    def test_writes_no_plan_for_a_table_that_is_not_configured(
        self, harness: ReconcileHarness, reconcile_log: ReconcileLog
    ) -> None:
        with pytest.raises(ReconcileInputError):
            harness.plan_table(table_event(table="missing"))

        assert reconcile_log.records(PLAN_WRITTEN_MESSAGE) == []


class TestPlanTableLogging:
    @pytest.mark.parametrize(("scope", "apply"), [("all", True), ("recent", False)])
    def test_logs_the_written_plan(
        self,
        harness: ReconcileHarness,
        reconcile_log: ReconcileLog,
        scope: str,
        apply: bool,
    ) -> None:
        stage_mixed_lake(harness.memory)

        response = harness.plan_table(table_event(scope=scope, apply=apply))

        record = reconcile_log.single(PLAN_WRITTEN_MESSAGE)
        assert record.levelno == logging.INFO
        assert extra_of(record, "database") == DATABASE
        assert extra_of(record, "table") == INVENTORY
        assert extra_of(record, "scope") == scope
        assert extra_of(record, "apply") is apply
        assert extra_of(record, "item_count") == 3
        assert extra_of(record, "uri") == f"s3://{response['bucket']}/{response['key']}"

    def test_logs_a_plan_without_items(
        self, harness: ReconcileHarness, reconcile_log: ReconcileLog
    ) -> None:
        harness.plan_table(table_event())

        record = reconcile_log.single(PLAN_WRITTEN_MESSAGE)
        assert extra_of(record, "item_count") == 0


class TestApplyPartition:
    def test_registers_an_unregistered_partition(self, lake: ReconcileHarness) -> None:
        response = lake.apply_partition(register_item(True).to_dict())

        assert response == {
            "action": "register",
            "outcome": "registered",
            "dryRun": False,
        }
        assert lake.is_registered()
        descriptor = lake.memory.catalog.partition_descriptor(
            INVENTORY_REF, REGION_VALUES
        )
        assert descriptor.location.uri == f"s3://{BUCKET}/lake/inventory/region=us/"

    def test_answers_a_dry_run_without_touching_the_catalog_when_apply_is_false(
        self, lake: ReconcileHarness
    ) -> None:
        response = lake.apply_partition(register_item(False).to_dict())

        assert response == {"action": "register", "outcome": "dry_run", "dryRun": True}
        assert not lake.is_registered()
        assert lake.memory.log.published == ()

    @pytest.mark.parametrize("apply", [True, False])
    def test_forces_a_dry_run_when_the_runtime_is_dry_running(
        self, apply: bool
    ) -> None:
        config = inventory_config()
        harness = harness_for(config, dry_run=True)
        create_inventory_table(harness.memory, config)
        put_inventory_object(harness.memory)

        response = harness.apply_partition(register_item(apply).to_dict())

        assert response == {"action": "register", "outcome": "dry_run", "dryRun": True}
        assert not harness.is_registered()

    def test_correlates_the_published_events_with_the_request_id(
        self, lake: ReconcileHarness
    ) -> None:
        lake.apply_partition(register_item(True).to_dict(), "request-7")

        published = lake.memory.log.published
        assert published != ()
        assert {envelope.correlation_id for envelope in published} == {"request-7"}
        assert {envelope.origin for envelope in published} == {EventOrigin.RECONCILE}

    def test_answers_the_action_of_the_item_and_the_outcome_of_the_repair(
        self, lake: ReconcileHarness
    ) -> None:
        response = lake.apply_partition(violation_item().to_dict())

        assert response == {
            "action": "report_violation",
            "outcome": "reported",
            "dryRun": False,
        }

    def test_answers_the_outcome_of_a_repair_that_found_nothing_to_register(
        self, lake: ReconcileHarness
    ) -> None:
        item = register_item(True)
        eu_item = ReconcileItem(
            item.table,
            ("eu",),
            item.action,
            S3Location(BUCKET, "lake/inventory/region=eu/"),
            True,
        )

        response = lake.apply_partition(eu_item.to_dict())

        assert response == {"action": "register", "outcome": "skipped", "dryRun": False}

    def test_answers_the_outcome_of_a_repair_of_a_table_missing_from_the_catalog(
        self, harness: ReconcileHarness
    ) -> None:
        put_inventory_object(harness.memory)

        response = harness.apply_partition(register_item(True).to_dict())

        assert response == {
            "action": "register",
            "outcome": "quarantined",
            "dryRun": False,
        }

    def test_ignores_the_keys_a_workflow_adds_to_the_item(
        self, lake: ReconcileHarness
    ) -> None:
        event = {**register_item(True).to_dict(), "executionName": "run-1"}

        response = lake.apply_partition(event)

        assert response["outcome"] == "registered"

    def test_sees_a_table_created_outside_the_runtime_since_the_previous_invocation(
        self,
    ) -> None:
        config = inventory_config()
        harness = harness_for(config)
        put_inventory_object(harness.memory)
        before = harness.runtime.repair.apply(register_item(True), "request-0")
        create_inventory_table(harness.memory, config)

        response = harness.apply_partition(register_item(True).to_dict())

        assert before is RepairOutcome.QUARANTINED
        assert response["outcome"] == "registered"


class TestApplyPartitionValidation:
    @pytest.mark.parametrize(("event", "field"), ITEM_VIOLATIONS)
    def test_rejects_an_item_the_plan_codec_rejects(
        self, lake: ReconcileHarness, event: dict[str, object], field: str
    ) -> None:
        with pytest.raises(ReconcileInputError, match=field):
            lake.apply_partition(event)

        assert not lake.is_registered()

    @pytest.mark.parametrize("apply", [True, False])
    @pytest.mark.parametrize("table", [TableRef(DATABASE, "missing"), SHADOW_REF])
    def test_rejects_an_item_of_a_table_that_is_not_configured(
        self, lake: ReconcileHarness, table: TableRef, apply: bool
    ) -> None:
        item = register_item(apply, table)

        with pytest.raises(ReconcileInputError, match=table.qualified_name):
            lake.apply_partition(item.to_dict())


class TestApplyPartitionFailures:
    def test_lets_a_failed_publication_propagate_for_the_workflow_to_retry(
        self,
    ) -> None:
        harness = harness_with_failing_bus()

        with pytest.raises(RepairPublishFailed):
            harness.apply_partition(register_item(True).to_dict())

    def test_logs_no_applied_item_when_the_repair_fails(
        self, reconcile_log: ReconcileLog
    ) -> None:
        harness = harness_with_failing_bus()

        with pytest.raises(RepairPublishFailed):
            harness.apply_partition(register_item(True).to_dict())

        assert reconcile_log.records(ITEM_APPLIED_MESSAGE) == []


class TestApplyPartitionLogging:
    def test_logs_the_applied_item_with_its_outcome(
        self, lake: ReconcileHarness, reconcile_log: ReconcileLog
    ) -> None:
        lake.apply_partition(register_item(True).to_dict())

        record = reconcile_log.single(ITEM_APPLIED_MESSAGE)
        assert record.levelno == logging.INFO
        assert extra_of(record, "database") == DATABASE
        assert extra_of(record, "table") == INVENTORY
        assert extra_of(record, "values") in (REGION_VALUES, list(REGION_VALUES))
        assert extra_of(record, "action") == "register"
        assert extra_of(record, "outcome") == "registered"
        assert extra_of(record, "dry_run") is False

    def test_logs_a_dry_run_as_such(
        self, lake: ReconcileHarness, reconcile_log: ReconcileLog
    ) -> None:
        lake.apply_partition(register_item(False).to_dict())

        record = reconcile_log.single(ITEM_APPLIED_MESSAGE)
        assert extra_of(record, "outcome") == "dry_run"
        assert extra_of(record, "dry_run") is True

    def test_logs_a_violation_with_no_partition_values(
        self, lake: ReconcileHarness, reconcile_log: ReconcileLog
    ) -> None:
        lake.apply_partition(violation_item().to_dict())

        record = reconcile_log.single(ITEM_APPLIED_MESSAGE)
        assert extra_of(record, "action") == "report_violation"
        assert extra_of(record, "values") in ((), [])


class TestReconcileInvocation:
    @pytest.mark.parametrize(("call", "event"), INVOCATIONS)
    def test_starts_a_new_invocation_once_per_call(
        self,
        harness: ReconcileHarness,
        invocation_spy: InvocationSpy,
        call: HandlerCall,
        event: Mapping[str, object],
    ) -> None:
        call(harness, event)

        assert invocation_spy.calls == 1

    @pytest.mark.parametrize("call", EVERY_HANDLER)
    def test_starts_the_invocation_before_it_reads_the_event(
        self,
        harness: ReconcileHarness,
        invocation_spy: InvocationSpy,
        call: HandlerCall,
    ) -> None:
        with pytest.raises(ReconcileInputError):
            call(harness, {})

        assert invocation_spy.calls == 1

    @pytest.mark.parametrize("call", EVERY_HANDLER)
    @pytest.mark.parametrize("text", NOT_MAPPING_EVENTS)
    def test_rejects_an_event_that_is_not_a_mapping(
        self, harness: ReconcileHarness, call: HandlerCall, text: str
    ) -> None:
        event = json.loads(text)

        with pytest.raises(ReconcileInputError):
            call(harness, event)


class TestReconcileHandlersCodec:
    def test_encodes_the_plan_with_the_codec_it_was_given(
        self, harness: ReconcileHarness
    ) -> None:
        stage_mixed_lake(harness.memory)
        codec = RecordingCodec()
        handlers = ReconcileHandlers(harness.runtime, codec)

        response = handlers.plan_table(table_event(), FakeLambdaContext())

        assert codec.encoded_counts == [response["itemCount"]]
        assert harness.archived_items(response) == harness.planned_items(
            ReconcileScope.all(), True
        )

    def test_reads_the_item_with_the_codec_it_was_given(
        self, lake: ReconcileHarness
    ) -> None:
        codec = RecordingCodec()
        handlers = ReconcileHandlers(lake.runtime, codec)
        event = register_item(True).to_dict()

        handlers.apply_partition(event, FakeLambdaContext())

        assert codec.items_read == [event]


class TestLambdaFunctions:
    def test_lists_the_tables_of_the_installed_runtime(
        self, installed: ReconcileHarness
    ) -> None:
        response = list_tables(listing_event(apply=False), FakeLambdaContext())

        assert listed_rows(response) == [(DATABASE, INVENTORY, False, "recent")]

    def test_plans_a_table_of_the_installed_runtime_named_after_the_request(
        self, installed: ReconcileHarness
    ) -> None:
        response = plan_table(
            table_event(), FakeLambdaContext(aws_request_id=OTHER_REQUEST_ID)
        )

        assert response["key"] == ARCHIVE.key_for(
            plan_name(request_id=OTHER_REQUEST_ID)
        )
        assert installed.archived_items(response) == installed.planned_items(
            ReconcileScope.all(), True
        )

    def test_applies_an_item_with_the_installed_runtime(
        self, installed: ReconcileHarness
    ) -> None:
        response = apply_partition(register_item(True).to_dict(), FakeLambdaContext())

        assert response == {
            "action": "register",
            "outcome": "registered",
            "dryRun": False,
        }
        assert installed.is_registered()

    def test_lists_the_tables_of_the_runtime_installed_at_call_time(
        self, installed: ReconcileHarness
    ) -> None:
        first = list_tables(listing_event(), FakeLambdaContext())
        rates_config = parse_config(config_document(tables=[table_entry(RATES)]))
        LAMBDA_RUNTIME.use(harness_for(rates_config).runtime)

        second = list_tables(listing_event(), FakeLambdaContext())

        assert [row[1] for row in listed_rows(first)] == [INVENTORY]
        assert [row[1] for row in listed_rows(second)] == [RATES]

    def test_plans_into_the_archive_of_the_runtime_installed_at_call_time(
        self, installed: ReconcileHarness
    ) -> None:
        other = harness_for(inventory_config())
        first = plan_table(table_event(), FakeLambdaContext())
        LAMBDA_RUNTIME.use(other.runtime)

        second = plan_table(table_event(), FakeLambdaContext())

        assert installed.archived_items(first) == installed.planned_items(
            ReconcileScope.all(), True
        )
        assert other.archived_payload(second) == b"[]"

    def test_applies_with_the_runtime_installed_at_call_time(
        self, installed: ReconcileHarness
    ) -> None:
        config = inventory_config()
        other = harness_for(config)
        create_inventory_table(other.memory, config)
        put_inventory_object(other.memory)
        LAMBDA_RUNTIME.use(other.runtime)

        apply_partition(register_item(True).to_dict(), FakeLambdaContext())

        assert other.is_registered()
        assert not installed.is_registered()

    def test_rejects_an_event_that_is_not_a_mapping(
        self, installed: ReconcileHarness
    ) -> None:
        event = json.loads("[]")

        with pytest.raises(ReconcileInputError):
            list_tables(event, FakeLambdaContext())

    @pytest.mark.parametrize("call", EVERY_LAMBDA_FUNCTION)
    def test_begins_the_invocation_deadline_from_the_context(
        self, installed: ReconcileHarness, call: LambdaFunctionCall
    ) -> None:
        call(FakeLambdaContext(remaining_milliseconds=FIRST_INVOCATION_MILLISECONDS))

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=FIRST_INVOCATION_MILLISECONDS
        )

    @pytest.mark.parametrize("call", EVERY_LAMBDA_FUNCTION)
    def test_follows_the_context_of_the_latest_invocation(
        self, installed: ReconcileHarness, call: LambdaFunctionCall
    ) -> None:
        call(FakeLambdaContext(remaining_milliseconds=FIRST_INVOCATION_MILLISECONDS))

        call(FakeLambdaContext(remaining_milliseconds=SECOND_INVOCATION_MILLISECONDS))

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )

    @pytest.mark.parametrize("call", EVERY_LAMBDA_FUNCTION)
    def test_follows_the_context_of_the_invocation_after_one_that_rejected_its_event(
        self, installed: ReconcileHarness, call: LambdaFunctionCall
    ) -> None:
        with pytest.raises(ReconcileInputError):
            list_tables(
                json.loads("[]"), FakeLambdaContext(FIRST_INVOCATION_MILLISECONDS)
            )

        call(FakeLambdaContext(remaining_milliseconds=SECOND_INVOCATION_MILLISECONDS))

        assert LAMBDA_RUNTIME.deadline.remaining() == timedelta(
            milliseconds=SECOND_INVOCATION_MILLISECONDS
        )
