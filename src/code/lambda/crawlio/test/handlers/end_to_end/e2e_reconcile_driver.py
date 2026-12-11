import json
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import count

from crawlio.adapters.faults.crash_plan import SimulatedCrash
from crawlio.domain.layout import S3_SCHEME
from crawlio.handlers.plan_codec import ReconcilePlanCodec
from crawlio.handlers.reconcile import (
    ApplyResponse,
    ListedTable,
    PlanResponse,
    ReconcileHandlers,
    RunSummaryResponse,
)
from crawlio.ports.archive import Archive
from crawlio.ports.clock import Clock
from crawlio.ports.errors import TransientError

from ..lambda_fixtures import FakeLambdaContext

ACCOUNT_AND_REGION = "us-east-1:123456789012"
MAX_TRANSIENT_RETRIES = 6
MAP_FAILURE_ERROR = "States.ExceedToleratedFailureThreshold"
MAP_FAILURE_CAUSE = "Failed items exceeded the tolerated threshold"
UNKNOWN_LAMBDA_ERROR = "Lambda.Unknown"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
HandlersFactory = Callable[[], ReconcileHandlers]


@dataclass(frozen=True, slots=True)
class ItemRun:
    event: Mapping[str, object]
    attempts: int
    response: ApplyResponse | None = None
    error: str | None = None
    cause: str | None = None

    @property
    def failed(self) -> bool:
        return self.response is None

    @property
    def outcome(self) -> str | None:
        return None if self.response is None else self.response["outcome"]

    @property
    def action(self) -> str | None:
        return None if self.response is None else self.response["action"]

    @property
    def values(self) -> tuple[str, ...]:
        values = self.event["values"]
        assert isinstance(values, list)

        return tuple(str(value) for value in values)


@dataclass(frozen=True, slots=True)
class TableRun:
    table: ListedTable
    execution_arn: str
    started_at: str
    plan: PlanResponse
    items: tuple[ItemRun, ...]
    summary: RunSummaryResponse

    @property
    def outcomes(self) -> Counter[str]:
        return Counter(item.outcome for item in self.items if item.outcome)

    @property
    def failures(self) -> tuple[ItemRun, ...]:
        return tuple(item for item in self.items if item.failed)


@dataclass(frozen=True, slots=True)
class ReconcileRun:
    listed: tuple[ListedTable, ...]
    tables: tuple[TableRun, ...]

    @property
    def items(self) -> tuple[ItemRun, ...]:
        return tuple(item for table in self.tables for item in table.items)

    @property
    def outcomes(self) -> Counter[str]:
        return Counter(item.outcome for item in self.items if item.outcome)

    @property
    def summaries(self) -> tuple[RunSummaryResponse, ...]:
        return tuple(table.summary for table in self.tables)

    @property
    def execution_arns(self) -> tuple[str, ...]:
        return tuple(table.execution_arn for table in self.tables)

    def for_table(self, name: str) -> TableRun:
        [matching] = [run for run in self.tables if run.table["table"] == name]

        return matching


class ExecutionNumbers:
    def __init__(self) -> None:
        self._numbers = count(1)

    def next_number(self) -> int:
        return next(self._numbers)


def execution_arn_for(number: int) -> str:
    return f"arn:aws:states:{ACCOUNT_AND_REGION}:execution:reconcile-table:run-{number}"


def map_run_arn_for(number: int) -> str:
    return (
        f"arn:aws:states:{ACCOUNT_AND_REGION}:mapRun:"
        f"reconcile-table/run-{number}:map-{number}"
    )


def instant_of(clock: Clock) -> str:
    stamp = clock.now().isoformat(timespec="milliseconds")

    return stamp.replace("+00:00", "Z")


def key_of(uri: str) -> str:
    return uri.removeprefix(S3_SCHEME).partition("/")[2]


def result_entry(number: int, index: int, item: ItemRun) -> dict[str, object]:
    base: dict[str, object] = {
        "ExecutionArn": f"{execution_arn_for(number)}:item-{index}",
        "Name": f"item-{index}",
    }
    if item.response is None:
        return {
            **base,
            "Status": FAILED,
            "Error": item.error,
            "Cause": item.cause,
        }
    output = {
        "ExecutedVersion": "$LATEST",
        "Payload": item.response,
        "StatusCode": 200,
    }

    return {**base, "Status": SUCCEEDED, "Output": json.dumps(output)}


