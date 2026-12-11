import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from typing import NotRequired, Protocol, TypedDict

from crawlio.adapters.system.embedded_metrics import (
    METRICS_LOGGER_NAME,
    EmbeddedMetrics,
)
from crawlio.application.metrics import MetricName
from crawlio.application.partition_contents import PartitionContents
from crawlio.application.partition_repair import RepairOutcome
from crawlio.application.reconcile import ReconcileScope
from crawlio.application.stuck_changes import StuckChanges
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import IdentityError, TableRef
from crawlio.domain.layout import S3_SCHEME, LayoutMismatch, S3Location
from crawlio.domain.reconcile_plan import ReconcileAction, ReconcileItem
from crawlio.domain.state import RunKind, RunRecord, RunSummary
from crawlio.handlers.bounded_error import BoundedMessageError, BoundedText
from crawlio.handlers.lambda_runtime import LAMBDA_RUNTIME, LambdaContext
from crawlio.handlers.plan_codec import PlanCodecError, ReconcilePlanCodec
from crawlio.handlers.run_summary import MapRunResults, MapRunTally, RunStatus
from crawlio.handlers.runtime import CrawlioRuntime

__all__ = [
    "ApplyResponse",
    "ListedTable",
    "PlanResponse",
    "ReconcileContext",
    "ReconcileHandlers",
    "ReconcileInputError",
    "RunSummaryResponse",
    "ScopeName",
    "TablesResponse",
    "apply_partition",
    "list_tables",
    "plan_table",
    "summarize_run",
]

DATABASE_FIELD = "database"
TABLE_FIELD = "table"
APPLY_FIELD = "apply"
SCOPE_FIELD = "scope"
EXECUTION_ARN_FIELD = "executionArn"
STARTED_AT_FIELD = "startedAt"
RESULT_FIELD = "result"
RESULT_WRITER_DETAILS_FIELD = "ResultWriterDetails"
BUCKET_FIELD = "Bucket"
KEY_FIELD = "Key"
ERROR_FIELD = "Error"
CAUSE_FIELD = "Cause"
LOG_NAME_OF_RESPONSE_FIELD = {"executionArn": "execution_arn", "dryRun": "dry_run"}
PLAN_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
PLAN_WRITTEN_MESSAGE = "reconcile plan written"
ITEM_APPLIED_MESSAGE = "reconcile item applied"
RUN_SUMMARIZED_MESSAGE = "reconcile run summarized"
MAXIMUM_REQUEST_ID_LENGTH = 128
REQUEST_ID_CHARACTERS = re.compile(r"[A-Za-z0-9-]+")
RFC_3339_INSTANT = re.compile(
    r"(?P<year>[0-9]{4})-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})"
    r"T(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2})"
    r"(?:\.(?P<fraction>[0-9]+))?"
    r"(?:Z|(?P<sign>[+-])(?P<offset_hours>[01][0-9]|2[0-3])"
    r":(?P<offset_minutes>[0-5][0-9]))"
)
MICROSECOND_DIGITS = 6

LOGGER = logging.getLogger(__name__)


class ReconcileInputError(BoundedMessageError):
    pass


@dataclass(frozen=True, slots=True)
class _Rfc3339Instant:
    text: str

    def in_utc(self) -> datetime | None:
        matched = RFC_3339_INSTANT.fullmatch(self.text)
        if matched is None:
            return None
        try:
            return self._moment(matched).astimezone(UTC)
        except ValueError, OverflowError:
            return None

    @classmethod
    def _moment(cls, matched: re.Match[str]) -> datetime:
        fraction = (matched["fraction"] or "")[:MICROSECOND_DIGITS]

        return datetime(
            int(matched["year"]),
            int(matched["month"]),
            int(matched["day"]),
            int(matched["hour"]),
            int(matched["minute"]),
            int(matched["second"]),
            int(fraction.ljust(MICROSECOND_DIGITS, "0")),
            tzinfo=cls._offset(matched),
        )

    @staticmethod
    def _offset(matched: re.Match[str]) -> timezone:
        sign = matched["sign"]
        if sign is None:
            return UTC
        magnitude = timedelta(
            hours=int(matched["offset_hours"]), minutes=int(matched["offset_minutes"])
        )

        return timezone(-magnitude if sign == "-" else magnitude)


