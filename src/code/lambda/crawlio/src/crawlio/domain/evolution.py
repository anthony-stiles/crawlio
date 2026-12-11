from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from types import MappingProxyType
from typing import Final

from crawlio.domain.file_format import FileFormat
from crawlio.domain.hive_types import (
    ArrayType,
    CharType,
    DecimalType,
    HiveType,
    MapType,
    NullType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.reader_compatibility import (
    UNKNOWN_READERS,
    CompatibilityVerdict,
    ReaderCompatibility,
    ReaderSet,
)
from crawlio.domain.schema import Column, Schema

INTEGER_RANK = {"tinyint": 0, "smallint": 1, "int": 2, "bigint": 3}
FLOATING_RANK = {"float": 0, "double": 1}
STRING = PrimitiveType("string")


class ResolutionMode(StrEnum):
    BY_NAME = "by_name"
    BY_POSITION = "by_position"


class ChangeKind(StrEnum):
    COLUMN_ADDED = "column_added"
    COLUMN_MISSING = "column_missing"
    FIELD_ADDED = "field_added"
    FIELD_MISSING = "field_missing"
    FIELD_CASE_MISMATCH = "field_case_mismatch"
    TYPE_WIDENED = "type_widened"
    TYPE_NARROWER_IN_FILE = "type_narrower_in_file"
    TYPE_CONFLICT = "type_conflict"
    POSITION_MISMATCH = "position_mismatch"

    @property
    def config_name(self) -> str:
        return CHANGE_KIND_CONFIG_NAMES[self]


CHANGE_KIND_CONFIG_NAMES: Final[Mapping[ChangeKind, str]] = {
    ChangeKind.COLUMN_ADDED: "columnAdded",
    ChangeKind.COLUMN_MISSING: "columnMissing",
    ChangeKind.FIELD_ADDED: "fieldAdded",
    ChangeKind.FIELD_MISSING: "fieldMissing",
    ChangeKind.FIELD_CASE_MISMATCH: "fieldCaseMismatch",
    ChangeKind.TYPE_WIDENED: "typeWidened",
    ChangeKind.TYPE_NARROWER_IN_FILE: "typeNarrowerInFile",
    ChangeKind.TYPE_CONFLICT: "typeConflict",
    ChangeKind.POSITION_MISMATCH: "positionMismatch",
}


class EvolutionAction(StrEnum):
    APPLY = "apply"
    PROPOSE = "propose"
    QUARANTINE = "quarantine"
    IGNORE = "ignore"


class EvolutionPreset(StrEnum):
    AUTO = "auto"
    ADDITIVE = "additive"
    MANUAL = "manual"
    STRICT = "strict"


class EvolutionOutcome(StrEnum):
    UNCHANGED = "unchanged"
    EVOLVE = "evolve"
    CREATE = "create"
    QUARANTINE = "quarantine"


class PolicyError(ValueError):
    pass


class EmptyBootstrapError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SchemaChange:
    kind: ChangeKind
    path: str
    catalog_type: HiveType | None = None
    observed_type: HiveType | None = None

    def describe(self) -> str:
        catalog = self.catalog_type.render() if self.catalog_type else "-"
        observed = self.observed_type.render() if self.observed_type else "-"

        return f"{self.kind.value} {self.path} ({catalog} -> {observed})"


@dataclass(frozen=True, slots=True)
class SchemaDiff:
    changes: tuple[SchemaChange, ...]


class Relation(Enum):
    SAME = "same"
    WIDER = "wider"
    NARROWER = "narrower"
    CONFLICT = "conflict"


class TypeLattice:
    def relation(self, catalog: HiveType, observed: HiveType) -> Relation:
        if catalog == observed:
            return Relation.SAME
        if isinstance(observed, NullType):
            return Relation.NARROWER
        if isinstance(catalog, PrimitiveType) and isinstance(observed, PrimitiveType):
            return self.rank_relation(catalog.name, observed.name)
        if isinstance(catalog, DecimalType) and isinstance(observed, DecimalType):
            return self.decimal_relation(catalog, observed)
        if self.is_text(catalog) and self.is_text(observed):
            return self.text_relation(catalog, observed)

        return Relation.CONFLICT

    @staticmethod
    def rank_relation(catalog: str, observed: str) -> Relation:
        for ranks in (INTEGER_RANK, FLOATING_RANK):
            if catalog in ranks and observed in ranks:
                return (
                    Relation.WIDER
                    if ranks[observed] > ranks[catalog]
                    else Relation.NARROWER
                )

        return Relation.CONFLICT

    @staticmethod
    def decimal_relation(catalog: DecimalType, observed: DecimalType) -> Relation:
        catalog_integral = catalog.precision - catalog.scale
        observed_integral = observed.precision - observed.scale
        if observed.scale >= catalog.scale and observed_integral >= catalog_integral:
            return Relation.WIDER
        if observed.scale <= catalog.scale and observed_integral <= catalog_integral:
            return Relation.NARROWER

        return Relation.CONFLICT

    @staticmethod
    def is_text(hive_type: HiveType) -> bool:
        return hive_type == STRING or isinstance(hive_type, CharType)

    @staticmethod
    def text_length(hive_type: HiveType) -> float:
        return hive_type.length if isinstance(hive_type, CharType) else float("inf")

    def text_relation(self, catalog: HiveType, observed: HiveType) -> Relation:
        return (
            Relation.WIDER
            if self.text_length(observed) > self.text_length(catalog)
            else Relation.NARROWER
        )


LATTICE = TypeLattice()


class SchemaComparator:
    def __init__(
        self,
        mode: ResolutionMode,
        *,
        lenient_string: bool = False,
        compare_names: bool = True,
    ) -> None:
        self.mode = mode
        self.lenient_string = lenient_string
        self.compare_names = compare_names

    def compare(self, catalog: Schema, observed: Schema) -> SchemaDiff:
        if self.mode is ResolutionMode.BY_POSITION:
            return SchemaDiff(tuple(self.compare_by_position(catalog, observed)))

        return SchemaDiff(tuple(self.compare_by_name(catalog, observed)))

    def compare_by_name(self, catalog: Schema, observed: Schema) -> list[SchemaChange]:
        changes: list[SchemaChange] = []
        for column in catalog.columns:
            match = observed.column(column.name)
            if match is not None:
                changes.extend(self.compare_types(column.name, column.type, match.type))
        changes.extend(
            self.column_additions(
                column
                for column in observed.columns
                if catalog.column(column.name) is None
            )
        )
        changes.extend(
            SchemaChange(ChangeKind.COLUMN_MISSING, column.name, column.type, None)
            for column in catalog.columns
            if observed.column(column.name) is None
        )

        return changes

    @staticmethod
    def column_additions(columns: Iterable[Column]) -> list[SchemaChange]:
        typed_columns = Schema(tuple(columns)).typed().columns

        return [
            SchemaChange(ChangeKind.COLUMN_ADDED, column.name, None, column.type)
            for column in typed_columns
        ]

    def compare_by_position(
        self, catalog: Schema, observed: Schema
    ) -> list[SchemaChange]:
        mismatches = self.position_mismatches(catalog, observed)
        if mismatches:
            return mismatches

        common = min(len(catalog.columns), len(observed.columns))
        changes = self.column_additions(observed.columns[common:])
        changes.extend(
            SchemaChange(ChangeKind.COLUMN_MISSING, column.name, column.type, None)
            for column in catalog.columns[common:]
        )

        return changes

    def position_mismatches(
        self, catalog: Schema, observed: Schema
    ) -> list[SchemaChange]:
        if not self.compare_names:
            return []

        return [
            SchemaChange(
                ChangeKind.POSITION_MISMATCH,
                catalog_column.name,
                catalog_column.type,
                observed_column.type,
            )
            for catalog_column, observed_column in zip(
                catalog.columns, observed.columns, strict=False
            )
            if catalog_column.name != observed_column.name
        ]

    def compare_types(
        self, path: str, catalog: HiveType, observed: HiveType
    ) -> list[SchemaChange]:
        if catalog == observed:
            return []
        if isinstance(catalog, StructType) and isinstance(observed, StructType):
            return self.compare_structs(path, catalog, observed)
        if isinstance(catalog, ArrayType) and isinstance(observed, ArrayType):
            return self.compare_types(
                f"{path}.element", catalog.element, observed.element
            )
        if isinstance(catalog, MapType) and isinstance(observed, MapType):
            return self.compare_types(
                f"{path}.key", catalog.key, observed.key
            ) + self.compare_types(f"{path}.value", catalog.value, observed.value)
        if self.lenient_string and catalog == STRING and self.is_scalar(observed):
            return []

        return [self.scalar_change(path, catalog, observed)]

    def compare_structs(
        self, path: str, catalog: StructType, observed: StructType
    ) -> list[SchemaChange]:
        changes: list[SchemaChange] = []
        for catalog_field in catalog.fields:
            match = observed.field(catalog_field.name)
            if match is not None:
                changes.extend(self.compare_field_pair(path, catalog_field, match))
        changes.extend(self.field_additions(path, catalog, observed))
        changes.extend(
            SchemaChange(
                ChangeKind.FIELD_MISSING,
                f"{path}.{catalog_field.name}",
                catalog_field.type,
                None,
            )
            for catalog_field in catalog.fields
            if observed.field(catalog_field.name) is None
        )

        return changes

    @staticmethod
    def field_additions(
        path: str, catalog: StructType, observed: StructType
    ) -> list[SchemaChange]:
        typed_fields = (
            observed_field.typed()
            for observed_field in observed.fields
            if catalog.field(observed_field.name) is None
        )

        return [
            SchemaChange(
                ChangeKind.FIELD_ADDED,
                f"{path}.{typed_field.name}",
                None,
                typed_field.type,
            )
            for typed_field in typed_fields
            if typed_field is not None
        ]

    def compare_field_pair(
        self, path: str, catalog_field: StructField, observed_field: StructField
    ) -> list[SchemaChange]:
        field_path = f"{path}.{catalog_field.name}"
        type_changes = self.compare_types(
            field_path, catalog_field.type, observed_field.type
        )
        if catalog_field.name == observed_field.name:
            return type_changes
        case_mismatch = SchemaChange(
            ChangeKind.FIELD_CASE_MISMATCH,
            field_path,
            catalog_field.type,
            observed_field.type,
        )

        return [case_mismatch, *type_changes]

    @staticmethod
    def is_scalar(hive_type: HiveType) -> bool:
        return isinstance(hive_type, (PrimitiveType, DecimalType, CharType))

    @staticmethod
    def scalar_change(path: str, catalog: HiveType, observed: HiveType) -> SchemaChange:
        relation = LATTICE.relation(catalog, observed)
        kind = {
            Relation.WIDER: ChangeKind.TYPE_WIDENED,
            Relation.NARROWER: ChangeKind.TYPE_NARROWER_IN_FILE,
        }.get(relation, ChangeKind.TYPE_CONFLICT)

        return SchemaChange(kind, path, catalog, observed)


MANUAL_ACTIONS: Mapping[ChangeKind, EvolutionAction] = {
    ChangeKind.COLUMN_ADDED: EvolutionAction.PROPOSE,
    ChangeKind.FIELD_ADDED: EvolutionAction.PROPOSE,
    ChangeKind.TYPE_WIDENED: EvolutionAction.PROPOSE,
    ChangeKind.TYPE_CONFLICT: EvolutionAction.QUARANTINE,
    ChangeKind.POSITION_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_CASE_MISMATCH: EvolutionAction.QUARANTINE,
    ChangeKind.COLUMN_MISSING: EvolutionAction.IGNORE,
    ChangeKind.FIELD_MISSING: EvolutionAction.IGNORE,
    ChangeKind.TYPE_NARROWER_IN_FILE: EvolutionAction.IGNORE,
}
ADDITIVE_ACTIONS: Mapping[ChangeKind, EvolutionAction] = {
    **MANUAL_ACTIONS,
    ChangeKind.COLUMN_ADDED: EvolutionAction.APPLY,
    ChangeKind.FIELD_ADDED: EvolutionAction.APPLY,
}
AUTO_ACTIONS: Mapping[ChangeKind, EvolutionAction] = {
    **ADDITIVE_ACTIONS,
    ChangeKind.TYPE_WIDENED: EvolutionAction.APPLY,
}
STRICT_ACTIONS: Mapping[ChangeKind, EvolutionAction] = {
    **MANUAL_ACTIONS,
    ChangeKind.COLUMN_ADDED: EvolutionAction.QUARANTINE,
    ChangeKind.FIELD_ADDED: EvolutionAction.QUARANTINE,
    ChangeKind.TYPE_WIDENED: EvolutionAction.QUARANTINE,
}
PRESET_ACTIONS: Mapping[EvolutionPreset, Mapping[ChangeKind, EvolutionAction]] = {
    EvolutionPreset.AUTO: AUTO_ACTIONS,
    EvolutionPreset.ADDITIVE: ADDITIVE_ACTIONS,
    EvolutionPreset.MANUAL: MANUAL_ACTIONS,
    EvolutionPreset.STRICT: STRICT_ACTIONS,
}
APPLICABLE_KINDS = frozenset(
    {ChangeKind.COLUMN_ADDED, ChangeKind.FIELD_ADDED, ChangeKind.TYPE_WIDENED}
)
READER_COMPATIBILITY = ReaderCompatibility()


@dataclass(frozen=True, slots=True)
class ResolvedChange:
    change: SchemaChange
    requested: EvolutionAction
    effective: EvolutionAction
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.requested is self.effective:
            self._require_no_reason()
        else:
            self._require_reason()

    def _require_reason(self) -> None:
        if self.reason is None or not self.reason.strip():
            raise PolicyError(
                f"{self.change.describe()}: {self.requested.value} became "
                f"{self.effective.value} without a reason"
            )

    def _require_no_reason(self) -> None:
        if self.reason is not None:
            raise PolicyError(
                f"{self.change.describe()}: {self.requested.value} was kept "
                f"but a reason was given"
            )


@dataclass(frozen=True, slots=True)
class EvolutionPolicy:
    overrides: Mapping[ChangeKind, EvolutionAction] = field(
        default_factory=dict, hash=False
    )
    bootstrap: bool = False
    preset: EvolutionPreset = EvolutionPreset.AUTO
    readers: ReaderSet = UNKNOWN_READERS

    def __post_init__(self) -> None:
        overrides = dict(self.overrides)
        for kind, action in overrides.items():
            if action is EvolutionAction.APPLY and kind not in APPLICABLE_KINDS:
                raise PolicyError(f"{kind.value} cannot be applied automatically")
        object.__setattr__(self, "overrides", MappingProxyType(overrides))

    @classmethod
    def from_preset(
        cls,
        preset: EvolutionPreset,
        overrides: Mapping[ChangeKind, EvolutionAction] | None = None,
        bootstrap: bool = False,
        readers: ReaderSet = UNKNOWN_READERS,
    ) -> EvolutionPolicy:
        return cls(overrides or {}, bootstrap, preset, readers)

    def action(self, kind: ChangeKind) -> EvolutionAction:
        return self.overrides.get(kind, PRESET_ACTIONS[self.preset][kind])

    def resolve(self, change: SchemaChange, storage: FileFormat) -> ResolvedChange:
        requested = self.action(change.kind)
        match change.kind, requested:
            case ChangeKind.TYPE_WIDENED, EvolutionAction.APPLY:
                return self.resolve_widening(change, storage)
            case (
                ChangeKind.TYPE_NARROWER_IN_FILE,
                EvolutionAction.IGNORE | EvolutionAction.PROPOSE,
            ):
                return self.resolve_narrower_in_file(change, storage, requested)
            case _:
                return ResolvedChange(change, requested, requested)

    def resolve_widening(
        self, change: SchemaChange, storage: FileFormat
    ) -> ResolvedChange:
        catalog_type, observed_type = self.types_of(change)
        verdict = self.reader_verdict(
            storage, file_type=catalog_type, table_type=observed_type
        )

        return self.resolve_with_verdict(
            change, EvolutionAction.APPLY, EvolutionAction.PROPOSE, verdict
        )

    def resolve_narrower_in_file(
        self, change: SchemaChange, storage: FileFormat, requested: EvolutionAction
    ) -> ResolvedChange:
        catalog_type, observed_type = self.types_of(change)
        verdict = self.reader_verdict(
            storage, file_type=observed_type, table_type=catalog_type
        )

        return self.resolve_with_verdict(
            change, requested, EvolutionAction.QUARANTINE, verdict
        )

    @staticmethod
    def types_of(change: SchemaChange) -> tuple[HiveType, HiveType]:
        if change.catalog_type is None or change.observed_type is None:
            raise PolicyError(
                f"{change.describe()}: reader safety needs both catalog and "
                f"observed types"
            )

        return change.catalog_type, change.observed_type

    def reader_verdict(
        self, storage: FileFormat, file_type: HiveType, table_type: HiveType
    ) -> CompatibilityVerdict:
        return READER_COMPATIBILITY.verdict(
            storage, file_type, table_type, self.readers
        )

    @staticmethod
    def resolve_with_verdict(
        change: SchemaChange,
        requested: EvolutionAction,
        unsafe_action: EvolutionAction,
        verdict: CompatibilityVerdict,
    ) -> ResolvedChange:
        if verdict.safe:
            return ResolvedChange(change, requested, requested)

        return ResolvedChange(change, requested, unsafe_action, verdict.reason)


@dataclass(frozen=True, slots=True)
class EvolutionDecision:
    outcome: EvolutionOutcome
    target: Schema | None
    applied: tuple[SchemaChange, ...] = ()
    proposed: tuple[SchemaChange, ...] = ()
    blocking: tuple[SchemaChange, ...] = ()
    ignored: tuple[SchemaChange, ...] = ()
    resolved: tuple[ResolvedChange, ...] = ()

    @property
    def registers_data(self) -> bool:
        return self.outcome is not EvolutionOutcome.QUARANTINE

    @property
    def changes_schema(self) -> bool:
        return self.outcome in (EvolutionOutcome.EVOLVE, EvolutionOutcome.CREATE)


class SchemaMerger:
    def merge(
        self, catalog: Schema, observed: Schema, applied: tuple[SchemaChange, ...]
    ) -> Schema:
        paths = {change.path for change in applied}
        merged = [
            self.merge_column(column, observed.column(column.name), paths)
            for column in catalog.columns
        ]
        additions = Schema(
            tuple(
                column
                for column in observed.columns
                if column.name in paths and catalog.column(column.name) is None
            )
        ).typed()

        return Schema(tuple(merged) + additions.columns)

    def merge_column(
        self, column: Column, match: Column | None, paths: set[str]
    ) -> Column:
        if match is None:
            return column

        return Column(
            column.name,
            self.merge_type(column.name, column.type, match.type, paths),
            column.comment,
        )

    def merge_type(
        self, path: str, catalog: HiveType, observed: HiveType, paths: set[str]
    ) -> HiveType:
        if isinstance(catalog, StructType) and isinstance(observed, StructType):
            return self.merge_struct(path, catalog, observed, paths)
        if isinstance(catalog, ArrayType) and isinstance(observed, ArrayType):
            return ArrayType(
                self.merge_type(
                    f"{path}.element", catalog.element, observed.element, paths
                )
            )
        if isinstance(catalog, MapType) and isinstance(observed, MapType):
            return MapType(
                self.merge_type(f"{path}.key", catalog.key, observed.key, paths),
                self.merge_type(f"{path}.value", catalog.value, observed.value, paths),
            )

        if path not in paths:
            return catalog
        typed = observed.typed()

        return catalog if typed is None else typed

    def merge_struct(
        self, path: str, catalog: StructType, observed: StructType, paths: set[str]
    ) -> StructType:
        merged: list[StructField] = []
        for catalog_field in catalog.fields:
            match = observed.field(catalog_field.name)
            field_type = (
                catalog_field.type
                if match is None
                else self.merge_type(
                    f"{path}.{catalog_field.name}",
                    catalog_field.type,
                    match.type,
                    paths,
                )
            )
            merged.append(StructField(catalog_field.name, field_type))
        merged.extend(self.added_fields(path, catalog, observed, paths))

        return StructType(tuple(merged))

    @staticmethod
    def added_fields(
        path: str, catalog: StructType, observed: StructType, paths: set[str]
    ) -> list[StructField]:
        added_fields = (
            observed_field
            for observed_field in observed.fields
            if f"{path}.{observed_field.name}" in paths
            and catalog.field(observed_field.name) is None
        )
        typed_fields = (added_field.typed() for added_field in added_fields)

        return [typed_field for typed_field in typed_fields if typed_field is not None]


class SchemaEvolver:
    def __init__(
        self,
        policy: EvolutionPolicy,
        storage: FileFormat,
        merger: SchemaMerger | None = None,
    ) -> None:
        self.policy = policy
        self.storage = storage
        self.merger = merger or SchemaMerger()

    def decide(
        self, catalog: Schema | None, observed: Schema, comparator: SchemaComparator
    ) -> EvolutionDecision:
        if catalog is None:
            return self.bootstrap(observed)
        resolved = tuple(
            self.policy.resolve(change, self.storage)
            for change in comparator.compare(catalog, observed).changes
        )
        applied = self.effectively(resolved, EvolutionAction.APPLY)
        proposed = self.effectively(resolved, EvolutionAction.PROPOSE)
        blocking = self.effectively(resolved, EvolutionAction.QUARANTINE)
        ignored = self.effectively(resolved, EvolutionAction.IGNORE)
        if blocking:
            return EvolutionDecision(
                EvolutionOutcome.QUARANTINE,
                catalog,
                (),
                proposed + applied,
                blocking,
                ignored,
                resolved,
            )
        if applied:
            target = self.merger.merge(catalog, observed, applied)

            return EvolutionDecision(
                EvolutionOutcome.EVOLVE,
                target,
                applied,
                proposed,
                (),
                ignored,
                resolved,
            )

        return EvolutionDecision(
            EvolutionOutcome.UNCHANGED, catalog, (), proposed, (), ignored, resolved
        )

    def bootstrap(self, observed: Schema) -> EvolutionDecision:
        if not self.policy.bootstrap:
            return EvolutionDecision(EvolutionOutcome.QUARANTINE, None)
        target = observed.typed()
        if not target.columns:
            raise EmptyBootstrapError(
                "the observed schema has no typed columns to create the table from"
            )

        return EvolutionDecision(EvolutionOutcome.CREATE, target)

    @staticmethod
    def effectively(
        resolved: tuple[ResolvedChange, ...], action: EvolutionAction
    ) -> tuple[SchemaChange, ...]:
        return tuple(item.change for item in resolved if item.effective is action)
