from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from crawlio.application.inspector_factory import InspectorFactory
from crawlio.domain.contract import IntegrityMode, TableContract
from crawlio.domain.identity import ObjectVersion
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.ports.byte_source import ByteSource, ObjectGenerationChanged
from crawlio.ports.object_store import ObjectStore


@dataclass(frozen=True, slots=True)
class FencedInspection:
    result: InspectionResult
    last_modified: datetime | None


class FencedRejection(InspectionError):
    def __init__(
        self, rejection: InspectionError, last_modified: datetime | None
    ) -> None:
        super().__init__(*rejection.args)
        self.last_modified = last_modified


class ObjectIntegrity:
    def __init__(self, objects: ObjectStore, inspectors: InspectorFactory) -> None:
        self._objects = objects
        self._inspectors = inspectors

    def identify(
        self, contract: TableContract, version: ObjectVersion
    ) -> ObjectVersion:
        if not self._demands_checksum(contract):
            return version

        return self._objects.head(version, with_checksum=True)

    def lacks_checksum(self, contract: TableContract, version: ObjectVersion) -> bool:
        return self._demands_checksum(contract) and version.checksum is None

    def inspect(
        self, contract: TableContract, version: ObjectVersion
    ) -> InspectionResult:
        return self._inspect_pinned(contract, version, self._read)

    def inspect_fenced(
        self, contract: TableContract, version: ObjectVersion
    ) -> FencedInspection:
        return self._inspect_pinned(contract, version, self._read_fenced)

    def _inspect_pinned[Outcome](
        self,
        contract: TableContract,
        version: ObjectVersion,
        read: Callable[[TableContract, ObjectVersion], Outcome],
    ) -> Outcome:
        if not self._demands_checksum(contract):
            return read(contract, version)
        try:
            outcome = read(contract, version)
        except InspectionError:
            self._require_unchanged(version)
            raise
        self._require_unchanged(version)

        return outcome

    def _read(
        self, contract: TableContract, version: ObjectVersion
    ) -> InspectionResult:
        return self._inspect_source(contract, self._objects.open(version))

    def _read_fenced(
        self, contract: TableContract, version: ObjectVersion
    ) -> FencedInspection:
        source = self._objects.open(version)
        try:
            result = self._inspect_source(contract, source)
        except InspectionError as rejection:
            last_modified = self._last_modified(contract, version, source)
            raise FencedRejection(rejection, last_modified) from rejection

        return FencedInspection(result, self._last_modified(contract, version, source))

    def _inspect_source(
        self, contract: TableContract, source: ByteSource
    ) -> InspectionResult:
        return self._inspectors.for_contract(contract).inspect(source)

    def _last_modified(
        self, contract: TableContract, version: ObjectVersion, source: ByteSource
    ) -> datetime | None:
        if self._demands_checksum(contract):
            return version.last_modified

        return source.last_modified or version.last_modified

    def _require_unchanged(self, version: ObjectVersion) -> None:
        after = self._objects.head(version, with_checksum=True)
        if after.checksum != version.checksum:
            raise ObjectGenerationChanged(version.key.key, version.generation)

    @staticmethod
    def _demands_checksum(contract: TableContract) -> bool:
        return contract.integrity is IntegrityMode.SHA256
