from collections.abc import Mapping

from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.schema_refresh import (
    RefreshError,
    RefreshResult,
    RefreshSource,
)
from crawlio.cli.command import CommandReport
from crawlio.cli.readmission_lines import NOTHING_TO_READMIT, IngestedObjects
from crawlio.cli.unfinished_objects import UnfinishedObjects
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.handlers.runtime import CrawlioRuntime


class RefusedAfterResume(RefreshError):
    def __init__(self, refusal: RefreshError, resumed: IngestedObjects) -> None:
        super().__init__(str(refusal))
        self.refusal = refusal
        self.resumed = resumed


class ReadmittingRefresh:
    def __init__(self, runtime: CrawlioRuntime, table: TableRef) -> None:
        self._refresh = runtime.refresh
        self._readmission = runtime.readmission
        self._table = table

    def apply(self, source: RefreshSource, correlation_id: str) -> CommandReport:
        resumed = IngestedObjects(
            "resumed", self._readmission.resume(self._table, correlation_id)
        )
        result = self._refreshed(source, correlation_id, resumed)
        readmitted = IngestedObjects(
            "readmitted",
            self._readmitted(result, correlation_id),
            (NOTHING_TO_READMIT,),
        )
        unfinished = UnfinishedObjects.among(resumed, readmitted)

        return CommandReport(
            (
                *resumed.lines(),
                *result.lines(),
                *self._readmission_lines(result, readmitted),
                *unfinished.lines(),
            ),
            applied=True,
            details={
                "decision": result.decision.value,
                "resumed": resumed.to_list(),
                "readmitted": readmitted.to_list(),
            },
            has_violation=unfinished.remain,
        )

    def _refreshed(
        self, source: RefreshSource, correlation_id: str, resumed: IngestedObjects
    ) -> RefreshResult:
        try:
            return self._refresh.apply(self._table, source, correlation_id)
        except RefreshError as refusal:
            if not resumed.outcomes:
                raise
            raise RefusedAfterResume(refusal, resumed) from refusal

    def _readmitted(
        self, result: RefreshResult, correlation_id: str
    ) -> Mapping[ObjectVersion, IngestOutcome]:
        if not result.readmits:
            return {}

        return self._readmission.readmit(self._table, correlation_id)

    @staticmethod
    def _readmission_lines(
        result: RefreshResult, readmitted: IngestedObjects
    ) -> tuple[str, ...]:
        if not result.readmits:
            return (
                f"readmission skipped: the refresh decision was {result.decision.value}",
            )

        return readmitted.lines()
