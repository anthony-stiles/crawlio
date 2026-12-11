from dataclasses import dataclass

from crawlio.application.ingest_work import Disposition
from crawlio.cli.readmission_lines import IngestedObjects
from crawlio.domain.identity import ObjectKey

RERUN_ADVICE = "not readmitted yet; rerun with --apply --readmit"


@dataclass(frozen=True, slots=True)
class UnfinishedObjects:
    keys: frozenset[ObjectKey]

    @classmethod
    def among(cls, *ingested: IngestedObjects) -> UnfinishedObjects:
        return cls(
            frozenset(
                version.key
                for batch in ingested
                for version, outcome in batch.outcomes.items()
                if outcome.disposition is not Disposition.TERMINAL
            )
        )

    @property
    def remain(self) -> bool:
        return bool(self.keys)

    def lines(self) -> tuple[str, ...]:
        if not self.keys:
            return ()
        subject = (
            "1 object is" if len(self.keys) == 1 else f"{len(self.keys)} objects are"
        )

        return (f"{subject} {RERUN_ADVICE}",)