@dataclass(frozen=True, slots=True)
class _FailureText:
    raw: str

    @property
    def shortened(self) -> str:
        return BoundedText(self.raw).shortened

    @property
    def recorded(self) -> str | None:
        return self.shortened if self.raw.strip() else None


class ReconcileContext(Protocol):
    aws_request_id: str


class ScopeName(StrEnum):
    RECENT = "recent"
    ALL = "all"


class ListedTable(TypedDict):
    database: str
    table: str
    apply: bool
    scope: str


class TablesResponse(TypedDict):
    tables: list[ListedTable]


class PlanResponse(TypedDict):
    bucket: str
    key: str
    itemCount: int


class ApplyResponse(TypedDict):
    action: str
    outcome: str
    dryRun: bool


class RunSummaryResponse(TypedDict):
    database: str
    table: str
    apply: bool
    scope: str
    executionArn: str
    dryRun: bool
    status: str
    succeeded: int
    failed: int
    outcomes: dict[str, int]
    error: NotRequired[str]
    cause: NotRequired[str]


class _EventReader:
    def __init__(self, event: object) -> None:
        if not isinstance(event, Mapping):
            raise ReconcileInputError(
                f"event must be a JSON object, got {type(event).__name__}"
            )
        self._event: Mapping[str, object] = event

    @property
    def fields(self) -> Mapping[str, object]:
        return self._event

    def text(self, field: str) -> str:
        value = self._required(field)
        if not isinstance(value, str) or not value.strip():
            raise ReconcileInputError(
                f"{field!r} must be a non-blank string, got {value!r}"
            )

        return value

    def instant(self, field: str) -> datetime:
        value = self._required(field)
        instant = _Rfc3339Instant(value).in_utc() if isinstance(value, str) else None
        if instant is None:
            raise ReconcileInputError(
                f"{field!r} must be an RFC 3339 timestamp such as "
                f"2026-10-28T15:21:07.250Z, got {value!r}"
            )

        return instant

    def flag(self, field: str) -> bool:
        value = self._required(field)
        if not isinstance(value, bool):
            raise ReconcileInputError(f"{field!r} must be true or false, got {value!r}")

        return value

    def section(self, field: str) -> _EventReader:
        value = self._required(field)
        if not isinstance(value, Mapping):
            raise ReconcileInputError(
                f"{field!r} must be a JSON object, got {type(value).__name__}"
            )

        return _EventReader(value)

    def scope(self) -> ScopeName:
        value = self._required(SCOPE_FIELD)
        named = next((scope for scope in ScopeName if scope == value), None)
        if named is None:
            choices = ", ".join(scope.value for scope in ScopeName)
            raise ReconcileInputError(
                f"{SCOPE_FIELD!r} must be one of {choices}, got {value!r}"
            )

        return named

    def _required(self, field: str) -> object:
        if field not in self._event:
            raise ReconcileInputError(f"{field!r} is required")

        return self._event[field]


@dataclass(frozen=True, slots=True)
class _PlanRequest:
    database: str
    table: str
    apply: bool
    scope: ScopeName

    @classmethod
    def read(cls, reader: _EventReader) -> _PlanRequest:
        return cls(
            reader.text(DATABASE_FIELD),
            reader.text(TABLE_FIELD),
            reader.flag(APPLY_FIELD),
            reader.scope(),
        )


@dataclass(frozen=True, slots=True)
class _MapFailure:
    error: _FailureText
    cause: _FailureText

    @classmethod
    def read(cls, error: str, result: _EventReader) -> _MapFailure:
        cause = result.fields.get(CAUSE_FIELD)

        text = cause if isinstance(cause, str) else ""

        return cls(_FailureText(error), _FailureText(text))

    def summarize(self, _results: MapRunResults) -> _RunSummary:
        return _RunSummary(RunStatus.MAP_FAILED, MapRunTally(0, 0, {}), self)


