from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from crawlio.adapters.faults.crash_plan import (
    WRITE_CALLS,
    CrashPlan,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.faults.object_store import FaultInjectingObjectStore
from crawlio.domain.events import Envelope
from crawlio.domain.identity import ObjectVersion
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.event_sink import EventSink, PublishResult
from crawlio.ports.object_store import ObjectStore

CATALOG_WRITE_CALLS = frozenset(
    call for call in WRITE_CALLS if call.value.startswith("catalog.")
)
S3_CALLS = frozenset(
    call for call in PortCall if call.value.startswith(("objects.", "archive."))
)
GLUE_CALLS = frozenset(
    call for call in PortCall if call.value.startswith(("catalog.", "table_versions."))
)
PortHook = Callable[[], None]


class ByteSourceCall(StrEnum):
    READ_RANGE = "byte_source.read_range"


type ObservedCall = PortCall | ByteSourceCall


@dataclass(slots=True)
class _PendingHook:
    call: ObservedCall
    timing: CrashTiming
    calls_left: int
    action: PortHook

    def is_due_on(self, call: ObservedCall, timing: CrashTiming) -> bool:
        if (call, timing) != (self.call, self.timing):
            return False
        self.calls_left -= 1

        return self.calls_left == 0


class PortObserver(CrashPlan):
    def __init__(self) -> None:
        super().__init__()
        self._observed: list[PortCall] = []
        self._byte_range_reads = 0
        self._hooks: list[_PendingHook] = []

    @property
    def calls(self) -> tuple[PortCall, ...]:
        return tuple(self._observed)

    @property
    def byte_range_reads(self) -> int:
        return self._byte_range_reads

    def calls_to(self, call: PortCall) -> int:
        return self._observed.count(call)

    @property
    def catalog_writes(self) -> int:
        return sum(call in CATALOG_WRITE_CALLS for call in self._observed)

    @property
    def s3_reads(self) -> int:
        s3_calls = sum(call in S3_CALLS for call in self._observed)

        return s3_calls + self._byte_range_reads

    def reset(self) -> None:
        self._observed.clear()
        self._byte_range_reads = 0

    def note_byte_range_read(self) -> None:
        self._byte_range_reads += 1

    def when(
        self,
        call: ObservedCall,
        run: PortHook,
        timing: CrashTiming = CrashTiming.BEFORE,
        occurrence: int = 1,
    ) -> None:
        self._hooks.append(_PendingHook(call, timing, occurrence, run))

    def run[T](self, call: PortCall, operation: Callable[[], T]) -> T:
        self._observed.append(call)
        self.fire(call, CrashTiming.BEFORE)
        result = operation()
        self.fire(call, CrashTiming.AFTER)

        return result

    def fire(self, call: ObservedCall, timing: CrashTiming) -> None:
        for hook in self._take_due(call, timing):
            hook.action()

    def _take_due(self, call: ObservedCall, timing: CrashTiming) -> list[_PendingHook]:
        due: list[_PendingHook] = []
        remaining: list[_PendingHook] = []
        for hook in self._hooks:
            (due if hook.is_due_on(call, timing) else remaining).append(hook)
        self._hooks = remaining

        return due


class ObservedByteSource:
    def __init__(self, inner: ByteSource, observer: PortObserver) -> None:
        self._inner = inner
        self._observer = observer

    @property
    def key(self) -> str:
        return self._inner.key

    @property
    def size(self) -> int:
        return self._inner.size

    @property
    def etag(self) -> str:
        return self._inner.etag

    @property
    def last_modified(self) -> datetime | None:
        return self._inner.last_modified

    def read_range(self, offset: int, length: int) -> bytes:
        self._observer.note_byte_range_read()
        self._observer.fire(ByteSourceCall.READ_RANGE, CrashTiming.BEFORE)
        data = self._inner.read_range(offset, length)
        self._observer.fire(ByteSourceCall.READ_RANGE, CrashTiming.AFTER)

        return data


class ObservedObjectStore(FaultInjectingObjectStore):
    def __init__(self, inner: ObjectStore, observer: PortObserver) -> None:
        super().__init__(inner, observer)
        self._observer = observer

    def open(self, version: ObjectVersion) -> ByteSource:
        return ObservedByteSource(super().open(version), self._observer)


@dataclass(frozen=True, slots=True)
class PublishedEnvelope:
    sink: str
    envelope: Envelope


class PublishJournal:
    def __init__(self) -> None:
        self._entries: list[PublishedEnvelope] = []

    @property
    def entries(self) -> tuple[PublishedEnvelope, ...]:
        return tuple(self._entries)

    def record(
        self, sink: str, envelopes: Sequence[Envelope], result: PublishResult
    ) -> None:
        self._entries.extend(
            PublishedEnvelope(sink, envelope)
            for envelope in envelopes
            if envelope.id not in result.failed_ids
        )


class JournalingEventSink:
    def __init__(self, inner: EventSink, journal: PublishJournal) -> None:
        self._inner = inner
        self._journal = journal

    @property
    def name(self) -> str:
        return self._inner.name

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        result = self._inner.publish(envelopes)
        self._journal.record(self.name, envelopes, result)

        return result
