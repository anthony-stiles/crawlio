from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.ports.archive import Archive


class FaultInjectingArchive:
    def __init__(self, inner: Archive, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def put(self, name: str, payload: bytes) -> str:
        return self._plan.run(
            PortCall.ARCHIVE_PUT, lambda: self._inner.put(name, payload)
        )

    def get(self, uri: str) -> bytes:
        return self._plan.run(PortCall.ARCHIVE_GET, lambda: self._inner.get(uri))