@dataclass(frozen=True, slots=True)
class _RunSummary:
    status: RunStatus
    tally: MapRunTally
    failure: _MapFailure | None = None

    def recorded(self, scope: ScopeName, applied: bool) -> RunSummary:
        summary = RunSummary(
            scope=scope.value,
            applied=applied,
            status=self.status.value,
            succeeded=self.tally.succeeded,
            failed=self.tally.failed,
            outcomes=self.tally.outcomes,
        )
        if self.failure is None:
            return summary

        return replace(
            summary,
            error=self.failure.error.recorded,
            cause=self.failure.cause.recorded,
        )


@dataclass(frozen=True, slots=True)
class _ResultsManifest:
    bucket: str
    key: str

    @classmethod
    def read(cls, details: _EventReader) -> _ResultsManifest:
        return cls(details.text(BUCKET_FIELD), details.text(KEY_FIELD))

    def summarize(self, results: MapRunResults) -> _RunSummary:
        tally = results.tally(self.bucket, self.key)
        status = RunStatus.ITEMS_FAILED if tally.failed else RunStatus.SUCCEEDED

        return _RunSummary(status, tally)


@dataclass(frozen=True, slots=True)
class _SummaryRequest:
    table: TableRef
    apply: bool
    scope: ScopeName
    execution_arn: str
    started_at: datetime
    result: _ResultsManifest | _MapFailure

    @classmethod
    def read(cls, reader: _EventReader) -> _SummaryRequest:
        return cls(
            cls._read_table(reader),
            reader.flag(APPLY_FIELD),
            reader.scope(),
            reader.text(EXECUTION_ARN_FIELD),
            reader.instant(STARTED_AT_FIELD),
            cls._read_result(reader.section(RESULT_FIELD)),
        )

    def run_record(
        self, summary: _RunSummary, applied: bool, now: datetime
    ) -> RunRecord:
        return RunRecord(
            run_id=self.execution_arn,
            kind=RunKind.RECONCILE,
            table=self.table,
            started_at=self.started_at,
            finished_at=max(now, self.started_at),
            summary=summary.recorded(self.scope, applied),
        )

    @staticmethod
    def _read_table(reader: _EventReader) -> TableRef:
        database = reader.text(DATABASE_FIELD)
        table = reader.text(TABLE_FIELD)
        try:
            return TableRef(database, table)
        except IdentityError as error:
            raise ReconcileInputError(
                f"{DATABASE_FIELD!r} and {TABLE_FIELD!r} must name a table: {error}"
            ) from error

    @staticmethod
    def _read_result(result: _EventReader) -> _ResultsManifest | _MapFailure:
        if RESULT_WRITER_DETAILS_FIELD in result.fields:
            return _ResultsManifest.read(result.section(RESULT_WRITER_DETAILS_FIELD))
        error = result.fields.get(ERROR_FIELD)
        if isinstance(error, str):
            return _MapFailure.read(error, result)
        raise ReconcileInputError(
            f"{RESULT_FIELD!r} must hold {RESULT_WRITER_DETAILS_FIELD!r} or a text "
            f"{ERROR_FIELD!r}, got the keys {sorted(result.fields)}"
        )


@dataclass(frozen=True, slots=True)
class _RequestId:
    text: str

    def __post_init__(self) -> None:
        if not self._is_safe_in_a_file_name():
            raise ReconcileInputError(
                f"aws_request_id must be 1 to {MAXIMUM_REQUEST_ID_LENGTH} letters, "
                f"digits or hyphens, got {self.text!r}"
            )

    def _is_safe_in_a_file_name(self) -> bool:
        return (
            len(self.text) <= MAXIMUM_REQUEST_ID_LENGTH
            and REQUEST_ID_CHARACTERS.fullmatch(self.text) is not None
        )


