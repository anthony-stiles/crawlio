import copy
import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from operator import attrgetter
from types import MappingProxyType
from typing import NoReturn
from zoneinfo import ZoneInfo

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.application.partition_repair import (
    PartitionRepair,
    RepairOutcome,
    RepairPublishFailed,
)
from crawlio.application.reconcile import ReconcilePlanner, ReconcileScope
from crawlio.config.document import CrawlioConfig
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectKey, PartitionRef
from crawlio.domain.layout import S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import PartitionState
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION, InMemoryPorts
from crawlio.handlers.plan_codec import ReconcilePlanCodec
from crawlio.handlers.reconcile import (
    ApplyResponse,
    PlanResponse,
    ReconcileHandlers,
    ReconcileInputError,
    ScopeName,
    TablesResponse,
)
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.archive import ArchivedObjectNotFound, ArchiveUnavailable

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    BUCKET,
    BUS_NAME,
    CRAWLIO_VERSION,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    NOW,
    REGION_DIRECTORY,
    REGION_VALUES,
    FlakySink,
    config_document,
    create_inventory_table,
    event_bus_sink,
    inventory_config,
    inventory_key,
    log_sink,
    new_memory_ports,
    parse_config,
    put_inventory_object,
    register_item,
    register_item_for_region,
    table_entry,
    with_event_bus_sink,
)

type HandlerCall = Callable[[Harness, Mapping[str, object]], object]
type EventBuilder = Callable[..., dict[str, object]]

RECONCILE_LOGGER = "crawlio.handlers.reconcile"
PLAN_WRITTEN_MESSAGE = "reconcile plan written"
ITEM_APPLIED_MESSAGE = "reconcile item applied"
REQUEST_ID = "request-1"
PLAN_STAMP = "20261028T153000Z"
ARCHIVE = DEFAULT_ARCHIVE_LOCATION
BUS_SINK_NAME = f"eventbridge:{BUS_NAME}"
SCOPES = [ScopeName.RECENT.value, ScopeName.ALL.value]
CODEC = ReconcilePlanCodec()
HUGE_SIZE = 1_000_000
HUGE_TEXT = "x" * HUGE_SIZE
MAXIMUM_MESSAGE_LENGTH = 1_000
CUT_MARKER = "... [truncated]"
FIELD_WINDOW = 80
MAXIMUM_REQUEST_ID_LENGTH = 128
LARGE_PLAN_SIZE = 20_000
LARGE_PLAN_SECONDS = 5.0
TRACKED_VALUES = (("us",), ("eu",))
TABLE_ROOT = S3Location(BUCKET, "lake/inventory/")
STRAY_DIRECTORY = S3Location(BUCKET, "lake/inventory/stray/")
EU_DIRECTORY = S3Location(BUCKET, "lake/inventory/region=eu/")
EXTRA_KEYS: dict[str, object] = {
    "executionName": "run-1",
    "nested": {"items": [1, 2, {"deep": None}]},
    "dryRun": True,
    "bucket": "ignored",
    "key": None,
    "tables": [],
}


class NumericTruth(int):
    pass


@dataclass(frozen=True, slots=True)
class Harness:
    memory: InMemoryPorts
    runtime: CrawlioRuntime

    @classmethod
    def over(
        cls,
        config: CrawlioConfig,
        dry_run: bool = False,
        memory: InMemoryPorts | None = None,
    ) -> Harness:
        ports = memory if memory is not None else new_memory_ports()

        return cls(ports, ports.runtime(config, dry_run))

    def dry_running(self) -> Harness:
        return Harness(self.memory, self.memory.runtime(self.runtime.config, True))

    def list_tables(self, event: Mapping[str, object]) -> TablesResponse:
        return ReconcileHandlers(self.runtime).list_tables(event)

    def plan_table(
        self, event: Mapping[str, object], request_id: str = REQUEST_ID
    ) -> PlanResponse:
        handlers = ReconcileHandlers(self.runtime)

        return handlers.plan_table(event, FakeLambdaContext(aws_request_id=request_id))

    def apply_partition(
        self, event: Mapping[str, object], request_id: str = REQUEST_ID
    ) -> ApplyResponse:
        handlers = ReconcileHandlers(self.runtime)

        return handlers.apply_partition(
            event, FakeLambdaContext(aws_request_id=request_id)
        )

    def archived_payload(self, response: PlanResponse) -> bytes:
        return self.memory.archive.get(f"s3://{response['bucket']}/{response['key']}")

    def archived_items(self, response: PlanResponse) -> tuple[ReconcileItem, ...]:
        return CODEC.decode(self.archived_payload(response))


@dataclass(frozen=True, slots=True)
class LakeSnapshot:
    table: CatalogTable | None
    partitions: tuple[CatalogPartition, ...]
    states: tuple[PartitionState | None, ...]
    log: tuple[Envelope, ...]
    bus: tuple[Envelope, ...]

    @classmethod
    def of(cls, memory: InMemoryPorts) -> LakeSnapshot:
        table = memory.catalog.get_table(INVENTORY_REF)

        return cls(
            table,
            cls._partitions_of(memory, table),
            tuple(
                memory.state.find_partition(INVENTORY_REF, values)
                for values in TRACKED_VALUES
            ),
            memory.log.published,
            memory.bus(BUS_NAME).published,
        )

    @staticmethod
    def _partitions_of(
        memory: InMemoryPorts, table: CatalogTable | None
    ) -> tuple[CatalogPartition, ...]:
        if table is None:
            return ()

        return tuple(
            sorted(
                memory.catalog.list_partitions(table),
                key=lambda partition: partition.values,
            )
        )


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


