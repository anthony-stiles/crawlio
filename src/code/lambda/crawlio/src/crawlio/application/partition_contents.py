from collections.abc import Iterator

from crawlio.config.registry import ContractRegistry, LocatedObject
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.ports.object_store import ObjectStore


class PartitionContents:
    def __init__(self, objects: ObjectStore, registry: ContractRegistry) -> None:
        self._objects = objects
        self._registry = registry

    @staticmethod
    def directory_of(contract: TableContract, values: PartitionValues) -> S3Location:
        relative = contract.layout.render(values)

        return S3Location(contract.location.bucket, contract.location.key_for(relative))

    def data_objects(
        self, contract: TableContract, directory: S3Location
    ) -> tuple[ObjectVersion, ...]:
        return tuple(self._data_objects_in(contract, directory))

    def has_data(self, contract: TableContract, directory: S3Location) -> bool:
        return next(self._data_objects_in(contract, directory), None) is not None

    def _data_objects_in(
        self, contract: TableContract, directory: S3Location
    ) -> Iterator[ObjectVersion]:
        return (
            version
            for version in self._objects.list_objects(directory)
            if self._is_data_of_directory(contract, directory, version)
        )

    def _is_data_of_directory(
        self, contract: TableContract, directory: S3Location, version: ObjectVersion
    ) -> bool:
        resolution = self._registry.resolve(version.key.bucket, version.key.key)
        if not isinstance(resolution, LocatedObject):
            return False
        if resolution.contract != contract:
            return False

        return resolution.partition.directory == contract.location.relative(
            directory.prefix
        )