@dataclass(frozen=True, slots=True)
class _ItemFit:
    contract: TableContract
    item: ReconcileItem

    def require(self) -> None:
        if self.item.action is ReconcileAction.REPORT_VIOLATION:
            self._require_inside_the_table()
        else:
            self._require_the_directory_of_the_values()

    def _require_inside_the_table(self) -> None:
        table, location = self.contract.location, self.item.location
        if location != table and table.contains(location.bucket, location.prefix):
            return
        raise ReconcileInputError(
            f"'location' must lie inside {table.uri}, got {location.uri}"
        )

    def _require_the_directory_of_the_values(self) -> None:
        directory = self._directory_of_the_values()
        if self.item.location != directory:
            raise ReconcileInputError(
                f"'location' must be {directory.uri} for the values "
                f"{list(self.item.values)!r}, got {self.item.location.uri}"
            )

    def _directory_of_the_values(self) -> S3Location:
        try:
            return PartitionContents.directory_of(self.contract, self.item.values)
        except LayoutMismatch as error:
            raise ReconcileInputError(
                f"'values' do not fit the partition keys of "
                f"{self.contract.qualified_name}: {error}"
            ) from error


@dataclass(frozen=True, slots=True)
class _ArchivedPlan:
    uri: str
    item_count: int

    def response(self) -> PlanResponse:
        bucket, _, key = self.uri.removeprefix(S3_SCHEME).partition("/")

        return PlanResponse(bucket=bucket, key=key, itemCount=self.item_count)


