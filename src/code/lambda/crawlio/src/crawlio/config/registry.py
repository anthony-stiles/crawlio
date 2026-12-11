from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations
from typing import ClassVar

from crawlio.domain.contract import TableContract
from crawlio.domain.layout import (
    LayoutMismatch,
    ObjectClassification,
    PartitionPath,
    S3Location,
)


class RegistryError(ValueError):
    pass


class ResolutionKind(StrEnum):
    UNTRACKED = "untracked"
    EXCLUDED = "excluded"
    HIDDEN = "hidden"
    LAYOUT_VIOLATION = "layout_violation"
    LOCATED = "located"


@dataclass(frozen=True, slots=True)
class UntrackedObject:
    kind: ClassVar[ResolutionKind] = ResolutionKind.UNTRACKED


@dataclass(frozen=True, slots=True)
class ExcludedObject:
    kind: ClassVar[ResolutionKind] = ResolutionKind.EXCLUDED
    contract: TableContract
    relative: str


@dataclass(frozen=True, slots=True)
class HiddenObject:
    kind: ClassVar[ResolutionKind] = ResolutionKind.HIDDEN
    contract: TableContract
    relative: str
    classification: ObjectClassification


@dataclass(frozen=True, slots=True)
class MisplacedObject:
    kind: ClassVar[ResolutionKind] = ResolutionKind.LAYOUT_VIOLATION
    contract: TableContract
    relative: str
    reason: str


@dataclass(frozen=True, slots=True)
class LocatedObject:
    kind: ClassVar[ResolutionKind] = ResolutionKind.LOCATED
    contract: TableContract
    relative: str
    partition: PartitionPath


ObjectResolution = (
    UntrackedObject | ExcludedObject | HiddenObject | MisplacedObject | LocatedObject
)


def locations_overlap(first: S3Location, second: S3Location) -> bool:
    return first.bucket == second.bucket and (
        first.prefix.startswith(second.prefix) or second.prefix.startswith(first.prefix)
    )


class ContractRegistry:
    def __init__(self, contracts: Iterable[TableContract]) -> None:
        self._contracts = tuple(contracts)
        self._by_identity = self._index_by_identity()
        self._require_disjoint_locations()

    @property
    def contracts(self) -> tuple[TableContract, ...]:
        return self._contracts

    def contract(self, database: str, name: str) -> TableContract | None:
        return self._by_identity.get((database, name))

    def resolve(self, bucket: str, key: str) -> ObjectResolution:
        contract = self._owner_of(bucket, key)
        if contract is None:
            return UntrackedObject()
        relative = contract.location.relative(key)
        if contract.excludes(relative):
            return ExcludedObject(contract=contract, relative=relative)
        classification = ObjectClassification.of(relative)
        if classification is not ObjectClassification.DATA:
            return HiddenObject(
                contract=contract, relative=relative, classification=classification
            )

        return self._locate(contract, relative)

    def _owner_of(self, bucket: str, key: str) -> TableContract | None:
        owners = [
            contract for contract in self._contracts if contract.contains(bucket, key)
        ]

        return max(
            owners, key=lambda contract: len(contract.location.prefix), default=None
        )

    @staticmethod
    def _locate(
        contract: TableContract, relative: str
    ) -> LocatedObject | MisplacedObject:
        try:
            partition = contract.layout.parse(relative)
        except LayoutMismatch as mismatch:
            return MisplacedObject(
                contract=contract, relative=relative, reason=str(mismatch)
            )

        return LocatedObject(contract=contract, relative=relative, partition=partition)

    def _index_by_identity(self) -> dict[tuple[str, str], TableContract]:
        index: dict[tuple[str, str], TableContract] = {}
        for contract in self._contracts:
            identity = (contract.database, contract.name)
            if identity in index:
                raise RegistryError(f"duplicate contract for {contract.qualified_name}")
            index[identity] = contract

        return index

    def _require_disjoint_locations(self) -> None:
        for first, second in combinations(self._contracts, 2):
            if locations_overlap(first.location, second.location):
                raise RegistryError(
                    f"locations overlap: {first.qualified_name} at "
                    f"{first.location.uri} and {second.qualified_name} at "
                    f"{second.location.uri}"
                )
