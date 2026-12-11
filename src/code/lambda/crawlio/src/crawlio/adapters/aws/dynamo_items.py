from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import MAX_PREC, Context, Decimal
from typing import TYPE_CHECKING, Protocol, cast

from boto3.dynamodb.types import Binary

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_dynamodb.type_defs import QueryInputTableQueryTypeDef

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MICROSECOND = timedelta(microseconds=1)
MICROSECOND_PLACES = 6
UNROUNDED_ARITHMETIC = Context(prec=MAX_PREC)


class _StoredBinary(Protocol):
    @property
    def value(self) -> bytes: ...


def stored_bytes(value: object) -> bytes | None:
    return (
        bytes(cast(_StoredBinary, value).value) if isinstance(value, Binary) else None
    )


def timestamp_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(TIMESTAMP_FORMAT)


def parse_timestamp(text: str) -> datetime:
    return datetime.strptime(text, TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def epoch_seconds(moment: datetime) -> Decimal:
    return Decimal((moment - EPOCH) // ONE_MICROSECOND).scaleb(-MICROSECOND_PLACES)


def moment_of_epoch_seconds(seconds: Decimal) -> datetime:
    microseconds = seconds.scaleb(MICROSECOND_PLACES, context=UNROUNDED_ARITHMETIC)
    if microseconds != microseconds.to_integral_value():
        raise ValueError(f"{seconds} is not a whole number of microseconds")
    try:
        return EPOCH + timedelta(microseconds=int(microseconds))
    except OverflowError as error:
        raise ValueError(f"{seconds} is not a moment of the calendar") from error


def paged_items(
    table: Table, request: QueryInputTableQueryTypeDef
) -> Iterator[Mapping[str, object]]:
    page_request = request.copy()
    while True:
        page = table.query(**page_request)
        yield from page["Items"]
        last_evaluated_key = page.get("LastEvaluatedKey")
        if last_evaluated_key is None:
            return
        page_request["ExclusiveStartKey"] = last_evaluated_key