class ReconcileHandlers:
    def __init__(
        self,
        runtime: CrawlioRuntime,
        codec: ReconcilePlanCodec | None = None,
        results: MapRunResults | None = None,
        metrics: EmbeddedMetrics | None = None,
    ) -> None:
        self._runtime = runtime
        self._codec = codec if codec is not None else ReconcilePlanCodec()
        self._results = (
            results if results is not None else MapRunResults(runtime.archive)
        )
        self._metrics = (
            metrics
            if metrics is not None
            else EmbeddedMetrics(logging.getLogger(METRICS_LOGGER_NAME), runtime.clock)
        )
        self._stuck_changes = StuckChanges(runtime.state, runtime.clock)

    def list_tables(self, event: Mapping[str, object]) -> TablesResponse:
        self._runtime.start_invocation()
        reader = _EventReader(event)
        apply, scope = reader.flag(APPLY_FIELD), reader.scope()

        return TablesResponse(
            tables=[
                ListedTable(
                    database=contract.database,
                    table=contract.name,
                    apply=apply,
                    scope=scope.value,
                )
                for contract in self._runtime.registry.contracts
            ]
        )

    def plan_table(
        self, event: Mapping[str, object], context: ReconcileContext
    ) -> PlanResponse:
        self._runtime.start_invocation()
        request = _PlanRequest.read(_EventReader(event))
        request_id = _RequestId(context.aws_request_id)
        contract = self._require_contract(request.database, request.table)
        self._record_stuck_changes(contract)
        apply = request.apply and not self._runtime.dry_run
        archived = self._archive_plan(contract, request.scope, apply, request_id)
        self._log_plan(contract, request.scope, apply, archived)

        return archived.response()

    def apply_partition(
        self, event: Mapping[str, object], context: ReconcileContext
    ) -> ApplyResponse:
        self._runtime.start_invocation()
        item = self._item_from(_EventReader(event))
        contract = self._require_contract(item.table.database, item.table.name)
        _ItemFit(contract, item).require()
        effective = replace(item, apply=item.apply and not self._runtime.dry_run)
        outcome = self._runtime.repair.apply(effective, context.aws_request_id)
        self._log_item(effective, outcome)

        return ApplyResponse(
            action=item.action.value,
            outcome=outcome.value,
            dryRun=not effective.apply,
        )

    def summarize_run(self, event: Mapping[str, object]) -> RunSummaryResponse:
        self._runtime.start_invocation()
        request = _SummaryRequest.read(_EventReader(event))
        summary = request.result.summarize(self._results)
        is_applied = request.apply and not self._runtime.dry_run
        self._record_run(request, summary, is_applied)
        response = self._summary_response(request, summary, is_applied)
        self._log_summary(response)

        return response

    def _item_from(self, reader: _EventReader) -> ReconcileItem:
        try:
            return self._codec.item_from(reader.fields)
        except PlanCodecError as error:
            raise ReconcileInputError(str(error)) from error

    def _require_contract(self, database: str, table: str) -> TableContract:
        contract = self._runtime.registry.contract(database.lower(), table.lower())
        if contract is None:
            raise ReconcileInputError(f"table {database}.{table} is not configured")

        return contract

    def _record_stuck_changes(self, contract: TableContract) -> None:
        table = TableRef(contract.database, contract.name)
        stuck = self._stuck_changes.of(table)
        self._metrics.record(MetricName.STUCK_CHANGES, len(stuck))

    def _archive_plan(
        self,
        contract: TableContract,
        scope: ScopeName,
        apply: bool,
        request_id: _RequestId,
    ) -> _ArchivedPlan:
        items = self._runtime.planner.plan(
            contract, self._scope_for(contract, scope), apply
        )
        plan = self._codec.encode(items)
        uri = self._runtime.archive.put(
            self._plan_name(contract, request_id), plan.payload
        )

        return _ArchivedPlan(uri, plan.item_count)

    @staticmethod
    def _scope_for(contract: TableContract, scope: ScopeName) -> ReconcileScope:
        if scope is ScopeName.ALL:
            return ReconcileScope.all()

        return ReconcileScope.recent(contract.reconcile_lookback)

    def _plan_name(self, contract: TableContract, request_id: _RequestId) -> str:
        stamp = self._runtime.clock.now().astimezone(UTC).strftime(PLAN_STAMP_FORMAT)

        return (
            f"reconcile/{contract.database}/{contract.name}/"
            f"{stamp}-{request_id.text}.json"
        )

    def _record_run(
        self, request: _SummaryRequest, summary: _RunSummary, is_applied: bool
    ) -> None:
        now = self._runtime.clock.now()
        self._runtime.state.record_run(request.run_record(summary, is_applied, now))

    def _summary_response(
        self, request: _SummaryRequest, summary: _RunSummary, is_applied: bool
    ) -> RunSummaryResponse:
        response = RunSummaryResponse(
            database=request.table.database,
            table=request.table.name,
            apply=request.apply,
            scope=request.scope.value,
            executionArn=request.execution_arn,
            dryRun=not is_applied,
            status=summary.status.value,
            succeeded=summary.tally.succeeded,
            failed=summary.tally.failed,
            outcomes=dict(summary.tally.outcomes),
        )
        if summary.failure is not None:
            response["error"] = summary.failure.error.shortened
            response["cause"] = summary.failure.cause.shortened

        return response

    @staticmethod
    def _log_summary(response: RunSummaryResponse) -> None:
        LOGGER.info(
            RUN_SUMMARIZED_MESSAGE,
            extra={
                LOG_NAME_OF_RESPONSE_FIELD.get(field, field): value
                for field, value in response.items()
            },
        )

    @staticmethod
    def _log_plan(
        contract: TableContract, scope: ScopeName, apply: bool, archived: _ArchivedPlan
    ) -> None:
        LOGGER.info(
            PLAN_WRITTEN_MESSAGE,
            extra={
                "database": contract.database,
                "table": contract.name,
                "scope": scope.value,
                "apply": apply,
                "item_count": archived.item_count,
                "uri": archived.uri,
            },
        )

    @staticmethod
    def _log_item(item: ReconcileItem, outcome: RepairOutcome) -> None:
        LOGGER.info(
            ITEM_APPLIED_MESSAGE,
            extra={
                "database": item.table.database,
                "table": item.table.name,
                "values": list(item.values),
                "action": item.action.value,
                "outcome": outcome.value,
                "dry_run": not item.apply,
            },
        )


def list_tables(event: Mapping[str, object], context: LambdaContext) -> TablesResponse:
    return ReconcileHandlers(LAMBDA_RUNTIME.begin(context)).list_tables(event)


def plan_table(event: Mapping[str, object], context: LambdaContext) -> PlanResponse:
    return ReconcileHandlers(LAMBDA_RUNTIME.begin(context)).plan_table(event, context)


def apply_partition(
    event: Mapping[str, object], context: LambdaContext
) -> ApplyResponse:
    return ReconcileHandlers(LAMBDA_RUNTIME.begin(context)).apply_partition(
        event, context
    )


def summarize_run(
    event: Mapping[str, object], context: LambdaContext
) -> RunSummaryResponse:
    return ReconcileHandlers(LAMBDA_RUNTIME.begin(context)).summarize_run(event)