def item_event(**overrides: object) -> dict[str, object]:
    return {**register_item(True).to_dict(), **overrides}


def plan_name(stamp: str = PLAN_STAMP, request_id: str = REQUEST_ID) -> str:
    return f"reconcile/{DATABASE}/{INVENTORY}/{stamp}-{request_id}.json"


def partition_item(
    action: ReconcileAction,
    location: S3Location = REGION_DIRECTORY,
    values: tuple[str, ...] = REGION_VALUES,
) -> ReconcileItem:
    if action is ReconcileAction.REPORT_VIOLATION:
        return ReconcileItem(INVENTORY_REF, (), action, location, True)

    return ReconcileItem(INVENTORY_REF, values, action, location, True)


def expired_candidate_state() -> PartitionState:
    long_ago = NOW - timedelta(days=3650)
    partition = PartitionRef(INVENTORY_REF, ("region",), REGION_VALUES)
    registered = PartitionState.registered(partition, REGION_DIRECTORY, long_ago)

    return registered.mark_empty_candidate(long_ago)


def unregistered_lake() -> Harness:
    config = inventory_config([log_sink(), event_bus_sink()])
    harness = Harness.over(config)
    create_inventory_table(harness.memory, config)
    put_inventory_object(harness.memory)

    return harness


def populated_lake(expired_candidate: bool = False) -> Harness:
    harness = unregistered_lake()
    harness.apply_partition(register_item(True).to_dict())
    if expired_candidate:
        harness.memory.state.save_partition(expired_candidate_state())

    return harness


def drained_lake(expired_candidate: bool = False) -> Harness:
    harness = populated_lake(expired_candidate)
    harness.memory.objects.delete(inventory_key())

    return harness


def lake_behind_flaky_bus(dry_run: bool = False) -> tuple[Harness, FlakySink]:
    config = inventory_config([event_bus_sink()])
    memory = new_memory_ports()
    create_inventory_table(memory, config)
    put_inventory_object(memory)
    bus = FlakySink(BUS_SINK_NAME, failures=1)
    ports = with_event_bus_sink(memory.ports(), bus)

    return Harness(memory, CrawlioRuntime(config, ports, dry_run, CRAWLIO_VERSION)), bus


def staged_registration() -> tuple[Harness, ReconcileItem]:
    harness = populated_lake()
    put_inventory_object(harness.memory, region="eu")

    return harness, register_item_for_region("eu")


def staged_emptiness() -> tuple[Harness, ReconcileItem]:
    return drained_lake(), partition_item(ReconcileAction.MARK_EMPTY)


def staged_removal() -> tuple[Harness, ReconcileItem]:
    return drained_lake(True), partition_item(ReconcileAction.REMOVE)


def staged_violation() -> tuple[Harness, ReconcileItem]:
    item = partition_item(ReconcileAction.REPORT_VIOLATION, STRAY_DIRECTORY)

    return populated_lake(), item


def violation_event(**overrides: object) -> dict[str, object]:
    item = partition_item(ReconcileAction.REPORT_VIOLATION, STRAY_DIRECTORY)

    return {**item.to_dict(), **overrides}


def partition_event(
    action: ReconcileAction,
    location: S3Location = REGION_DIRECTORY,
    values: tuple[str, ...] = REGION_VALUES,
) -> dict[str, object]:
    return partition_item(action, location, values).to_dict()


def lake_for(action: ReconcileAction, dry_run: bool) -> Harness:
    lake = populated_lake(expired_candidate=action is ReconcileAction.REMOVE)

    return lake.dry_running() if dry_run else lake


def raising(error: Exception) -> Callable[..., NoReturn]:
    def fail(*_arguments: object, **_keywords: object) -> NoReturn:
        raise error

    return fail


def many_items(
    _planner: ReconcilePlanner,
    _contract: TableContract,
    _scope: ReconcileScope,
    apply: bool,
) -> Iterator[ReconcileItem]:
    return (
        register_item_for_region(f"r{number}", apply)
        for number in range(LARGE_PLAN_SIZE)
    )


def failing_after_one_item(
    _planner: ReconcilePlanner,
    _contract: TableContract,
    _scope: ReconcileScope,
    apply: bool,
) -> Iterator[ReconcileItem]:
    yield register_item_for_region("us", apply)
    raise ConnectionError("object store offline")


def no_partition_keys_config() -> CrawlioConfig:
    entry = table_entry(INVENTORY, partitionKeys=[])

    return parse_config(config_document(tables=[entry]))


