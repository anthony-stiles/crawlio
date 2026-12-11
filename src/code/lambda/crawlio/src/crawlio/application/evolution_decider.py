from dataclasses import replace

from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import (
    EvolutionDecision,
    EvolutionOutcome,
    SchemaEvolver,
)
from crawlio.domain.hive_types import (
    ArrayType,
    HiveType,
    MapType,
    NullType,
    StructField,
    StructType,
)
from crawlio.domain.schema import Column, Schema
from crawlio.domain.storage_formats import StorageFormats


def _graft_schema(catalog: Schema, bottoms: Schema) -> Schema:
    return Schema(tuple(_graft_column(column, bottoms) for column in catalog.columns))


def _graft_column(column: Column, bottoms: Schema) -> Column:
    observed = bottoms.column(column.name)
    if observed is None:
        return column

    return replace(column, type=_graft_type(column.type, observed.type))


def _graft_type(catalog: HiveType, observed: HiveType) -> HiveType:
    match catalog, observed:
        case _, NullType():
            return observed
        case StructType(), StructType():
            return _graft_struct(catalog, observed)
        case ArrayType(), ArrayType():
            return ArrayType(_graft_type(catalog.element, observed.element))
        case MapType(), MapType():
            return MapType(
                _graft_type(catalog.key, observed.key),
                _graft_type(catalog.value, observed.value),
            )
        case _:
            return catalog


def _graft_struct(catalog: StructType, observed: StructType) -> StructType:
    return StructType(tuple(_graft_field(field, observed) for field in catalog.fields))


def _graft_field(field: StructField, observed: StructType) -> StructField:
    observed_field = observed.field(field.name)
    if observed_field is None:
        return field

    return StructField(field.name, _graft_type(field.type, observed_field.type))


class EvolutionDecider:
    def __init__(self, storage_formats: StorageFormats | None = None) -> None:
        self._storage_formats = storage_formats or StorageFormats()

    def project(self, contract: TableContract, observed: Schema) -> Schema:
        return self._storage_formats.table_schema(contract, observed)

    def decide(
        self, contract: TableContract, table: CatalogTable | None, evidence: Schema
    ) -> EvolutionDecision:
        if evidence.typed().columns:
            return self._evolve(contract, table, evidence)
        if table is None:
            return EvolutionDecision(EvolutionOutcome.QUARANTINE, None)

        return self._decide_bottoms(contract, table, evidence)

    def _decide_bottoms(
        self, contract: TableContract, table: CatalogTable, bottoms: Schema
    ) -> EvolutionDecision:
        grafted = _graft_schema(table.schema, bottoms)
        if grafted == table.schema:
            return EvolutionDecision(EvolutionOutcome.UNCHANGED, table.schema)

        return self._evolve(contract, table, grafted)

    @staticmethod
    def _evolve(
        contract: TableContract, table: CatalogTable | None, evidence: Schema
    ) -> EvolutionDecision:
        evolver = SchemaEvolver(contract.evolution, contract.file_format)
        current = None if table is None else table.schema

        return evolver.decide(current, evidence, contract.comparator())
