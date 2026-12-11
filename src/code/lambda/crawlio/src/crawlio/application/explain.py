from dataclasses import dataclass, replace

from crawlio.application.evolution_decider import EvolutionDecider
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.object_integrity import ObjectIntegrity
from crawlio.application.object_lookup import ObjectLookup
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.config.registry import (
    ContractRegistry,
    ExcludedObject,
    HiddenObject,
    LocatedObject,
    MisplacedObject,
    ResolutionKind,
    UntrackedObject,
)
from crawlio.domain.catalog import PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import RejectionReason
from crawlio.domain.evolution import EvolutionOutcome, SchemaChange
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.storage_formats import StorageFormats
from crawlio.formats.inspection import InspectionError, InspectionResult
from crawlio.ports.byte_source import ObjectGenerationChanged, ObjectRemoved
from crawlio.ports.object_store import ObjectStore

_PARTITION_SEPARATOR = "/"
_COLUMN_SEPARATOR = ", "
_CHANGED_WHILE_EXPLAINED = (ObjectRemoved, ObjectGenerationChanged)


class ExplainError(ValueError):
    pass


def _table_ref_of(contract: TableContract) -> TableRef:
    return TableRef(contract.database, contract.name)


def _optional_line(label: str, text: str | None) -> tuple[str, ...]:
    return () if text is None else (f"{label}: {text}",)


def _change_lines(prefix: str, changes: tuple[SchemaChange, ...]) -> tuple[str, ...]:
    return tuple(f"{prefix}: {change.describe()}" for change in changes)


@dataclass(frozen=True, slots=True)
class Explanation:
    key: ObjectKey
    resolution: ResolutionKind
    table: TableRef | None = None
    partition: PartitionValues | None = None
    reason: str | None = None
    observed: Schema | None = None
    record_count: RecordCount | None = None
    catalog_fingerprint: str | None = None
    observed_fingerprint: str | None = None
    decision: EvolutionOutcome | None = None
    applied: tuple[SchemaChange, ...] = ()
    proposed: tuple[SchemaChange, ...] = ()
    blocking: tuple[SchemaChange, ...] = ()
    ignored: tuple[SchemaChange, ...] = ()
    owned: bool | None = None

    def lines(self) -> tuple[str, ...]:
        return (
            *self._location_lines(),
            *self._observation_lines(),
            *self._decision_lines(),
            *self._ownership_lines(),
        )

    def _location_lines(self) -> tuple[str, ...]:
        return (
            f"object: {self.key.uri}",
            f"resolution: {self.resolution.value}",
            *_optional_line("table", self._table_text()),
            *_optional_line("partition", self._partition_text()),
            *_optional_line("reason", self.reason),
        )

    def _observation_lines(self) -> tuple[str, ...]:
        return (
            *_optional_line("observed", self._observed_text()),
            *_optional_line("records", self._record_count_text()),
        )

    def _decision_lines(self) -> tuple[str, ...]:
        return (
            *_optional_line("decision", self._decision_text()),
            *_change_lines("+ applied", self.applied),
            *_change_lines("~ proposed", self.proposed),
            *_change_lines("! blocking", self.blocking),
            *_change_lines("- ignored", self.ignored),
        )

    def _ownership_lines(self) -> tuple[str, ...]:
        return ("owned: no",) if self.owned is False else ()

    def _table_text(self) -> str | None:
        return None if self.table is None else self.table.qualified_name

    def _partition_text(self) -> str | None:
        if not self.partition:
            return None

        return _PARTITION_SEPARATOR.join(self.partition)

    def _observed_text(self) -> str | None:
        if self.observed is None:
            return None

        return _COLUMN_SEPARATOR.join(
            f"{column.name} {column.type.render()}" for column in self.observed.columns
        )

    def _record_count_text(self) -> str | None:
        if self.record_count is None:
            return None
        if self.record_count.value is None:
            return self.record_count.quality.value

        return f"{self.record_count.value} ({self.record_count.quality.value})"

    def _decision_text(self) -> str | None:
        return None if self.decision is None else self.decision.value


class Explainer:
    def __init__(
        self,
        registry: ContractRegistry,
        objects: ObjectStore,
        inspectors: InspectorFactory,
        catalog: OwnedCatalog,
        storage_formats: StorageFormats | None = None,
    ) -> None:
        self._registry = registry
        self._lookup = ObjectLookup(objects)
        self._integrity = ObjectIntegrity(objects, inspectors)
        self._catalog = catalog
        self._decider = EvolutionDecider(storage_formats)

    def explain(self, key: ObjectKey) -> Explanation:
        resolution = self._registry.resolve(key.bucket, key.key)
        if not isinstance(resolution, LocatedObject):
            return self._explain_unlocated(key, resolution)
        version = self._find_version(key, resolution)

        return self._explain_located(version, resolution)

    @staticmethod
    def _explain_unlocated(
        key: ObjectKey,
        resolution: UntrackedObject | ExcludedObject | HiddenObject | MisplacedObject,
    ) -> Explanation:
        if isinstance(resolution, UntrackedObject):
            return Explanation(key, resolution.kind)
        reason = resolution.reason if isinstance(resolution, MisplacedObject) else None

        return Explanation(
            key, resolution.kind, _table_ref_of(resolution.contract), reason=reason
        )

    def _find_version(self, key: ObjectKey, located: LocatedObject) -> ObjectVersion:
        version = self._lookup.find(key, located)
        if version is None:
            raise ExplainError(f"{key.uri} was not found in the object store")

        return version

    def _explain_located(
        self, version: ObjectVersion, located: LocatedObject
    ) -> Explanation:
        contract = located.contract
        explanation = Explanation(
            key=version.key,
            resolution=located.kind,
            table=_table_ref_of(contract),
            partition=located.partition.values,
        )
        try:
            inspection = self._inspect(contract, version)
        except InspectionError as error:
            return replace(explanation, reason=str(error))
        except _CHANGED_WHILE_EXPLAINED as error:
            raise ExplainError(
                f"{version.key.uri} changed while it was being explained"
            ) from error

        return self._decided(explanation, contract, inspection)

    def _inspect(
        self, contract: TableContract, version: ObjectVersion
    ) -> InspectionResult:
        identified = self._integrity.identify(contract, version)
        if self._integrity.lacks_checksum(contract, identified):
            raise InspectionError(RejectionReason.CHECKSUM_MISSING.value)

        return self._integrity.inspect(contract, identified)

    def _decided(
        self,
        explanation: Explanation,
        contract: TableContract,
        inspection: InspectionResult,
    ) -> Explanation:
        table = self._catalog.get_table(_table_ref_of(contract))
        evidence = self._decider.project(contract, inspection.schema)
        decision = self._decider.decide(contract, table, evidence)

        return replace(
            self._observed(explanation, inspection),
            catalog_fingerprint=None if table is None else table.schema.fingerprint(),
            decision=decision.outcome,
            applied=decision.applied,
            proposed=decision.proposed,
            blocking=decision.blocking,
            ignored=decision.ignored,
            owned=None if table is None else table.is_owned_by(contract.deployment),
        )

    @staticmethod
    def _observed(
        explanation: Explanation, inspection: InspectionResult
    ) -> Explanation:
        return replace(
            explanation,
            observed=inspection.schema,
            record_count=inspection.record_count,
            observed_fingerprint=inspection.schema.fingerprint(),
        )