STAGED_ITEMS = {
    ReconcileAction.REGISTER: staged_registration,
    ReconcileAction.MARK_EMPTY: staged_emptiness,
    ReconcileAction.REMOVE: staged_removal,
    ReconcileAction.REPORT_VIOLATION: staged_violation,
}
LIVE_OUTCOMES = {
    ReconcileAction.REGISTER: RepairOutcome.REGISTERED,
    ReconcileAction.MARK_EMPTY: RepairOutcome.MARKED_EMPTY,
    ReconcileAction.REMOVE: RepairOutcome.REMOVED,
    ReconcileAction.REPORT_VIOLATION: RepairOutcome.REPORTED,
}
ACTIONS = [pytest.param(action, id=action.value) for action in ReconcileAction]
VALUE_ACTIONS = [
    action
    for action in ReconcileAction
    if action is not ReconcileAction.REPORT_VIOLATION
]
VALUE_ACTION_PARAMS = [
    pytest.param(action, id=action.value) for action in VALUE_ACTIONS
]
CASE_VARIANTS = [
    pytest.param(DATABASE.upper(), INVENTORY, id="upper-case-database"),
    pytest.param(DATABASE, INVENTORY.title(), id="capitalised-table"),
    pytest.param("Example_Db", "INVENTORY", id="mixed-case-database"),
]
ALL_HANDLERS = [
    pytest.param(Harness.list_tables, listing_event, id="list_tables"),
    pytest.param(Harness.plan_table, table_event, id="plan_table"),
    pytest.param(Harness.apply_partition, item_event, id="apply_partition"),
]
SCOPED_HANDLERS = ALL_HANDLERS[:2]
MISSPELLED_SCOPES = [
    "Recent",
    "RECENT",
    "All",
    "ALL",
    " recent",
    "recent ",
    "all\n",
    "\tall",
    "recent\x00",
    "\uff41ll",
    "recent,all",
    "recen",
]
NON_BOOLEAN_FLAGS = [
    pytest.param(1.0, id="float-one"),
    pytest.param(0.0, id="float-zero"),
    pytest.param(-1, id="minus-one"),
    pytest.param(2, id="two"),
    pytest.param([], id="empty-list"),
    pytest.param({}, id="empty-object"),
    pytest.param([True], id="list-of-true"),
    pytest.param("True", id="capitalised-true"),
    pytest.param("yes", id="yes"),
    pytest.param(NumericTruth(1), id="int-subclass-one"),
    pytest.param(NumericTruth(0), id="int-subclass-zero"),
]
PADDINGS = [" {}", "{} ", "\t{}", "{}\n", "{}\x00", "\u00a0{}"]
UNSAFE_REQUEST_IDS = [
    pytest.param("", id="empty"),
    pytest.param("a" * (MAXIMUM_REQUEST_ID_LENGTH + 1), id="one-over-the-limit"),
    pytest.param("a/b", id="slash"),
    pytest.param("/", id="only-a-slash"),
    pytest.param("/leading", id="leading-slash"),
    pytest.param("trailing/", id="trailing-slash"),
    pytest.param("../../escape", id="parent-traversal"),
    pytest.param("..", id="parent-directory"),
    pytest.param(".", id="current-directory"),
    pytest.param("a.b", id="dot"),
    pytest.param("a_b", id="underscore"),
    pytest.param("a b", id="space"),
    pytest.param(" padded ", id="padded"),
    pytest.param("tab\there", id="tab"),
    pytest.param("line\nbreak", id="line-break"),
    pytest.param("request-1\n", id="trailing-line-break"),
    pytest.param("na\u00efve-\u00e9", id="accented-letters"),
    pytest.param("\u65e5\u672c\u8a9e-\U0001f600", id="japanese-and-emoji"),
    pytest.param("\uff21\uff22\uff23", id="fullwidth-letters"),
    pytest.param("\u0661\u0662\u0663", id="arabic-indic-digits"),
    pytest.param("100%", id="percent"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("q?x=1#frag", id="query-and-fragment"),
    pytest.param("a\x00b", id="null-character"),
    pytest.param("\u202e", id="right-to-left-override"),
]
SAFE_REQUEST_IDS = [
    pytest.param("7f3c0b4e-1d2a-4b5c-8e9f-0a1b2c3d4e5f", id="uuid"),
    pytest.param("A", id="one-letter"),
    pytest.param("0", id="one-digit"),
    pytest.param("-", id="only-a-hyphen"),
    pytest.param("Req-1-2", id="mixed-case"),
    pytest.param("a" * MAXIMUM_REQUEST_ID_LENGTH, id="at-the-limit"),
]
STAMP_CASES = [
    pytest.param(
        datetime(2026, 12, 31, 20, 0, tzinfo=timezone(timedelta(hours=-5))),
        "20270101T010000Z",
        id="next-year-behind-utc",
    ),
    pytest.param(
        datetime(2026, 3, 1, 0, 30, tzinfo=timezone(timedelta(hours=14))),
        "20260228T103000Z",
        id="previous-day-ahead-of-utc",
    ),
    pytest.param(
        datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("America/New_York")),
        "20260701T160000Z",
        id="daylight-saving-zone",
    ),
    pytest.param(
        datetime(2026, 11, 1, 0, 0, tzinfo=ZoneInfo("Pacific/Auckland")),
        "20261031T110000Z",
        id="southern-hemisphere-zone",
    ),
    pytest.param(
        datetime(
            2024, 2, 29, 23, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-12))
        ),
        "20240301T115959Z",
        id="leap-day-with-microseconds",
    ),
    pytest.param(
        datetime(2026, 10, 28, 15, 30, 59, 999999, tzinfo=UTC),
        "20261028T153059Z",
        id="microseconds-truncated",
    ),
]


@dataclass(frozen=True, slots=True)
class HugeRejection:
    call: HandlerCall
    event: Mapping[str, object]
    field: str
    case: str


def huge_rejection(
    call: HandlerCall, event: Mapping[str, object], field: str, case: str
) -> HugeRejection:
    return HugeRejection(call, event, field, case)


