from collections.abc import Iterator, Sequence

from crawlio.adapters.faults.crash_plan import CrashPlan, PortCall
from crawlio.domain.catalog import TableVersion
from crawlio.domain.identity import TableRef
from crawlio.ports.table_versions import TableVersions


class FaultInjectingTableVersions:
    def __init__(self, inner: TableVersions, plan: CrashPlan) -> None:
        self._inner = inner
        self._plan = plan

    def list_versions(self, ref: TableRef) -> Iterator[TableVersion]:
        return self._plan.run(
            PortCall.TABLE_VERSIONS_LIST_VERSIONS,
            lambda: self._inner.list_versions(ref),
        )

    def delete_versions(self, ref: TableRef, version_ids: Sequence[str]) -> None:
        self._plan.run(
            PortCall.TABLE_VERSIONS_DELETE_VERSIONS,
            lambda: self._inner.delete_versions(ref, version_ids),
        )