class MapResultWriter:
    def __init__(self, archive: Archive, bucket: str, number: int) -> None:
        self._archive = archive
        self._bucket = bucket
        self._number = number
        self._prefix = f"reconcile/results/run-{number}/"

    def write(self, items: Sequence[ItemRun]) -> dict[str, object]:
        listings = {
            status: [self._result_file(status, entries)]
            for status in (SUCCEEDED, FAILED)
            if (entries := self._entries(items, status))
        }
        manifest = self._archive.put(
            f"{self._prefix}manifest.json", self._manifest(listings)
        )

        return {
            "MapRunArn": map_run_arn_for(self._number),
            "ResultWriterDetails": {"Bucket": self._bucket, "Key": key_of(manifest)},
        }

    def _entries(self, items: Sequence[ItemRun], status: str) -> list[object]:
        return [
            result_entry(self._number, index, item)
            for index, item in enumerate(items)
            if (FAILED if item.failed else SUCCEEDED) == status
        ]

    def _result_file(self, status: str, entries: list[object]) -> dict[str, object]:
        payload = json.dumps(entries).encode()
        uri = self._archive.put(f"{self._prefix}{status}_0.json", payload)

        return {"Key": key_of(uri), "Size": len(payload)}

    def _manifest(self, listings: Mapping[str, object]) -> bytes:
        document = {
            "DestinationBucket": self._bucket,
            "MapRunArn": map_run_arn_for(self._number),
            "ResultFiles": dict(listings),
        }

        return json.dumps(document).encode()


def map_failure_result() -> dict[str, object]:
    return {"Error": MAP_FAILURE_ERROR, "Cause": MAP_FAILURE_CAUSE}


def exceeds_tolerance(items: Sequence[ItemRun], tolerated_percentage: int) -> bool:
    failed = sum(item.failed for item in items)

    return failed * 100 > tolerated_percentage * len(items)


def failed_item(
    event: Mapping[str, object], attempts: int, error: BaseException
) -> ItemRun:
    name = (
        UNKNOWN_LAMBDA_ERROR
        if isinstance(error, SimulatedCrash)
        else type(error).__name__
    )

    return ItemRun(event, attempts, error=name, cause=str(error))


class ReconcileDriver:
    def __init__(
        self,
        handlers: HandlersFactory,
        archive: Archive,
        clock: Clock,
        executions: ExecutionNumbers,
        tolerated_failure_percentage: int = 0,
    ) -> None:
        self._handlers = handlers
        self._archive = archive
        self._clock = clock
        self._executions = executions
        self._tolerated_percentage = tolerated_failure_percentage

    def run(
        self, *, apply: bool, scope: str, tables: Collection[str] | None = None
    ) -> ReconcileRun:
        listing = self._handlers().list_tables({"apply": apply, "scope": scope})
        listed = tuple(
            table
            for table in listing["tables"]
            if tables is None or table["table"] in tables
        )

        return ReconcileRun(listed, tuple(self._run_table(table) for table in listed))

    def _run_table(self, table: ListedTable) -> TableRun:
        number = self._executions.next_number()
        started_at = instant_of(self._clock)
        plan = self._plan(table, number)
        items = tuple(self._apply_all(plan, number))
        result = self._result_of(plan, items, number)
        summary = self._summarize(table, number, started_at, result)

        return TableRun(
            table, execution_arn_for(number), started_at, plan, items, summary
        )

    def _plan(self, table: ListedTable, number: int) -> PlanResponse:
        context = FakeLambdaContext(aws_request_id=f"plan-{number}")

        return self._handlers().plan_table(dict(table), context)

    def _apply_all(self, plan: PlanResponse, number: int) -> list[ItemRun]:
        payload = self._archive.get(f"{S3_SCHEME}{plan['bucket']}/{plan['key']}")

        return [
            self._apply(item.to_dict(), f"apply-{number}-{index}")
            for index, item in enumerate(ReconcilePlanCodec().decode(payload))
        ]

    def _apply(self, event: Mapping[str, object], request_id: str) -> ItemRun:
        context = FakeLambdaContext(aws_request_id=request_id)
        attempt = 1
        while True:
            try:
                response = self._handlers().apply_partition(event, context)
            except TransientError as error:
                if attempt > MAX_TRANSIENT_RETRIES:
                    return failed_item(event, attempt, error)
                attempt += 1
            except (Exception, SimulatedCrash) as error:
                return failed_item(event, attempt, error)
            else:
                return ItemRun(event, attempt, response)

    def _result_of(
        self, plan: PlanResponse, items: Sequence[ItemRun], number: int
    ) -> dict[str, object]:
        if exceeds_tolerance(items, self._tolerated_percentage):
            return map_failure_result()

        return MapResultWriter(self._archive, plan["bucket"], number).write(items)

    def _summarize(
        self, table: ListedTable, number: int, started_at: str, result: object
    ) -> RunSummaryResponse:
        return self._handlers().summarize_run(
            {
                **table,
                "executionArn": execution_arn_for(number),
                "startedAt": started_at,
                "result": result,
            }
        )