HUGE_EVENTS = [
    huge_rejection(
        Harness.list_tables, listing_event(scope=HUGE_TEXT), "scope", "list-text-scope"
    ),
    huge_rejection(
        Harness.list_tables,
        listing_event(scope=[HUGE_TEXT]),
        "scope",
        "list-list-scope",
    ),
    huge_rejection(
        Harness.list_tables, listing_event(apply=HUGE_TEXT), "apply", "list-text-apply"
    ),
    huge_rejection(
        Harness.list_tables,
        listing_event(apply=[HUGE_TEXT]),
        "apply",
        "list-list-apply",
    ),
    huge_rejection(
        Harness.plan_table, table_event(scope=HUGE_TEXT), "scope", "plan-text-scope"
    ),
    huge_rejection(
        Harness.plan_table, table_event(apply=HUGE_TEXT), "apply", "plan-text-apply"
    ),
    huge_rejection(
        Harness.plan_table, table_event(apply=[HUGE_TEXT]), "apply", "plan-list-apply"
    ),
    huge_rejection(
        Harness.plan_table,
        table_event(database=" " * HUGE_SIZE),
        "database",
        "plan-blank-database",
    ),
    huge_rejection(
        Harness.plan_table,
        table_event(database=[HUGE_TEXT]),
        "database",
        "plan-list-database",
    ),
    huge_rejection(
        Harness.plan_table,
        table_event(database=HUGE_TEXT),
        "table",
        "plan-unknown-database",
    ),
    huge_rejection(
        Harness.plan_table,
        table_event(table=HUGE_TEXT),
        "table",
        "plan-unknown-table",
    ),
    huge_rejection(
        Harness.plan_table,
        table_event(database=HUGE_TEXT, table=HUGE_TEXT),
        "table",
        "plan-unknown-database-and-table",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(action=HUGE_TEXT),
        "action",
        "apply-text-action",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(location=HUGE_TEXT),
        "location",
        "apply-bad-uri",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(apply=HUGE_TEXT),
        "apply",
        "apply-text-flag",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(database=HUGE_TEXT),
        "table",
        "apply-unknown-database",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(database="a." + HUGE_TEXT),
        "database",
        "apply-dotted-database",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(table=" " * HUGE_SIZE),
        "table",
        "apply-blank-table",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(table=[HUGE_TEXT]),
        "table",
        "apply-list-table",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(values=["a/" + HUGE_TEXT]),
        "values",
        "apply-value-with-slash",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(values=[" " * HUGE_SIZE]),
        "values",
        "apply-blank-value",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(values=[HUGE_TEXT, 7]),
        "values",
        "apply-value-not-text",
    ),
]
HUGE_ITEM_EVENTS = [
    huge_rejection(
        Harness.apply_partition,
        item_event(values=[HUGE_TEXT]),
        "location",
        "register-values-of-another-directory",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(values=[HUGE_TEXT, HUGE_TEXT]),
        "values",
        "register-too-many-values",
    ),
    huge_rejection(
        Harness.apply_partition,
        item_event(location=f"s3://{BUCKET}/lake/inventory/{HUGE_TEXT}/"),
        "location",
        "register-location-of-another-directory",
    ),
    huge_rejection(
        Harness.apply_partition,
        violation_event(location=f"s3://{BUCKET}/{HUGE_TEXT}/"),
        "location",
        "violation-location-outside-the-table",
    ),
    huge_rejection(
        Harness.apply_partition,
        violation_event(location=f"s3://other-bucket/{HUGE_TEXT}/"),
        "location",
        "violation-location-in-another-bucket",
    ),
]
REJECTED_EVENTS = [
    pytest.param(
        Harness.list_tables, listing_event(scope="everything"), id="list-unknown-scope"
    ),
    pytest.param(Harness.list_tables, json.loads("[]"), id="list-not-a-mapping"),
    pytest.param(
        Harness.plan_table, table_event(table="missing"), id="plan-unknown-table"
    ),
    pytest.param(Harness.plan_table, table_event(apply="true"), id="plan-text-flag"),
    pytest.param(Harness.plan_table, json.loads("null"), id="plan-not-a-mapping"),
    pytest.param(
        Harness.apply_partition, item_event(table="missing"), id="apply-unknown-table"
    ),
    pytest.param(
        Harness.apply_partition, item_event(action="explode"), id="apply-bad-action"
    ),
    pytest.param(Harness.apply_partition, json.loads("42"), id="apply-not-a-mapping"),
]
OUTSIDE_LOCATIONS = [
    pytest.param(
        S3Location("other-bucket", "lake/inventory/region=us/"), id="another-bucket"
    ),
    pytest.param(S3Location(BUCKET, "elsewhere/region=us/"), id="another-prefix"),
    pytest.param(S3Location(BUCKET, "lake/"), id="parent-of-the-table"),
    pytest.param(S3Location(BUCKET, ""), id="root-of-the-bucket"),
    pytest.param(
        S3Location(BUCKET, "lake/inventory-archive/region=us/"),
        id="sibling-sharing-the-name",
    ),
]
VIOLATION_LOCATIONS_REJECTED = [
    *OUTSIDE_LOCATIONS,
    pytest.param(TABLE_ROOT, id="the-table-root-itself"),
]
VIOLATION_LOCATIONS_ACCEPTED = [
    pytest.param(STRAY_DIRECTORY, id="directory-in-the-table"),
    pytest.param(S3Location(BUCKET, "lake/inventory/stray/deeper/"), id="nested"),
    pytest.param(
        S3Location(BUCKET, "lake/inventory/region=us/extra/"),
        id="below-a-partition-directory",
    ),
    pytest.param(
        S3Location(BUCKET, "lake/inventory/inventory/"), id="repeating-the-table-name"
    ),
]
DIRECTORY_MISFITS = [
    *OUTSIDE_LOCATIONS,
    pytest.param(TABLE_ROOT, id="the-table-root-itself"),
    pytest.param(EU_DIRECTORY, id="directory-of-other-values"),
    pytest.param(
        S3Location(BUCKET, "lake/inventory/region=us/extra/"), id="below-the-directory"
    ),
    pytest.param(
        S3Location(BUCKET, "lake/inventory/region=us-west/"),
        id="sharing-the-directory-name",
    ),
]
MISMATCHES: dict[str, tuple[tuple[str, ...], S3Location]] = {
    "values-of-another-directory": (("eu",), REGION_DIRECTORY),
    "more-values-than-partition-keys": (("us", "extra"), REGION_DIRECTORY),
}
MISMATCHED_ITEMS = [
    pytest.param(action, values, location, id=f"{action.value}-{case}")
    for action in VALUE_ACTIONS
    for case, (values, location) in MISMATCHES.items()
]


