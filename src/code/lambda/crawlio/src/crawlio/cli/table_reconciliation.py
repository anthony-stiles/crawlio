from crawlio.application.partition_repair import PartitionRepair
from crawlio.cli.command_runner import REFUSED_ERRORS
from crawlio.cli.reconciled_table import ReconciledTable, TableRefusal
from crawlio.cli.repaired_item import RepairedItem
from crawlio.cli.run_correlation import RunCorrelation
from crawlio.cli.scope_selection import ScopeSelection
from crawlio.cli.table_request import PlannedTable
from crawlio.domain.contract import TableContract
from crawlio.domain.reconcile_plan import ReconcileItem
from crawlio.handlers.runtime import CrawlioRuntime
from crawlio.ports.errors import TransientError


class TableReconciliation:
    def __init__(
        self,
        runtime: CrawlioRuntime,
        scope: ScopeSelection,
        apply: bool,
        correlation: RunCorrelation,
    ) -> None:
        self._runtime = runtime
        self._scope = scope
        self._apply = apply
        self._correlation = correlation

    def run(self, contract: TableContract) -> ReconciledTable:
        entries: list[RepairedItem] = []
        try:
            planned = PlannedTable.of(self._runtime, contract, self._scope, self._apply)
            for item in planned.items:
                entries.append(self._repaired(planned.repair, item))
        except REFUSED_ERRORS as error:
            refusal = TableRefusal(contract, error)

            return ReconciledTable(contract, tuple(entries), refusal)

        return ReconciledTable(contract, tuple(entries))

    def _repaired(self, repair: PartitionRepair, item: ReconcileItem) -> RepairedItem:
        correlation_id = self._correlation.for_item(item)
        try:
            return RepairedItem(item, repair.apply(item, correlation_id))
        except TransientError as error:
            if type(error) is not TransientError:
                raise

            return RepairedItem.retried(item, error)
