from collections.abc import Mapping
from dataclasses import replace

from crawlio.adapters.memory.catalog import TableDefinition
from crawlio.application.schema_committer import TableDecider
from crawlio.domain.catalog import CHANGE_ID_PARAMETER, CatalogTable
from crawlio.domain.evolution import EvolutionDecision, EvolutionOutcome
from crawlio.domain.schema import Schema

from .schema_committer_fixtures import Scene

EARLIER_STAMP = "earlier-change"
OPERATOR_SESSION = "operator-session-1"


def parameters_without_stamp(parameters: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value for key, value in parameters.items() if key != CHANGE_ID_PARAMETER
    }


def definition_without_stamp(table: CatalogTable) -> TableDefinition:
    definition = TableDefinition.from_snapshot(table.snapshot)

    return replace(
        definition, parameters=parameters_without_stamp(definition.parameters)
    )


def landed_table(scene: Scene) -> CatalogTable:
    table = scene.table()
    assert table is not None

    return table


def creating(target: Schema) -> TableDecider:
    def decide(table: CatalogTable | None) -> EvolutionDecision:
        if table is None:
            return EvolutionDecision(EvolutionOutcome.CREATE, target)

        return EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)

    return decide