@pytest.fixture
def harness() -> Harness:
    return Harness.over(inventory_config())


@pytest.fixture
def lake() -> Harness:
    return unregistered_lake()


@pytest.fixture
def reconcile_log(caplog: pytest.LogCaptureFixture) -> ReconcileLog:
    return ReconcileLog(caplog)


@pytest.fixture
def archive_writes(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    writes: list[str] = []
    archive = harness.memory.archive
    put = archive.put

    def record(name: str, payload: bytes) -> str:
        writes.append(name)

        return put(name, payload)

    monkeypatch.setattr(archive, "put", record)

    return writes


class TestScopeSpelling:
    @pytest.mark.parametrize(("call", "builder"), SCOPED_HANDLERS)
    @pytest.mark.parametrize("scope", MISSPELLED_SCOPES)
    def test_rejects_a_scope_that_is_not_spelled_exactly(
        self, harness: Harness, call: HandlerCall, builder: EventBuilder, scope: str
    ) -> None:
        with pytest.raises(ReconcileInputError, match="scope"):
            call(harness, builder(scope=scope))

    def test_answers_with_plain_text_for_a_scope_given_as_a_member_of_the_enum(
        self, harness: Harness
    ) -> None:
        response = harness.list_tables(listing_event(scope=ScopeName.ALL))

        [entry] = response["tables"]
        assert entry["scope"] == "all"
        assert type(entry["scope"]) is str

    @pytest.mark.parametrize("scope", list(ScopeName))
    def test_plans_with_a_scope_given_as_a_member_of_the_enum(
        self, harness: Harness, scope: ScopeName
    ) -> None:
        response = harness.plan_table(table_event(scope=scope))

        assert response["itemCount"] == 0


class TestApplyFlagTypes:
    @pytest.mark.parametrize(("call", "builder"), ALL_HANDLERS)
    @pytest.mark.parametrize("flag", NON_BOOLEAN_FLAGS)
    def test_rejects_a_flag_that_only_looks_like_a_boolean(
        self, harness: Harness, call: HandlerCall, builder: EventBuilder, flag: object
    ) -> None:
        with pytest.raises(ReconcileInputError, match="apply"):
            call(harness, builder(apply=flag))


class TestNamesWithStrayCharacters:
    @pytest.mark.parametrize("padding", PADDINGS)
    @pytest.mark.parametrize(
        ("field", "name"), [("database", DATABASE), ("table", INVENTORY)]
    )
    def test_rejects_a_plan_for_a_name_with_stray_characters(
        self,
        harness: Harness,
        reconcile_log: ReconcileLog,
        field: str,
        name: str,
        padding: str,
    ) -> None:
        event = table_event(**{field: padding.format(name)})

        with pytest.raises(ReconcileInputError):
            harness.plan_table(event)

        assert reconcile_log.records(PLAN_WRITTEN_MESSAGE) == []

    @pytest.mark.parametrize("padding", PADDINGS)
    @pytest.mark.parametrize(
        ("field", "name"), [("database", DATABASE), ("table", INVENTORY)]
    )
    def test_rejects_an_item_of_a_name_with_stray_characters(
        self, lake: Harness, field: str, name: str, padding: str
    ) -> None:
        before = LakeSnapshot.of(lake.memory)
        event = item_event(**{field: padding.format(name)})

        with pytest.raises(ReconcileInputError):
            lake.apply_partition(event)

        assert LakeSnapshot.of(lake.memory) == before


class TestBoundedErrorMessages:
    @pytest.mark.parametrize("rejected", HUGE_EVENTS, ids=attrgetter("case"))
    def test_cuts_the_message_to_the_limit_for_the_value_it_rejects(
        self, harness: Harness, rejected: HugeRejection
    ) -> None:
        with pytest.raises(ReconcileInputError) as rejection:
            rejected.call(harness, rejected.event)

        message = str(rejection.value)
        assert len(message) == MAXIMUM_MESSAGE_LENGTH
        assert message.endswith(CUT_MARKER)
        assert rejected.field in message[:FIELD_WINDOW]

    @pytest.mark.parametrize("rejected", HUGE_ITEM_EVENTS, ids=attrgetter("case"))
    def test_cuts_the_message_for_an_item_that_does_not_fit_its_table(
        self, lake: Harness, rejected: HugeRejection
    ) -> None:
        with pytest.raises(ReconcileInputError) as rejection:
            rejected.call(lake, rejected.event)

        message = str(rejection.value)
        assert len(message) <= MAXIMUM_MESSAGE_LENGTH
        assert len(message) < MAXIMUM_MESSAGE_LENGTH or message.endswith(CUT_MARKER)
        assert rejected.field in message[:FIELD_WINDOW]

    def test_cuts_the_message_for_a_request_id_of_any_size(
        self, harness: Harness
    ) -> None:
        with pytest.raises(ReconcileInputError) as rejection:
            harness.plan_table(table_event(), HUGE_TEXT)

        message = str(rejection.value)
        assert len(message) <= MAXIMUM_MESSAGE_LENGTH
        assert len(message) < MAXIMUM_MESSAGE_LENGTH or message.endswith(CUT_MARKER)

    @pytest.mark.parametrize(
        ("call", "event", "echoed"),
        [
            (Harness.list_tables, listing_event(scope="everything"), "everything"),
            (Harness.plan_table, table_event(table="missing"), "example_db.missing"),
            (Harness.apply_partition, item_event(action="explode"), "explode"),
        ],
        ids=["list-scope", "plan-table", "apply-action"],
    )
    def test_leaves_a_message_within_the_limit_as_it_is(
        self,
        harness: Harness,
        call: HandlerCall,
        event: Mapping[str, object],
        echoed: str,
    ) -> None:
        with pytest.raises(ReconcileInputError) as rejection:
            call(harness, event)

        message = str(rejection.value)
        assert echoed in message
        assert len(message) < MAXIMUM_MESSAGE_LENGTH
        assert CUT_MARKER not in message


class TestPlanName:
    @pytest.mark.parametrize(("moment", "stamp"), STAMP_CASES)
    def test_stamps_the_name_in_utc_for_a_clock_in_another_zone(
        self, moment: datetime, stamp: str
    ) -> None:
        memory = InMemoryPorts(ManualClock(moment), ARCHIVE)
        harness = Harness.over(inventory_config(), memory=memory)

        response = harness.plan_table(table_event())

        assert response["key"] == ARCHIVE.key_for(plan_name(stamp))

    def test_names_two_plans_of_the_same_second_after_their_request_ids(
        self, harness: Harness
    ) -> None:
        first = harness.plan_table(table_event(), "request-a")
        harness.memory.clock.advance(timedelta(milliseconds=999))

        second = harness.plan_table(table_event(), "request-b")

        assert first["key"] == ARCHIVE.key_for(plan_name(request_id="request-a"))
        assert second["key"] == ARCHIVE.key_for(plan_name(request_id="request-b"))

    def test_overwrites_the_plan_of_a_request_that_runs_twice_in_a_second(
        self, harness: Harness
    ) -> None:
        first = harness.plan_table(table_event(), "request-a")
        put_inventory_object(harness.memory)
        harness.memory.clock.advance(timedelta(milliseconds=500))

        second = harness.plan_table(table_event(), "request-a")

        assert second["key"] == first["key"]
        assert (first["itemCount"], second["itemCount"]) == (0, 1)
        assert harness.archived_items(second) == (register_item(True),)

    def test_writes_the_same_bytes_when_the_same_request_plans_an_unchanged_lake(
        self, lake: Harness
    ) -> None:
        first = lake.plan_table(table_event())
        second = lake.plan_table(table_event())

        assert first == second
        assert lake.archived_payload(first) == lake.archived_payload(second)

    @pytest.mark.parametrize("request_id", SAFE_REQUEST_IDS)
    def test_keeps_a_request_id_of_safe_characters_as_it_is(
        self, harness: Harness, request_id: str
    ) -> None:
        response = harness.plan_table(table_event(), request_id)

        assert response["key"] == ARCHIVE.key_for(plan_name(request_id=request_id))

    @pytest.mark.parametrize("request_id", UNSAFE_REQUEST_IDS)
    def test_rejects_a_request_id_that_is_not_safe_in_a_file_name(
        self,
        harness: Harness,
        reconcile_log: ReconcileLog,
        archive_writes: list[str],
        request_id: str,
    ) -> None:
        with pytest.raises(ReconcileInputError):
            harness.plan_table(table_event(), request_id)

        assert archive_writes == []
        assert reconcile_log.records(PLAN_WRITTEN_MESSAGE) == []

    def test_names_the_plan_from_the_root_of_an_archive_without_a_prefix(self) -> None:
        memory = InMemoryPorts(ManualClock(NOW), S3Location("example-archive", ""))
        harness = Harness.over(inventory_config(), memory=memory)

        response = harness.plan_table(table_event())

        assert response["bucket"] == "example-archive"
        assert response["key"] == plan_name()


class TestPlanContents:
    @pytest.mark.parametrize("scope", SCOPES)
    def test_writes_an_empty_plan_for_a_table_without_partition_keys(
        self, scope: str
    ) -> None:
        harness = Harness.over(no_partition_keys_config())
        stray = ObjectKey(BUCKET, "lake/inventory/part-0.parquet")
        harness.memory.objects.put(stray, b"data")

        response = harness.plan_table(table_event(scope=scope))

        assert harness.archived_payload(response) == b"[]"
        assert response["itemCount"] == 0

    def test_writes_a_plan_of_twenty_thousand_items(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ReconcilePlanner, "plan", many_items)

        started = time.perf_counter()
        response = harness.plan_table(table_event())
        elapsed = time.perf_counter() - started

        items = harness.archived_items(response)
        assert response["itemCount"] == LARGE_PLAN_SIZE
        assert len({item.values for item in items}) == LARGE_PLAN_SIZE
        assert all(item.apply for item in items)
        assert elapsed < LARGE_PLAN_SECONDS

    def test_lists_no_table_when_none_is_configured(self) -> None:
        config = inventory_config().model_copy(update={"tables": []})
        harness = Harness.over(config)

        response = harness.list_tables(listing_event())

        assert response == {"tables": []}


class TestEventShape:
    @pytest.mark.parametrize(("call", "builder"), ALL_HANDLERS)
    def test_answers_an_event_with_extra_keys_as_one_without(
        self, call: HandlerCall, builder: EventBuilder
    ) -> None:
        expected = call(unregistered_lake(), builder())

        response = call(unregistered_lake(), builder(**EXTRA_KEYS))

        assert response == expected

    @pytest.mark.parametrize(("call", "builder"), ALL_HANDLERS)
    def test_answers_an_event_that_is_a_read_only_mapping_as_a_plain_one(
        self, call: HandlerCall, builder: EventBuilder
    ) -> None:
        expected = call(unregistered_lake(), builder())

        response = call(unregistered_lake(), MappingProxyType(builder()))

        assert response == expected

    @pytest.mark.parametrize(("call", "builder"), ALL_HANDLERS)
    def test_leaves_the_event_as_it_found_it(
        self, lake: Harness, call: HandlerCall, builder: EventBuilder
    ) -> None:
        event = builder(**EXTRA_KEYS)
        untouched = copy.deepcopy(event)

        call(lake, event)

        assert event == untouched


class TestDryRunEverywhere:
    @pytest.mark.parametrize("action", ACTIONS)
    def test_the_staged_items_change_the_lake_when_applied_live(
        self, action: ReconcileAction
    ) -> None:
        live, item = STAGED_ITEMS[action]()
        before = LakeSnapshot.of(live.memory)

        response = live.apply_partition(item.to_dict())

        assert response["outcome"] == LIVE_OUTCOMES[action].value
        assert LakeSnapshot.of(live.memory) != before

    @pytest.mark.parametrize("action", ACTIONS)
    def test_changes_no_catalog_state_or_sink_for_an_item_marked_to_apply(
        self, action: ReconcileAction
    ) -> None:
        live, item = STAGED_ITEMS[action]()
        before = LakeSnapshot.of(live.memory)

        response = live.dry_running().apply_partition(item.to_dict())

        assert response == {
            "action": action.value,
            "outcome": "dry_run",
            "dryRun": True,
        }
        assert LakeSnapshot.of(live.memory) == before

    def test_publishes_nothing_so_an_unreachable_bus_cannot_fail_an_item(self) -> None:
        harness, bus = lake_behind_flaky_bus(dry_run=True)

        response = harness.apply_partition(register_item(True).to_dict())

        assert response["outcome"] == "dry_run"
        assert bus.published == ()

    def test_logs_an_item_marked_to_apply_as_a_dry_run(
        self, lake: Harness, reconcile_log: ReconcileLog
    ) -> None:
        lake.dry_running().apply_partition(register_item(True).to_dict())

        record = reconcile_log.single(ITEM_APPLIED_MESSAGE)
        assert extra_of(record, "outcome") == "dry_run"
        assert extra_of(record, "dry_run") is True

    def test_logs_a_plan_asked_to_apply_as_not_applied(
        self, reconcile_log: ReconcileLog
    ) -> None:
        harness = Harness.over(inventory_config(), dry_run=True)

        harness.plan_table(table_event(apply=True))

        record = reconcile_log.single(PLAN_WRITTEN_MESSAGE)
        assert extra_of(record, "apply") is False


class TestPartitionLocations:
    @pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
    @pytest.mark.parametrize("location", DIRECTORY_MISFITS)
    @pytest.mark.parametrize("action", VALUE_ACTION_PARAMS)
    def test_rejects_a_location_that_is_not_the_directory_of_the_values(
        self, action: ReconcileAction, location: S3Location, dry_run: bool
    ) -> None:
        lake = lake_for(action, dry_run)
        before = LakeSnapshot.of(lake.memory)

        with pytest.raises(ReconcileInputError):
            lake.apply_partition(partition_event(action, location))

        assert LakeSnapshot.of(lake.memory) == before

    @pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
    @pytest.mark.parametrize(("action", "values", "location"), MISMATCHED_ITEMS)
    def test_rejects_values_that_do_not_fit_the_partition_keys_or_the_location(
        self,
        action: ReconcileAction,
        values: tuple[str, ...],
        location: S3Location,
        dry_run: bool,
    ) -> None:
        lake = lake_for(action, dry_run)
        before = LakeSnapshot.of(lake.memory)

        with pytest.raises(ReconcileInputError):
            lake.apply_partition(partition_event(action, location, values))

        assert LakeSnapshot.of(lake.memory) == before

    @pytest.mark.parametrize("action", VALUE_ACTION_PARAMS)
    def test_rejects_a_partition_action_without_values(
        self, action: ReconcileAction
    ) -> None:
        lake = lake_for(action, dry_run=False)
        before = LakeSnapshot.of(lake.memory)

        with pytest.raises(ReconcileInputError):
            lake.apply_partition({**partition_event(action), "values": []})

        assert LakeSnapshot.of(lake.memory) == before

    @pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
    @pytest.mark.parametrize("location", VIOLATION_LOCATIONS_REJECTED)
    def test_rejects_a_violation_that_is_not_strictly_inside_the_table(
        self, location: S3Location, dry_run: bool
    ) -> None:
        lake = lake_for(ReconcileAction.REPORT_VIOLATION, dry_run)
        before = LakeSnapshot.of(lake.memory)

        with pytest.raises(ReconcileInputError):
            lake.apply_partition(violation_event(location=location.uri))

        assert LakeSnapshot.of(lake.memory) == before

    @pytest.mark.parametrize("location", VIOLATION_LOCATIONS_ACCEPTED)
    def test_reports_a_violation_strictly_inside_the_table(
        self, location: S3Location
    ) -> None:
        lake = populated_lake()
        before = LakeSnapshot.of(lake.memory)

        response = lake.apply_partition(violation_event(location=location.uri))

        assert response["outcome"] == "reported"
        assert LakeSnapshot.of(lake.memory) != before

    def test_registers_the_directory_of_the_values_given_without_a_trailing_slash(
        self, lake: Harness
    ) -> None:
        location = REGION_DIRECTORY.uri.removesuffix("/")

        response = lake.apply_partition(item_event(location=location))

        assert response["outcome"] == "registered"

    def test_applies_every_item_of_a_plan_the_planner_wrote(self) -> None:
        lake = unregistered_lake()
        regions = ("eu", "us-east-1", "2026-01-01")
        for region in regions:
            put_inventory_object(lake.memory, region=region)

        items = lake.archived_items(lake.plan_table(table_event()))

        outcomes = {lake.apply_partition(item.to_dict())["outcome"] for item in items}
        assert {item.values for item in items} == {
            REGION_VALUES,
            *((region,) for region in regions),
        }
        assert outcomes == {"registered"}


class TestTableNameCase:
    @pytest.mark.parametrize(("database", "table"), CASE_VARIANTS)
    def test_plans_a_table_named_in_another_case_as_the_configured_one(
        self, lake: Harness, database: str, table: str
    ) -> None:
        expected = lake.plan_table(table_event())

        response = lake.plan_table(table_event(database=database, table=table))

        assert response == expected
        assert lake.archived_items(response) == (register_item(True),)

    @pytest.mark.parametrize(("database", "table"), CASE_VARIANTS)
    def test_applies_to_a_table_named_in_another_case_as_the_configured_one(
        self, lake: Harness, database: str, table: str
    ) -> None:
        response = lake.apply_partition(item_event(database=database, table=table))

        assert response["outcome"] == "registered"
        assert LakeSnapshot.of(lake.memory).partitions != ()


class TestInvocationOnRejection:
    @pytest.mark.parametrize(("call", "event"), REJECTED_EVENTS)
    def test_starts_the_invocation_once_for_an_event_it_rejects(
        self,
        harness: Harness,
        monkeypatch: pytest.MonkeyPatch,
        call: HandlerCall,
        event: Mapping[str, object],
    ) -> None:
        spy = InvocationSpy(harness.runtime)
        monkeypatch.setattr(harness.runtime, "start_invocation", spy)

        with pytest.raises(ReconcileInputError):
            call(harness, event)

        assert spy.calls == 1


class TestFailurePropagation:
    def test_lets_an_unexpected_repair_error_through_unwrapped(
        self,
        lake: Harness,
        monkeypatch: pytest.MonkeyPatch,
        reconcile_log: ReconcileLog,
    ) -> None:
        failure = ConnectionError("catalog offline")
        monkeypatch.setattr(PartitionRepair, "apply", raising(failure))

        with pytest.raises(ConnectionError) as raised:
            lake.apply_partition(item_event())

        assert raised.value is failure
        assert reconcile_log.records(ITEM_APPLIED_MESSAGE) == []

    def test_raises_a_publish_failure_that_names_the_events_to_retry(self) -> None:
        harness, _ = lake_behind_flaky_bus()

        with pytest.raises(RepairPublishFailed) as raised:
            harness.apply_partition(register_item(True).to_dict())

        assert type(raised.value) is RepairPublishFailed
        assert raised.value.failed_ids

    def test_completes_the_item_when_the_workflow_retries_after_a_publish_failure(
        self,
    ) -> None:
        harness, bus = lake_behind_flaky_bus()
        with pytest.raises(RepairPublishFailed):
            harness.apply_partition(register_item(True).to_dict())

        response = harness.apply_partition(register_item(True).to_dict())

        assert response["outcome"] == "registered"
        assert bus.published != ()

    def test_writes_no_plan_when_the_planner_fails_midway(
        self,
        harness: Harness,
        monkeypatch: pytest.MonkeyPatch,
        reconcile_log: ReconcileLog,
    ) -> None:
        monkeypatch.setattr(ReconcilePlanner, "plan", failing_after_one_item)

        with pytest.raises(ConnectionError, match="object store offline"):
            harness.plan_table(table_event())

        planned = ObjectKey(BUCKET, ARCHIVE.key_for(plan_name()))
        with pytest.raises(ArchivedObjectNotFound):
            harness.memory.archive.get(planned.uri)
        assert reconcile_log.records(PLAN_WRITTEN_MESSAGE) == []

    def test_lets_an_unavailable_archive_through_without_logging_a_plan(
        self,
        harness: Harness,
        monkeypatch: pytest.MonkeyPatch,
        reconcile_log: ReconcileLog,
    ) -> None:
        failure = ArchiveUnavailable("s3://example-lake/crawlio-archive/")
        monkeypatch.setattr(harness.memory.archive, "put", raising(failure))

        with pytest.raises(ArchiveUnavailable) as raised:
            harness.plan_table(table_event())

        assert raised.value is failure
        assert reconcile_log.records(PLAN_WRITTEN_MESSAGE) == []
