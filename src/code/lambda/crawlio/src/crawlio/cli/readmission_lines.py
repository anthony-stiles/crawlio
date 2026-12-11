from collections.abc import Mapping
from dataclasses import dataclass

from crawlio.application.ingest_work import IngestOutcome
from crawlio.cli.item_lines import CountLine
from crawlio.domain.identity import ObjectVersion

INGEST_OUTCOME_COUNTS = CountLine(IngestOutcome)
NOTHING_TO_READMIT = "nothing to readmit"


@dataclass(frozen=True, slots=True)
class PlannedReadmission:
    versions: tuple[ObjectVersion, ...]

    def lines(self) -> tuple[str, ...]:
        if not self.versions:
            return (NOTHING_TO_READMIT,)
        noun = "object" if len(self.versions) == 1 else "objects"

        return (
            f"would readmit {len(self.versions)} {noun}:",
            *(f"  {uri}" for uri in self.uris()),
        )

    def uris(self) -> list[str]:
        return [version.key.uri for version in self.versions]


@dataclass(frozen=True, slots=True)
class IngestedObjects:
    verb: str
    outcomes: Mapping[ObjectVersion, IngestOutcome]
    when_empty: tuple[str, ...] = ()

    def lines(self) -> tuple[str, ...]:
        if not self.outcomes:
            return self.when_empty
        counts = INGEST_OUTCOME_COUNTS.text(list(self.outcomes.values()))

        return (
            *(
                f"{self.verb} {version.key.uri} -> {outcome.value}"
                for version, outcome in self.outcomes.items()
            ),
            f"{self.verb} {counts}",
        )

    def to_list(self) -> list[dict[str, str]]:
        return [
            {"key": version.key.uri, "outcome": outcome.value}
            for version, outcome in self.outcomes.items()
        ]
