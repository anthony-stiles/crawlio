from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import EvolutionPolicy, ResolvedChange, SchemaChange
from crawlio.domain.file_format import FileFormat
from crawlio.domain.hive_types import ArrayType, HiveType, MapType, StructType
from crawlio.domain.schema import Schema


def _components(hive_type: HiveType) -> tuple[tuple[str, HiveType], ...]:
    match hive_type:
        case StructType(fields=fields):
            return tuple((field.name, field.type) for field in fields)
        case ArrayType(element=element):
            return (("element", element),)
        case MapType(key=key, value=value):
            return (("key", key), ("value", value))
        case _:
            return ()


def _typed_paths(path: str, hive_type: HiveType) -> Iterator[tuple[str, HiveType]]:
    yield path, hive_type
    for step, component in _components(hive_type):
        yield from _typed_paths(f"{path}.{step}", component)


def _types_by_path(schema: Schema) -> Mapping[str, HiveType]:
    return dict(
        typed_path
        for column in schema.columns
        for typed_path in _typed_paths(column.name, column.type)
    )


@dataclass(frozen=True, slots=True)
class HeldChanges:
    live_types: Mapping[str, HiveType]
    policy: EvolutionPolicy
    storage: FileFormat

    @classmethod
    def of(cls, table: CatalogTable | None, contract: TableContract) -> HeldChanges:
        live_types = {} if table is None else _types_by_path(table.schema)

        return cls(live_types, contract.evolution, contract.file_format)

    def hold_all(self, resolved: Iterable[ResolvedChange]) -> bool:
        return all(self.holds(item.change) for item in resolved)

    def holds(self, change: SchemaChange) -> bool:
        live = self.live_types.get(change.path)
        if live is None or change.observed_type is None:
            return False

        return live == change.observed_type or self._readers_accept(
            change.observed_type, live
        )

    def _readers_accept(self, requested: HiveType, live: HiveType) -> bool:
        return self.policy.reader_verdict(self.storage, requested, live).safe
