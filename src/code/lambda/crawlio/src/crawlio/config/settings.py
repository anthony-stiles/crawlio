from dataclasses import dataclass
from datetime import timedelta

from crawlio.config.document import (
    ChangeOverrides,
    CompatibilityConfig,
    DefaultsConfig,
    EvolutionConfig,
    InspectionConfig,
    PartitionKeyConfig,
    ReconcileConfig,
    TableConfig,
)
from crawlio.domain.contract import DEFAULT_INTEGRITY_MODE, IntegrityMode, TableMode
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
)
from crawlio.domain.file_format import InspectionLimits
from crawlio.domain.layout import PartitionKey, PartitionLayout
from crawlio.domain.reader_compatibility import ReaderSet

BUILT_IN_MODE = TableMode.ACTIVE.value
BUILT_IN_INTEGRITY = DEFAULT_INTEGRITY_MODE.value
BUILT_IN_TIMEZONE = "UTC"
BUILT_IN_EVOLUTION_PRESET = EvolutionPolicy().preset.value
BUILT_IN_BOOTSTRAP = False
BUILT_IN_INSPECTION = InspectionLimits()
BUILT_IN_REMOVAL_GRACE_SECONDS = 1800
BUILT_IN_RECONCILE_LOOKBACK_HOURS = 72

NO_EVOLUTION = EvolutionConfig()
NO_COMPATIBILITY = CompatibilityConfig()
NO_INSPECTION = InspectionConfig()
NO_RECONCILE = ReconcileConfig()

CHANGE_KINDS_BY_NAME = {kind.config_name: kind for kind in ChangeKind}


def first_present[Value](*candidates: Value | None, fallback: Value) -> Value:
    return next(
        (candidate for candidate in candidates if candidate is not None), fallback
    )


def evolution_overrides(
    overrides: ChangeOverrides,
) -> dict[ChangeKind, EvolutionAction]:
    return {
        CHANGE_KINDS_BY_NAME[name]: EvolutionAction(action)
        for name, action in overrides.items()
    }


@dataclass(frozen=True, slots=True)
class EffectiveSettings:
    table: TableConfig
    defaults: DefaultsConfig

    @property
    def database(self) -> str:
        return first_present(self.table.database, fallback=self.defaults.database)

    @property
    def mode(self) -> TableMode:
        return TableMode(
            first_present(self.table.mode, self.defaults.mode, fallback=BUILT_IN_MODE)
        )

    @property
    def integrity(self) -> IntegrityMode:
        return IntegrityMode(
            first_present(
                self.table.integrity,
                self.defaults.integrity,
                fallback=BUILT_IN_INTEGRITY,
            )
        )

    @property
    def timezone(self) -> str:
        return first_present(
            self.table.timezone, self.defaults.timezone, fallback=BUILT_IN_TIMEZONE
        )

    @property
    def partition_keys(self) -> tuple[PartitionKeyConfig, ...]:
        return first_present(
            self.table.partition_keys, self.defaults.partition_keys, fallback=()
        )

    @property
    def layout(self) -> PartitionLayout:
        return PartitionLayout(
            tuple(
                PartitionKey(key.name, key.segment, key.pattern)
                for key in self.partition_keys
            )
        )

    @property
    def partition_index_name(self) -> str | None:
        index = first_present(
            self.table.partition_index, self.defaults.partition_index, fallback=None
        )

        return None if index is None else index.name

    @property
    def evolution(self) -> EvolutionPolicy:
        table = first_present(self.table.evolution, fallback=NO_EVOLUTION)
        defaults = first_present(self.defaults.evolution, fallback=NO_EVOLUTION)
        preset = first_present(
            table.preset, defaults.preset, fallback=BUILT_IN_EVOLUTION_PRESET
        )
        overrides = first_present(table.overrides, defaults.overrides, fallback={})

        return EvolutionPolicy.from_preset(
            EvolutionPreset(preset),
            overrides=evolution_overrides(overrides),
            bootstrap=first_present(
                table.bootstrap, defaults.bootstrap, fallback=BUILT_IN_BOOTSTRAP
            ),
            readers=self.readers,
        )

    @property
    def readers(self) -> ReaderSet:
        table = first_present(self.table.compatibility, fallback=NO_COMPATIBILITY)
        defaults = first_present(self.defaults.compatibility, fallback=NO_COMPATIBILITY)
        names = first_present(table.readers, defaults.readers, fallback=None)

        if names is None:
            return ReaderSet.unknown()

        return ReaderSet.from_names(names)

    @property
    def inspection(self) -> InspectionLimits:
        table = first_present(self.table.inspection, fallback=NO_INSPECTION)
        defaults = first_present(self.defaults.inspection, fallback=NO_INSPECTION)

        return InspectionLimits(
            parquet_tail_bytes=first_present(
                table.parquet_tail_bytes,
                defaults.parquet_tail_bytes,
                fallback=BUILT_IN_INSPECTION.parquet_tail_bytes,
            ),
            text_head_bytes=first_present(
                table.text_head_bytes,
                defaults.text_head_bytes,
                fallback=BUILT_IN_INSPECTION.text_head_bytes,
            ),
            exact_count_max_bytes=first_present(
                table.exact_count_max_bytes,
                defaults.exact_count_max_bytes,
                fallback=BUILT_IN_INSPECTION.exact_count_max_bytes,
            ),
        )

    @property
    def removal_grace(self) -> timedelta:
        return timedelta(
            seconds=first_present(
                self.table.removal_grace_seconds,
                self.defaults.removal_grace_seconds,
                fallback=BUILT_IN_REMOVAL_GRACE_SECONDS,
            )
        )

    @property
    def reconcile_lookback(self) -> timedelta:
        table = first_present(self.table.reconcile, fallback=NO_RECONCILE)
        defaults = first_present(self.defaults.reconcile, fallback=NO_RECONCILE)

        return timedelta(
            hours=first_present(
                table.lookback_hours,
                defaults.lookback_hours,
                fallback=BUILT_IN_RECONCILE_LOOKBACK_HOURS,
            )
        )
