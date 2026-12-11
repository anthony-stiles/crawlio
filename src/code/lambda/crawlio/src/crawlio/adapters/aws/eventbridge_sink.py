import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from crawlio.domain.events import Envelope
from crawlio.ports.event_sink import PublishResult

if TYPE_CHECKING:
    from mypy_boto3_events import EventBridgeClient
    from mypy_boto3_events.type_defs import PutEventsRequestEntryTypeDef

DEFAULT_NAME = "eventbridge"
EVENT_SOURCE = "crawlio"
COMPACT_JSON_SEPARATORS = (",", ":")
MAX_ENTRIES_PER_REQUEST = 10
MAX_REQUEST_BYTES = 1024 * 1024
UNKNOWN_ERROR_CODE = "Unknown"

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PreparedEntry:
    envelope_id: str
    request_entry: PutEventsRequestEntryTypeDef
    size_bytes: int

    @classmethod
    def of(cls, envelope: Envelope, bus_name: str) -> PreparedEntry:
        detail = json.dumps(envelope.to_dict(), separators=COMPACT_JSON_SEPARATORS)
        detail_type = envelope.type.value
        request_entry: PutEventsRequestEntryTypeDef = {
            "Source": EVENT_SOURCE,
            "DetailType": detail_type,
            "Detail": detail,
            "EventBusName": bus_name,
        }
        texts = (EVENT_SOURCE, detail_type, detail)

        size_bytes = sum(len(text.encode()) for text in texts)

        return cls(envelope.id, request_entry, size_bytes)

    @property
    def exceeds_request_limit(self) -> bool:
        return self.size_bytes >= MAX_REQUEST_BYTES


class EventBridgeSink:
    def __init__(
        self, client: EventBridgeClient, bus_name: str, name: str = DEFAULT_NAME
    ) -> None:
        self._client = client
        self._bus_name = bus_name
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        prepared = [
            PreparedEntry.of(envelope, self._bus_name) for envelope in envelopes
        ]
        sendable, oversize = split_by_request_limit(prepared)
        failed_ids = {entry.envelope_id for entry in oversize}
        for entry in oversize:
            self._log_oversize(entry)
        for batch in pack_into_requests(sendable):
            failed_ids |= self._send(batch)

        return PublishResult(frozenset(failed_ids))

    def _send(self, batch: Sequence[PreparedEntry]) -> set[str]:
        entries = [entry.request_entry for entry in batch]
        try:
            response = self._client.put_events(Entries=entries)
        except (ClientError, BotoCoreError) as error:
            self._log_failed_request(error, len(batch))

            return {entry.envelope_id for entry in batch}

        results = response.get("Entries", [])

        return {
            entry.envelope_id
            for position, entry in enumerate(batch)
            if position >= len(results) or "ErrorCode" in results[position]
        }

    def _log_oversize(self, entry: PreparedEntry) -> None:
        LOGGER.warning(
            "Event exceeds the PutEvents request size limit and was not sent",
            extra={
                "event_id": entry.envelope_id,
                "entry_bytes": entry.size_bytes,
                "bus_name": self._bus_name,
            },
        )

    def _log_failed_request(
        self, error: ClientError | BotoCoreError, entry_count: int
    ) -> None:
        LOGGER.warning(
            "PutEvents request failed",
            extra={
                "error_code": error_code_of(error),
                "entry_count": entry_count,
                "bus_name": self._bus_name,
            },
        )


def split_by_request_limit(
    entries: Iterable[PreparedEntry],
) -> tuple[list[PreparedEntry], list[PreparedEntry]]:
    sendable: list[PreparedEntry] = []
    oversize: list[PreparedEntry] = []
    for entry in entries:
        target = oversize if entry.exceeds_request_limit else sendable
        target.append(entry)

    return sendable, oversize


def pack_into_requests(
    entries: Iterable[PreparedEntry],
) -> list[list[PreparedEntry]]:
    requests: list[list[PreparedEntry]] = []
    for entry in entries:
        if not requests or not fits_in_request(requests[-1], entry):
            requests.append([])
        requests[-1].append(entry)

    return requests


def fits_in_request(request: Sequence[PreparedEntry], entry: PreparedEntry) -> bool:
    request_bytes = sum(member.size_bytes for member in request)

    return (
        len(request) < MAX_ENTRIES_PER_REQUEST
        and request_bytes + entry.size_bytes < MAX_REQUEST_BYTES
    )


def error_code_of(error: ClientError | BotoCoreError) -> str:
    if isinstance(error, ClientError):
        return error.response.get("Error", {}).get("Code", UNKNOWN_ERROR_CODE)

    return type(error).__name__
