from collections.abc import Iterator

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import ByteSource
from crawlio.ports.object_store import ObjectStore


class FaultInjectingObjectStore:
    def __init__(self, inner: ObjectStore, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def open(self, version: ObjectVersion) -> ByteSource:
        return self._plan.run(PortCall.OBJECTS_OPEN, lambda: self._inner.open(version))

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion:
        return self._plan.run(
            PortCall.OBJECTS_HEAD, lambda: self._inner.head(version, with_checksum)
        )

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]:
        return self._plan.run(
            PortCall.OBJECTS_LIST_PREFIXES, lambda: self._inner.list_prefixes(location)
        )

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]:
        return self._plan.run(
            PortCall.OBJECTS_LIST_OBJECTS, lambda: self._inner.list_objects(location)
        )
