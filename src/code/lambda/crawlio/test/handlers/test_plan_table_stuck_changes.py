import json
import logging
from collections.abc import Iterator, Mapping
from datetime import timedelta

import pytest
from crawlio.adapters.memory.archive import InMemoryArchive
from crawlio.adapters.memory.state_store import InMemoryStateStore
from crawlio.adapters.system.embedded_metrics import (
    METRICS_LOGGER_NAME,
    EmbeddedMetrics,
)
from crawlio.application.metrics import METRIC_NAMESPACE, MetricName, MetricUnit
from crawlio.config.document import CrawlioConfig
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.handlers.memory_runtime import DEFAULT_ARCHIVE_LOCATION
from crawlio.handlers.reconcile import (
    PlanResponse,
    ReconcileHandlers,
    ReconcileInputError,
    ScopeName,
)
from crawlio.ports.errors import OperatorActionRequired, TransientError

from .lambda_fixtures import FakeLambdaContext
from .runtime_fixtures import (
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    INVENTORY_SCHEMA,
    NOW,
    OTHER_DATABASE,
    RATES,
    SHADOW_REF,
    config_document,
    inventory_config,
    inventory_key,
    new_memory_ports,
    parse_config,
    put_inventory_object,
    table_entry,
)

INJECTED_LOGGER_NAME = "example.metrics"
STUCK_CHANGES_KEY = MetricName.STUCK_CHANGES.value
REQUEST_ID = "request-1"
OTHER_REQUEST_ID = "request-2"
PLAN_STAMP = "20261028T153000Z"
ARCHIVE = DEFAULT_ARCHIVE_LOCATION
PLAN_KEY = ARCHIVE.key_for(
    f"reconcile/{DATABASE}/{INVENTORY}/{PLAN_STAMP}-{REQUEST_ID}.json"
)
NOW_MILLISECONDS = 1_793_201_400_000
HOUR_AND_ONE_MINUTE_LATER_MILLISECONDS = 1_793_205_060_000
ONE_HOUR = timedelta(hours=1)
ONE_SECOND = timedelta(seconds=1)
RATES_REF = TableRef(DATABASE, RATES)
SAMPLE_OBJECT = ObjectVersion(inventory_key(), 1_024, "example-etag")
SCOPES = [ScopeName.RECENT.value, ScopeName.ALL.value]
DRY_RUN_COMBINATIONS = [
    pytest.param(False, True, id="applying"),
    pytest.param(False, False, id="apply-not-asked"),
    pytest.param(True, True, id="apply-asked-on-a-dry-running-runtime"),
    pytest.param(True, False, id="dry-running-without-apply"),
]
QUERY_FAILURES = [
    pytest.param(
        TransientError("dynamodb:Query", "ThrottlingException"), id="transient"
    ),
    pytest.param(
        OperatorActionRequired("dynamodb:Query", "AccessDeniedException"),
        id="operator-action",
    ),
]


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


REJECTED_REQUESTS = [
    pytest.param(without(table_event(), "database"), REQUEST_ID, id="no-database"),
    pytest.param(without(table_event(), "table"), REQUEST_ID, id="no-table"),
    pytest.param(table_event(database="   "), REQUEST_ID, id="blank-database"),
    pytest.param(table_event(apply="true"), REQUEST_ID, id="apply-as-text"),
    pytest.param(table_event(scope="everything"), REQUEST_ID, id="unknown-scope"),
    pytest.param(table_event(table="missing"), REQUEST_ID, id="unknown-table"),
    pytest.param(
        table_event(database=OTHER_DATABASE), REQUEST_ID, id="table-of-another-database"
    ),
    pytest.param(table_event(), "unsafe/request-id", id="unsafe-request-id"),
    pytest.param(json.loads("[]"), REQUEST_ID, id="event-that-is-not-an-object"),
]


def directive_at(timestamp: int) -> dict[str, object]:
    return {
        "Timestamp": timestamp,
        "CloudWatchMetrics": [
            {
                "Namespace": METRIC_NAMESPACE,
                "Dimensions": [[]],
                "Metrics": [
                    {"Name": MetricName.STUCK_CHANGES, "Unit": MetricUnit.COUNT}
                ],
            }
        ],
    }


def wire_form(value: object) -> object:
    return json.loads(json.dumps(value))


def change_aged(
    change_id: str,
    age: timedelta,
    table: TableRef = INVENTORY_REF,
    status: ChangeStatus = ChangeStatus.APPLYING,
) -> ChangeRecord:
    return ChangeRecord(
        id=change_id,
        table=table,
        status=status,
        changes=(),
        observed_fingerprint=INVENTORY_SCHEMA.fingerprint(),
        sample_object=SAMPLE_OBJECT,
        previous_snapshot=None,
        created_at=NOW - age,
    )


def two_table_config() -> CrawlioConfig:
    return parse_config(
        config_document(tables=[table_entry(INVENTORY), table_entry(RATES)])
    )


class RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MetricsLog:
    def __init__(self) -> None:
        self._handler = RecordingHandler()
        self.logger = logging.Logger(INJECTED_LOGGER_NAME, logging.INFO)
        self.logger.addHandler(self._handler)

    @property
    def records(self) -> list[logging.LogRecord]:
        return self._handler.records

    @property
    def counts(self) -> list[object]:
        return [vars(record)[STUCK_CHANGES_KEY] for record in self.records]

    @property
    def directives(self) -> list[object]:
        return [wire_form(vars(record)["_aws"]) for record in self.records]


class QueryRecordingStateStore(InMemoryStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.queries: list[tuple[TableRef, ChangeStatus | None]] = []

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        self.queries.append((ref, status))

        return super().changes(ref, status)


class FailingStateStore(QueryRecordingStateStore):
    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self._failure = failure

    def changes(
        self, ref: TableRef, status: ChangeStatus | None = None
    ) -> Iterator[ChangeRecord]:
        self.queries.append((ref, status))
        raise self._failure


class RecordingArchive(InMemoryArchive):
    def __init__(self) -> None:
        super().__init__(ARCHIVE)
        self.names: list[str] = []

    def put(self, name: str, payload: bytes) -> str:
        uri = super().put(name, payload)
        self.names.append(name)

        return uri


class FailingArchive(RecordingArchive):
    def put(self, name: str, payload: bytes) -> str:
        raise TransientError("s3:PutObject", "SlowDown")


class PlanTableRig:
    def __init__(
        self,
        config: CrawlioConfig | None = None,
        dry_run: bool = False,
        state: QueryRecordingStateStore | None = None,
        archive: RecordingArchive | None = None,
    ) -> None:
        self.memory = new_memory_ports()
        self.state = state if state is not None else QueryRecordingStateStore()
        self.archive = archive if archive is not None else RecordingArchive()
        self.memory.state = self.state
        self.memory.archive = self.archive
        self.log = MetricsLog()
        runtime = self.memory.runtime(
            config if config is not None else inventory_config(), dry_run
        )
        metrics = EmbeddedMetrics(self.log.logger, self.memory.clock)
        self.handlers = ReconcileHandlers(runtime, metrics=metrics)

    def plan_table(
        self, event: Mapping[str, object] | None = None, request_id: str = REQUEST_ID
    ) -> PlanResponse:
        return self.handlers.plan_table(
            table_event() if event is None else event,
            FakeLambdaContext(aws_request_id=request_id),
        )

    def seed_change(
        self,
        change_id: str,
        age: timedelta,
        table: TableRef = INVENTORY_REF,
        status: ChangeStatus = ChangeStatus.APPLYING,
    ) -> None:
        self.state.record_change(change_aged(change_id, age, table, status))


class TestCountingStuckChanges:
    def test_records_zero_when_no_change_is_stuck(self) -> None:
        rig = PlanTableRig()

        rig.plan_table()

        assert rig.log.counts == [0]

    def test_records_the_applying_changes_older_than_an_hour(self) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck-newer", ONE_HOUR + ONE_SECOND)
        rig.seed_change("stuck-older", timedelta(days=2))
        rig.seed_change("exactly-an-hour", ONE_HOUR)
        rig.seed_change("fresh", timedelta(minutes=10))
        rig.seed_change("applied", timedelta(days=3), status=ChangeStatus.APPLIED)
        rig.seed_change("proposed", timedelta(days=3), status=ChangeStatus.PROPOSED)
        rig.seed_change("superseded", timedelta(days=3), status=ChangeStatus.SUPERSEDED)

        rig.plan_table()

        assert rig.log.counts == [2]

    def test_records_only_the_changes_of_the_planned_table(self) -> None:
        rig = PlanTableRig(two_table_config())
        rig.seed_change("inventory-change", timedelta(hours=2))
        rig.seed_change("rates-change", timedelta(hours=2), RATES_REF)
        rig.seed_change("rates-other-change", timedelta(hours=3), RATES_REF)
        rig.seed_change("shadow-change", timedelta(hours=2), SHADOW_REF)

        rig.plan_table()

        assert rig.log.counts == [1]

    def test_records_the_changes_of_the_table_whatever_the_case_of_the_request(
        self,
    ) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck", timedelta(hours=2))

        rig.plan_table(table_event(database=DATABASE.upper(), table=INVENTORY.title()))

        assert rig.log.counts == [1]

    def test_asks_the_state_store_once_for_the_applying_changes_of_the_table(
        self,
    ) -> None:
        rig = PlanTableRig()

        rig.plan_table()

        assert rig.state.queries == [(INVENTORY_REF, ChangeStatus.APPLYING)]

    def test_counts_the_age_by_the_clock_of_the_runtime(self) -> None:
        rig = PlanTableRig()
        rig.seed_change("ageing", timedelta(0))

        rig.plan_table(request_id=REQUEST_ID)
        rig.memory.clock.advance(ONE_HOUR + timedelta(minutes=1))
        rig.plan_table(request_id=OTHER_REQUEST_ID)

        assert rig.log.counts == [0, 1]


class TestRecordingTheMetric:
    def test_records_one_metric_without_dimensions_stamped_by_the_runtime_clock(
        self,
    ) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck", timedelta(hours=2))

        rig.plan_table()

        assert rig.log.directives == [wire_form(directive_at(NOW_MILLISECONDS))]
        assert rig.log.counts == [1]

    def test_names_the_record_after_the_metric(self) -> None:
        rig = PlanTableRig()

        rig.plan_table()

        [record] = rig.log.records
        assert record.getMessage() == MetricName.STUCK_CHANGES.value
        assert record.levelno == logging.INFO

    def test_stamps_each_record_with_the_clock_at_that_call(self) -> None:
        rig = PlanTableRig()

        rig.plan_table(request_id=REQUEST_ID)
        rig.memory.clock.advance(ONE_HOUR + timedelta(minutes=1))
        rig.plan_table(request_id=OTHER_REQUEST_ID)

        assert rig.log.directives == [
            wire_form(directive_at(NOW_MILLISECONDS)),
            wire_form(directive_at(HOUR_AND_ONE_MINUTE_LATER_MILLISECONDS)),
        ]

    @pytest.mark.parametrize("scope", SCOPES)
    def test_records_once_for_every_scope(self, scope: str) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck", timedelta(hours=2))

        rig.plan_table(table_event(scope=scope))

        assert rig.log.counts == [1]

    @pytest.mark.parametrize(("dry_run", "apply"), DRY_RUN_COMBINATIONS)
    def test_records_for_a_dry_run_as_it_does_for_an_applied_plan(
        self, dry_run: bool, apply: bool
    ) -> None:
        rig = PlanTableRig(dry_run=dry_run)
        rig.seed_change("stuck", timedelta(hours=2))

        rig.plan_table(table_event(apply=apply))

        assert rig.log.counts == [1]

    def test_records_once_more_for_every_call(self) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck", timedelta(hours=2))

        rig.plan_table(request_id=REQUEST_ID)
        rig.plan_table(request_id=OTHER_REQUEST_ID)

        assert rig.log.counts == [1, 1]

    def test_records_before_the_plan_is_archived(self) -> None:
        rig = PlanTableRig(archive=FailingArchive())
        rig.seed_change("stuck", timedelta(hours=2))

        with pytest.raises(TransientError):
            rig.plan_table()

        assert rig.log.counts == [1]


class TestAnsweringThePlan:
    def test_answers_the_bucket_key_and_item_count_of_the_archived_plan(self) -> None:
        rig = PlanTableRig()
        put_inventory_object(rig.memory)
        rig.seed_change("stuck", timedelta(hours=2))

        response = rig.plan_table()

        assert response == PlanResponse(
            bucket=ARCHIVE.bucket, key=PLAN_KEY, itemCount=1
        )
        assert rig.archive.names == [
            f"reconcile/{DATABASE}/{INVENTORY}/{PLAN_STAMP}-{REQUEST_ID}.json"
        ]


class TestRefusingARequest:
    @pytest.mark.parametrize(("event", "request_id"), REJECTED_REQUESTS)
    def test_asks_nothing_and_records_nothing_for_a_request_it_rejects(
        self, event: Mapping[str, object], request_id: str
    ) -> None:
        rig = PlanTableRig()
        rig.seed_change("stuck", timedelta(hours=2))

        with pytest.raises(ReconcileInputError):
            rig.plan_table(event, request_id)

        assert rig.state.queries == []
        assert rig.log.records == []
        assert rig.archive.names == []

    def test_keeps_the_message_of_the_error_for_a_table_that_is_not_configured(
        self,
    ) -> None:
        rig = PlanTableRig()

        with pytest.raises(ReconcileInputError, match=f"{DATABASE}.missing"):
            rig.plan_table(table_event(table="missing"))


class TestFailingToCountStuckChanges:
    @pytest.mark.parametrize("failure", QUERY_FAILURES)
    def test_raises_the_failure_of_the_state_store_as_it_is(
        self, failure: Exception
    ) -> None:
        rig = PlanTableRig(state=FailingStateStore(failure))

        with pytest.raises(type(failure)) as raised:
            rig.plan_table()

        assert raised.value is failure

    @pytest.mark.parametrize("failure", QUERY_FAILURES)
    def test_archives_no_plan_and_records_no_metric(self, failure: Exception) -> None:
        rig = PlanTableRig(state=FailingStateStore(failure))
        put_inventory_object(rig.memory)

        with pytest.raises(type(failure)):
            rig.plan_table()

        assert rig.archive.names == []
        assert rig.log.records == []


class TestDefaultMetricsLogger:
    def test_logs_on_the_metrics_logger_with_the_clock_of_the_runtime(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=METRICS_LOGGER_NAME)
        memory = new_memory_ports()
        memory.state.record_change(change_aged("stuck", timedelta(hours=2)))
        handlers = ReconcileHandlers(memory.runtime(inventory_config()))

        handlers.plan_table(table_event(), FakeLambdaContext())

        [record] = [
            record for record in caplog.records if record.name == METRICS_LOGGER_NAME
        ]
        assert record.getMessage() == MetricName.STUCK_CHANGES.value
        assert vars(record)[STUCK_CHANGES_KEY] == 1
        assert wire_form(vars(record)["_aws"]) == wire_form(
            directive_at(NOW_MILLISECONDS)
        )
