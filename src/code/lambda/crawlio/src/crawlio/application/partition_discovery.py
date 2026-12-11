from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.partition_contents import PartitionContents
from crawlio.domain.catalog import CatalogPartition, CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.layout import (
    HIDDEN_PREFIXES,
    LayoutMismatch,
    PartitionLayout,
    S3Location,
)
from crawlio.ports.object_store import ObjectStore


@dataclass(frozen=True, slots=True)
class PartitionDirectory:
    values: PartitionValues
    location: S3Location


@dataclass(frozen=True, slots=True)
class DirectoryLevel:
    matching: tuple[PartitionDirectory, ...]
    violations: tuple[S3Location, ...]


@dataclass(frozen=True, slots=True)
class DiscoveredDirectories:
    with_data: frozenset[PartitionValues]
    violations: tuple[S3Location, ...]


@dataclass(frozen=True, slots=True)
class CatalogedPartitions:
    fitting: frozenset[PartitionValues]
    misfits: frozenset[S3Location]


class PartitionDiscovery(Protocol):
    def directories(self) -> DiscoveredDirectories: ...

    def cataloged(self, table: CatalogTable) -> CatalogedPartitions: ...


class ContractDirectories:
    def __init__(
        self, contract: TableContract, objects: ObjectStore, contents: PartitionContents
    ) -> None:
        self._contract = contract
        self._objects = objects
        self._contents = contents

    @property
    def depth(self) -> int:
        return len(self._contract.layout.keys)

    def at(self, values: PartitionValues) -> PartitionDirectory:
        layout = PartitionLayout(self._contract.layout.keys[: len(values)])
        key = self._contract.location.key_for(layout.render(values))

        return PartitionDirectory(
            values, S3Location(self._contract.location.bucket, key)
        )

    def scan(self, parents: Iterable[PartitionDirectory]) -> DirectoryLevel:
        children = [
            (child, self._parse(parent, child))
            for parent in parents
            for child in self._visible_children(parent.location)
        ]

        return DirectoryLevel(
            matching=tuple(parsed for _, parsed in children if parsed is not None),
            violations=tuple(child for child, parsed in children if parsed is None),
        )

    def holding_data(
        self, directories: Iterable[PartitionDirectory]
    ) -> frozenset[PartitionValues]:
        return frozenset(
            directory.values
            for directory in directories
            if self._contents.has_data(self._contract, directory.location)
        )

    def classify_cataloged(
        self, partitions: Iterable[CatalogPartition]
    ) -> CatalogedPartitions:
        fitting: set[PartitionValues] = set()
        misfits: set[S3Location] = set()
        for partition in partitions:
            if self._fits_layout(partition.values):
                fitting.add(partition.values)
            else:
                misfits.add(partition.location)

        return CatalogedPartitions(frozenset(fitting), frozenset(misfits))

    def _fits_layout(self, values: PartitionValues) -> bool:
        try:
            self._contract.layout.render(values)
        except LayoutMismatch:
            return False

        return True

    def _visible_children(self, parent: S3Location) -> Iterator[S3Location]:
        return (
            child
            for child in self._objects.list_prefixes(parent)
            if not self._is_hidden_or_excluded(child)
        )

    def _is_hidden_or_excluded(self, directory: S3Location) -> bool:
        if self._segment_of(directory).startswith(HIDDEN_PREFIXES):
            return True

        return self._contract.excludes(
            self._contract.location.relative(directory.prefix)
        )

    def _parse(
        self, parent: PartitionDirectory, child: S3Location
    ) -> PartitionDirectory | None:
        key = self._contract.layout.keys[len(parent.values)]
        value = key.value_in(self._segment_of(child))
        if value is None:
            return None

        return PartitionDirectory((*parent.values, value), child)

    @staticmethod
    def _segment_of(directory: S3Location) -> str:
        return directory.prefix.rstrip("/").rpartition("/")[2]


class WindowedDiscovery:
    def __init__(
        self,
        directories: ContractDirectories,
        catalog: OwnedCatalog,
        candidates: tuple[PartitionValues, ...],
    ) -> None:
        self._directories = directories
        self._catalog = catalog
        self._candidates = candidates

    def directories(self) -> DiscoveredDirectories:
        level = self._directories.scan(self._distinct_parents())
        window = frozenset(self._candidates)
        in_window = [d for d in level.matching if d.values in window]

        return DiscoveredDirectories(
            self._directories.holding_data(in_window), level.violations
        )

    def cataloged(self, table: CatalogTable) -> CatalogedPartitions:
        found = self._catalog.get_partitions(table, self._candidates)

        return self._directories.classify_cataloged(found.values())

    def _distinct_parents(self) -> tuple[PartitionDirectory, ...]:
        parent_values = dict.fromkeys(values[:-1] for values in self._candidates)

        return tuple(self._directories.at(values) for values in parent_values)


class WalkDiscovery:
    def __init__(self, directories: ContractDirectories, catalog: OwnedCatalog) -> None:
        self._directories = directories
        self._catalog = catalog

    def directories(self) -> DiscoveredDirectories:
        frontier: tuple[PartitionDirectory, ...] = (self._directories.at(()),)
        violations: tuple[S3Location, ...] = ()
        for _ in range(self._directories.depth):
            level = self._directories.scan(frontier)
            frontier = level.matching
            violations += level.violations

        return DiscoveredDirectories(
            self._directories.holding_data(frontier), violations
        )

    def cataloged(self, table: CatalogTable) -> CatalogedPartitions:
        return self._directories.classify_cataloged(
            self._catalog.list_partitions(table)
        )
