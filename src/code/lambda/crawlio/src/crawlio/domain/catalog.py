from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType

from crawlio.domain.identity import TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Schema

OWNER_PARAMETER = "crawlio.owner"
CHANGE_ID_PARAMETER = "crawlio.changeId"
OPENX_JSON_SERDE = "org.openx.data.jsonserde.JsonSerDe"
OPENX_PATHS_PARAMETER = "paths"

PartitionValues = tuple[str, ...]


class CatalogError(ValueError):
    pass


class CorruptSnapshot(CatalogError):
    pass


def frozen_copy[K, V](mapping: Mapping[K, V]) -> Mapping[K, V]:
    return MappingProxyType(dict(mapping))


def repeated_keys(keys: tuple[str, ...]) -> list[str]:
    return sorted({key for key in keys if keys.count(key) > 1})


def require_partition_keys_fit(schema: Schema, partition_keys: tuple[str, ...]) -> None:
    repeated = repeated_keys(partition_keys)
    if repeated:
        raise CatalogError(f"partition keys are repeated: {repeated}")
    duplicated = [key for key in partition_keys if schema.column(key) is not None]
    if duplicated:
        raise CatalogError(f"partition keys duplicate schema columns: {duplicated}")


@dataclass(frozen=True, slots=True)
class StorageFormat:
    input_format: str
    output_format: str
    serde_library: str
    serde_parameters: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "serde_parameters", frozen_copy(self.serde_parameters))

    def for_schema(self, schema: Schema) -> StorageFormat:
        if self.serde_library != OPENX_JSON_SERDE:
            return self

        return replace(
            self,
            serde_parameters={
                **self.serde_parameters,
                OPENX_PATHS_PARAMETER: ",".join(schema.names),
            },
        )


@dataclass(frozen=True, slots=True)
class PartitionIndex:
    name: str
    keys: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise CatalogError("partition index name must not be blank")
        if not self.keys:
            raise CatalogError(f"partition index {self.name!r} needs at least one key")
        repeated = repeated_keys(self.keys)
        if repeated:
            raise CatalogError(
                f"partition index {self.name!r} repeats keys: {repeated}"
            )


@dataclass(frozen=True, slots=True)
class CatalogTable:
    ref: TableRef
    schema: Schema
    partition_keys: tuple[str, ...]
    location: S3Location
    storage_format: StorageFormat
    parameters: Mapping[str, str] = field(hash=False)
    version_id: str | None
    snapshot: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", frozen_copy(self.parameters))

    @property
    def owner(self) -> str | None:
        return self.parameters.get(OWNER_PARAMETER)

    @property
    def change_id(self) -> str | None:
        return self.parameters.get(CHANGE_ID_PARAMETER)

    def is_owned_by(self, deployment: str) -> bool:
        return self.owner == deployment


@dataclass(frozen=True, slots=True)
class NewTable:
    ref: TableRef
    schema: Schema
    partition_keys: tuple[str, ...]
    location: S3Location
    storage_format: StorageFormat
    parameters: Mapping[str, str] = field(hash=False)
    partition_index: PartitionIndex | None = None

    def __post_init__(self) -> None:
        require_partition_keys_fit(self.schema, self.partition_keys)
        self._require_index_over_partition_keys()
        object.__setattr__(self, "parameters", frozen_copy(self.parameters))

    @property
    def owner(self) -> str | None:
        return self.parameters.get(OWNER_PARAMETER)

    def _require_index_over_partition_keys(self) -> None:
        if self.partition_index is None:
            return
        unknown = [
            key for key in self.partition_index.keys if key not in self.partition_keys
        ]
        if unknown:
            raise CatalogError(
                f"partition index {self.partition_index.name!r} uses keys "
                f"that are not partition keys: {unknown}"
            )


@dataclass(frozen=True, slots=True)
class CatalogPartition:
    values: PartitionValues
    location: S3Location

    def __post_init__(self) -> None:
        if not self.values:
            raise CatalogError("partition values must not be empty")


@dataclass(frozen=True, slots=True)
class TableVersion:
    version_id: str
    updated_at: datetime
    snapshot: str

    def __post_init__(self) -> None:
        if not self.version_id.strip():
            raise CatalogError("table version id must not be blank")
        if self.updated_at.utcoffset() is None:
            raise CatalogError("table version timestamp must be timezone-aware")
