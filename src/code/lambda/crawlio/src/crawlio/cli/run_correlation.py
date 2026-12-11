from crawlio.cli.environment import CliEnvironment
from crawlio.domain.reconcile_plan import ReconcileItem

UNUSED_DRY_RUN_CORRELATION_ID = "dry-run"


class RunCorrelation:
    def __init__(self, environment: CliEnvironment) -> None:
        self._environment = environment
        self._drawn: str | None = None

    def for_item(self, item: ReconcileItem) -> str:
        if not item.apply:
            return UNUSED_DRY_RUN_CORRELATION_ID
        if self._drawn is None:
            self._drawn = self._environment.correlation_id()

        return self._drawn
