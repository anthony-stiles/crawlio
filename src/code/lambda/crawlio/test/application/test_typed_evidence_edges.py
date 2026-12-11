from dataclasses import replace

import pytest
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable, NewTable
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import SchemaChanged, SchemaQuarantined
from crawlio.domain.evolution import EvolutionOutcome, EvolutionPolicy
from crawlio.domain.file_format import CsvFormat, FileFormat, JsonFormat, ParquetFormat
from crawlio.domain.hive_types import NULL_TYPE, ArrayType, MapType
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.ports.catalog import Catalog

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    REGION_LAYOUT,
    SHADOW_DATABASE,
    STRICT,
    table_contract,
    table_ref_of,
)
from .landing_fixtures import parameters_without_stamp
from .schema_committer_fixtures import (
    CrashingCatalog,
    DelegatingCatalog,
    RecordingStateStore,
    RivalWinsCatalog,
    SimulatedCrash,
)
from .typed_evidence_fixtures import (
    ALL_VOID,
    AUTO,
    BIGINT,
    DETAIL_CHANGES_APPLIED,
    DETAIL_ONLY_SCHEMA,
    DETAIL_TYPED,
    DETAIL_WITH_VOID,
    INT,
    INVENTORY_WITH_QUANTITY_AND_VOID,
    MANUAL_BOOTSTRAP,
    MIXED_OBSERVATION,
    MIXED_TYPED,
    STRING,
    Scene,
    has_bottom,
    region_contract,
    schema_of,
    struct_of,
    void_column,
)

MID_VOID = Schema(
    (Column.of("id", "bigint"), void_column("note"), Column.of("name", "string"))
)
TRAILING_VOID = Schema(
    (Column.of("id", "bigint"), Column.of("name", "string"), void_column("memo"))
)
TRAILING_VOID_WITH_QUANTITY = Schema(
    (
        Column.of("id", "bigint"),
        Column.of("name", "string"),
        Column.of("quantity", "int"),
        void_column("memo"),
    )
)
ID_ONLY = schema_of(id=BIGINT)

NESTED_SHAPES = [
    pytest.param(
        schema_of(
            id=BIGINT,
            deep=struct_of(
                a=struct_of(
                    b=ArrayType(
                        struct_of(
                            c=MapType(STRING, struct_of(d=NULL_TYPE, e=INT)),
                            f=NULL_TYPE,
                        )
                    ),
                    g=NULL_TYPE,
                ),
                h=STRING,
            ),
        ),
        schema_of(
            id=BIGINT,
            deep=struct_of(
                a=struct_of(
                    b=ArrayType(struct_of(c=MapType(STRING, struct_of(e=INT))))
                ),
                h=STRING,
            ),
        ),
        id="void-at-every-depth",
    ),
    pytest.param(
        schema_of(id=BIGINT, detail=struct_of(m=MapType(NULL_TYPE, INT), k=STRING)),
        schema_of(id=BIGINT, detail=struct_of(k=STRING)),
        id="map-with-void-key-inside-struct",
    ),
    pytest.param(
        schema_of(
            id=BIGINT,
            lines=ArrayType(struct_of(z=NULL_TYPE, b=INT, y=NULL_TYPE, a=STRING)),
        ),
        schema_of(id=BIGINT, lines=ArrayType(struct_of(b=INT, a=STRING))),
        id="interleaved-void-fields-in-array-struct",
    ),
    pytest.param(
        schema_of(
            id=BIGINT,
            attrs=MapType(STRING, ArrayType(struct_of(x=NULL_TYPE, y=INT))),
        ),
        schema_of(id=BIGINT, attrs=MapType(STRING, ArrayType(struct_of(y=INT)))),
        id="map-of-array-of-struct",
    ),
    pytest.param(
        schema_of(
            id=BIGINT,
            detail=struct_of(x=struct_of(y=NULL_TYPE), z=ArrayType(NULL_TYPE)),
            name=STRING,
        ),
        schema_of(id=BIGINT, name=STRING),
        id="struct-of-void-descendants-next-to-typed-column",
    ),
]
DROPPED_SHAPES = [
    pytest.param(
        schema_of(id=BIGINT, grid=ArrayType(ArrayType(NULL_TYPE))),
        id="array-of-array-of-void",
    ),
    pytest.param(
        schema_of(id=BIGINT, rows=ArrayType(MapType(STRING, NULL_TYPE))),
        id="array-of-map-to-void",
    ),
    pytest.param(
        schema_of(id=BIGINT, attrs=MapType(NULL_TYPE, INT)),
        id="map-with-void-key",
    ),
]
PARQUET = ParquetFormat()
CSV = CsvFormat()
JSON = JsonFormat()
FORMATS = [
    pytest.param(PARQUET, id="parquet"),
    pytest.param(CSV, id="csv"),
    pytest.param(JSON, id="json"),
]
BY_NAME_FORMATS = [FORMATS[0], FORMATS[2]]
CREATING_EVIDENCE = [
    pytest.param(PARQUET, MID_VOID, id="mid-void-parquet"),
    pytest.param(JSON, MID_VOID, id="mid-void-json"),
    pytest.param(PARQUET, TRAILING_VOID, id="trailing-void-parquet"),
    pytest.param(CSV, TRAILING_VOID, id="trailing-void-csv"),
    pytest.param(JSON, TRAILING_VOID, id="trailing-void-json"),
]
POLICIES_OF_PRESETS = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
    pytest.param(AUTO, id="auto"),
]
VOID_OVER_TYPED_COLUMNS = [
    pytest.param(
        schema_of(id=BIGINT, name=STRING),
        schema_of(id=BIGINT, name=NULL_TYPE),
        id="whole-column",
    ),
    pytest.param(
        schema_of(id=BIGINT, lines=ArrayType(struct_of(sku=STRING))),
        schema_of(id=BIGINT, lines=ArrayType(NULL_TYPE)),
        id="array-element",
    ),
    pytest.param(
        schema_of(id=BIGINT, detail=struct_of(a=STRING, b=INT)),
        schema_of(id=BIGINT, detail=struct_of(a=STRING, b=NULL_TYPE)),
        id="struct-field",
    ),
    pytest.param(
        schema_of(id=BIGINT, attrs=MapType(STRING, INT)),
        schema_of(id=BIGINT, attrs=MapType(STRING, NULL_TYPE)),
        id="map-value",
    ),
]
OUTCOME_ACTED_ON = {
    CommitDecision.CREATED: EvolutionOutcome.CREATE,
    CommitDecision.EVOLVED: EvolutionOutcome.EVOLVE,
    CommitDecision.QUARANTINED: EvolutionOutcome.QUARANTINE,
    CommitDecision.TABLE_MISSING: EvolutionOutcome.QUARANTINE,
    CommitDecision.PROPOSED: EvolutionOutcome.UNCHANGED,
    CommitDecision.UNCHANGED: EvolutionOutcome.UNCHANGED,
}


class CreationCrashingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog, writes_before_crashing: bool) -> None:
        super().__init__(inner)
        self._writes_before_crashing = writes_before_crashing

    def create_table(self, table: NewTable, *, change_id: str | None = None) -> None:
        if self._writes_before_crashing:
            super().create_table(table, change_id=change_id)
        raise SimulatedCrash


class ContractScene(Scene):
    def __init__(self, contract: TableContract) -> None:
        super().__init__(contract.evolution)
        self.contract = contract
        self.ref = table_ref_of(contract)
        self.sample = self.put("part-0.parquet")
        self.state = RecordingStateStore(self.lake.state)
        self.start_new_invocation()

    def start_new_invocation(self, catalog: Catalog | None = None) -> None:
        owned = (
            self.lake.owned if catalog is None else OwnedCatalog(catalog, DEPLOYMENT)
        )
        self.tables = TableCache(owned)
        self.committer = SchemaCommitter(
            owned, self.tables, self.state, self.lake.archive, self.lake.clock
        )

    def crash_during(self, observed: Schema, catalog: Catalog) -> None:
        self.start_new_invocation(catalog)
        with pytest.raises(SimulatedCrash):
            self.commit(observed)
        self.start_new_invocation()

    def create_contract_table(self, schema: Schema) -> CatalogTable:
        self.lake.catalog.create_table(
            StorageFormats().new_table(self.contract, schema)
        )
        table = self.table()
        assert table is not None

        return table

    def commit_in_new_invocation(self, observed: Schema) -> SchemaCommit:
        self.start_new_invocation()

        return self.commit(observed)

    def written_table(self) -> CatalogTable:
        table = self.table()
        assert table is not None

        return table


def scene_of(policy: EvolutionPolicy) -> ContractScene:
    return ContractScene(region_contract(policy))


def format_scene(file_format: FileFormat, policy: EvolutionPolicy) -> ContractScene:
    return ContractScene(
        table_contract(
            layout=REGION_LAYOUT,
            evolution=policy,
            file_format=file_format,
            baseline=INVENTORY_SCHEMA,
        )
    )


def definition_of(table: CatalogTable) -> tuple[object, ...]:
    return (
        table.storage_format,
        parameters_without_stamp(table.parameters),
        table.schema,
        table.partition_keys,
        table.location,
    )


def schema_changed_events_of(result: SchemaCommit) -> list[SchemaChanged]:
    return [event for event in result.events if isinstance(event, SchemaChanged)]


class TestBootstrapOfNestedVoid:
    @pytest.mark.parametrize(("observed", "written"), [*NESTED_SHAPES])
    def test_creates_describes_and_remembers_exactly_the_typed_schema(
        self, observed: Schema, written: Schema
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)

        result = scene.commit(observed)

        assert result.decision is CommitDecision.CREATED
        assert scene.written_table().schema == written
        assert not has_bottom(scene.written_table().schema)
        assert result.events == (scene.bootstrap_event(observed, written),)
        assert scene.changes() == [scene.applying_bootstrap(observed, written)]
        assert scene.remembered(written) == written
        assert scene.remembered(observed) is None

    @pytest.mark.parametrize(("observed", "written"), [*NESTED_SHAPES])
    def test_finds_the_same_evidence_unchanged_once_the_bootstrap_was_delivered(
        self, observed: Schema, written: Schema
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.confirm(scene.commit(observed))

        result = scene.commit_in_new_invocation(observed)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()
        assert scene.written_table().schema == written

    @pytest.mark.parametrize("observed", DROPPED_SHAPES)
    def test_creates_the_typed_columns_when_the_other_shapes_hold_only_void(
        self, observed: Schema
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)

        result = scene.commit(observed)

        assert result.decision is CommitDecision.CREATED
        assert scene.written_table().schema == ID_ONLY
        assert result.events == (scene.bootstrap_event(observed, ID_ONLY),)


class TestEvolutionOfNestedVoid:
    @pytest.mark.parametrize(("observed", "written"), [*NESTED_SHAPES])
    def test_adds_the_typed_parts_only_and_settles_afterwards(
        self, observed: Schema, written: Schema
    ) -> None:
        scene = scene_of(ADDITIVE)
        scene.create_table(ID_ONLY)

        result = scene.commit(observed)
        scene.confirm(result)
        settled = scene.commit_in_new_invocation(observed)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == written
        assert not has_bottom(scene.written_table().schema)
        assert scene.remembered(written) == written
        assert scene.remembered(observed) is None
        assert settled.decision is CommitDecision.UNCHANGED
        assert [record.status for record in scene.changes()] == [ChangeStatus.APPLIED]

    @pytest.mark.parametrize("observed", DROPPED_SHAPES)
    def test_leaves_the_table_alone_when_the_new_shapes_hold_only_void(
        self, observed: Schema
    ) -> None:
        scene = scene_of(ADDITIVE)
        before = scene.create_table(ID_ONLY)

        result = scene.commit(observed)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.changes() == []
        assert scene.state.writes == []


class TestBootstrapAcrossFileFormats:
    @pytest.mark.parametrize("file_format", FORMATS)
    def test_defines_the_same_table_as_typed_only_evidence_would(
        self, file_format: FileFormat
    ) -> None:
        with_void = format_scene(file_format, ADDITIVE_BOOTSTRAP)
        typed_only = format_scene(file_format, ADDITIVE_BOOTSTRAP)

        with_void.commit(MIXED_OBSERVATION)
        typed_only.commit(MIXED_TYPED)

        assert definition_of(with_void.written_table()) == definition_of(
            typed_only.written_table()
        )
        assert with_void.written_table().schema == MIXED_TYPED

    def test_lists_only_the_typed_columns_as_json_paths(self) -> None:
        scene = format_scene(JsonFormat(), ADDITIVE_BOOTSTRAP)

        scene.commit(MIXED_OBSERVATION)

        assert scene.written_table().storage_format.serde_parameters == {
            "paths": "id,detail,lines,attrs"
        }

    def test_lists_only_the_typed_columns_as_json_paths_after_an_evolution(
        self,
    ) -> None:
        scene = format_scene(JsonFormat(), ADDITIVE)
        scene.create_contract_table(INVENTORY_SCHEMA)

        result = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == INVENTORY_WITH_QUANTITY
        assert scene.written_table().storage_format.serde_parameters == {
            "paths": "id,name,quantity"
        }

    def test_adds_the_typed_column_before_a_trailing_void_column_of_a_csv(
        self,
    ) -> None:
        scene = format_scene(CsvFormat(), ADDITIVE)
        scene.create_contract_table(INVENTORY_SCHEMA)

        result = scene.commit(TRAILING_VOID_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == INVENTORY_WITH_QUANTITY
        assert not has_bottom(scene.written_table().schema)

    @pytest.mark.parametrize("file_format", FORMATS)
    def test_leaves_an_existing_table_unchanged_for_evidence_without_typed_columns(
        self, file_format: FileFormat
    ) -> None:
        scene = format_scene(file_format, ADDITIVE_BOOTSTRAP)
        before = scene.create_contract_table(INVENTORY_SCHEMA)

        result = scene.commit(ALL_VOID)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.state.writes == []

    @pytest.mark.parametrize("file_format", FORMATS)
    def test_announces_a_missing_table_for_evidence_without_typed_columns(
        self, file_format: FileFormat
    ) -> None:
        scene = format_scene(file_format, ADDITIVE_BOOTSTRAP)

        result = scene.commit(ALL_VOID)

        assert result == SchemaCommit(
            CommitDecision.TABLE_MISSING, None, (scene.announcement_for(scene.sample),)
        )
        assert scene.table() is None

    @pytest.mark.parametrize(("file_format", "observed"), CREATING_EVIDENCE)
    def test_finds_the_evidence_a_table_was_created_from_unchanged_in_a_later_run(
        self, file_format: FileFormat, observed: Schema
    ) -> None:
        scene = format_scene(file_format, ADDITIVE_BOOTSTRAP)
        scene.confirm(scene.commit(observed))

        result = scene.commit_in_new_invocation(observed)

        assert result.decision is CommitDecision.UNCHANGED
        assert result.events == ()

    @pytest.mark.parametrize("file_format", BY_NAME_FORMATS)
    def test_finds_typed_evidence_unchanged_once_a_void_column_vanishes(
        self, file_format: FileFormat
    ) -> None:
        scene = format_scene(file_format, ADDITIVE_BOOTSTRAP)
        scene.confirm(scene.commit(MID_VOID))

        result = scene.commit_in_new_invocation(INVENTORY_SCHEMA)

        assert result.decision is CommitDecision.UNCHANGED


class TestBootstrapReplayAfterACrash:
    @pytest.mark.parametrize(
        ("observed", "written"),
        [
            pytest.param(MIXED_OBSERVATION, MIXED_TYPED, id="mixed"),
            pytest.param(MID_VOID, INVENTORY_SCHEMA, id="mid-void"),
            *NESTED_SHAPES,
        ],
    )
    def test_replays_the_typed_bootstrap_when_the_crash_followed_the_creation(
        self, observed: Schema, written: Schema
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.crash_during(observed, CreationCrashingCatalog(scene.lake.catalog, True))

        result = scene.commit(observed)

        assert result.decision is CommitDecision.CREATED
        assert result.table == scene.table()
        assert scene.written_table().schema == written
        assert result.events == (scene.bootstrap_event(observed, written),)
        assert scene.changes() == [scene.applying_bootstrap(observed, written)]
        assert scene.remembered(written) == written
        assert scene.remembered(observed) is None

    def test_replays_the_same_bootstrap_in_every_invocation_until_delivered(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.crash_during(
            MIXED_OBSERVATION, CreationCrashingCatalog(scene.lake.catalog, True)
        )
        first = scene.commit_in_new_invocation(MIXED_OBSERVATION)
        scene.state.forget_calls()

        second = scene.commit_in_new_invocation(MIXED_OBSERVATION)

        assert second == first
        assert scene.state.writes == []
        assert scene.changes() == [
            scene.applying_bootstrap(MIXED_OBSERVATION, MIXED_TYPED)
        ]

    @pytest.mark.parametrize(
        "new_invocation", [False, True], ids=["same-invocation", "new-invocation"]
    )
    def test_settles_the_replayed_bootstrap_once_it_was_delivered(
        self, new_invocation: bool
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.crash_during(
            MIXED_OBSERVATION, CreationCrashingCatalog(scene.lake.catalog, True)
        )
        scene.confirm(scene.commit(MIXED_OBSERVATION))

        result = (
            scene.commit_in_new_invocation(MIXED_OBSERVATION)
            if new_invocation
            else scene.commit(MIXED_OBSERVATION)
        )

        assert result.decision is CommitDecision.UNCHANGED
        assert [record.status for record in scene.changes()] == [ChangeStatus.APPLIED]

    def test_completes_the_creation_when_the_crash_preceded_it(self) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.crash_during(
            MIXED_OBSERVATION, CreationCrashingCatalog(scene.lake.catalog, False)
        )
        interrupted = scene.changes()
        table_after_crash = scene.table()

        result = scene.commit(MIXED_OBSERVATION)

        assert table_after_crash is None
        assert interrupted == [scene.applying_bootstrap(MIXED_OBSERVATION, MIXED_TYPED)]
        assert result.decision is CommitDecision.CREATED
        assert scene.written_table().schema == MIXED_TYPED
        assert result.events == (scene.bootstrap_event(MIXED_OBSERVATION, MIXED_TYPED),)
        assert scene.changes() == interrupted
        assert scene.remembered(MIXED_TYPED) == MIXED_TYPED


class TestEvolutionReplayAfterACrash:
    def test_replays_the_typed_evolution_when_the_crash_followed_the_update(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE)
        before = scene.create_table(DETAIL_ONLY_SCHEMA)
        scene.crash_during(DETAIL_WITH_VOID, CrashingCatalog(scene.lake.catalog, True))

        result = scene.commit(DETAIL_WITH_VOID)

        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == DETAIL_TYPED
        assert result.events == (
            scene.ingest_event(
                DETAIL_WITH_VOID, before, DETAIL_CHANGES_APPLIED, DETAIL_TYPED
            ),
        )
        assert scene.remembered(DETAIL_TYPED) == DETAIL_TYPED
        assert scene.remembered(DETAIL_WITH_VOID) is None

    def test_applies_the_typed_target_when_the_crash_preceded_the_update(self) -> None:
        scene = scene_of(ADDITIVE)
        before = scene.create_table(DETAIL_ONLY_SCHEMA)
        scene.crash_during(DETAIL_WITH_VOID, CrashingCatalog(scene.lake.catalog, False))
        interrupted = scene.changes()

        result = scene.commit(DETAIL_WITH_VOID)

        expected = scene.applying_evolution(
            DETAIL_WITH_VOID, before, DETAIL_CHANGES_APPLIED, DETAIL_TYPED
        )
        assert [replace(record, previous_snapshot=None) for record in interrupted] == [
            expected
        ]
        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == DETAIL_TYPED
        assert [
            replace(record, previous_snapshot=None) for record in scene.changes()
        ] == [expected]

    @pytest.mark.parametrize(
        "new_invocation", [False, True], ids=["same-invocation", "new-invocation"]
    )
    def test_settles_the_replayed_evolution_once_it_was_delivered(
        self, new_invocation: bool
    ) -> None:
        scene = scene_of(ADDITIVE)
        scene.create_table(DETAIL_ONLY_SCHEMA)
        scene.crash_during(DETAIL_WITH_VOID, CrashingCatalog(scene.lake.catalog, True))
        scene.confirm(scene.commit(DETAIL_WITH_VOID))

        result = (
            scene.commit_in_new_invocation(DETAIL_WITH_VOID)
            if new_invocation
            else scene.commit(DETAIL_WITH_VOID)
        )

        assert result.decision is CommitDecision.UNCHANGED
        assert [record.status for record in scene.changes()] == [ChangeStatus.APPLIED]


class TestRememberedTypedSchemas:
    def test_keeps_the_first_object_that_produced_a_bootstrap_schema(self) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.commit(MIXED_OBSERVATION)
        later = scene.put("part-1.parquet")

        scene.committer.commit(scene.contract, MIXED_OBSERVATION, later)

        remembered = scene.lake.state.remembered_schema_record(
            scene.ref, MIXED_TYPED.fingerprint()
        )
        assert remembered is not None
        assert remembered.first_seen == scene.sample

    def test_remembers_both_typed_schemas_of_a_bootstrap_and_an_evolution(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.confirm(scene.commit(MID_VOID))

        scene.commit_in_new_invocation(TRAILING_VOID_WITH_QUANTITY)

        assert scene.remembered(INVENTORY_SCHEMA) == INVENTORY_SCHEMA
        assert scene.remembered(INVENTORY_WITH_QUANTITY) == INVENTORY_WITH_QUANTITY
        assert scene.remembered(MID_VOID) is None
        assert scene.remembered(TRAILING_VOID_WITH_QUANTITY) is None

    def test_writes_nothing_for_a_later_identical_observation_after_delivery(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.confirm(scene.commit(MIXED_OBSERVATION))
        scene.state.forget_calls()

        scene.commit_in_new_invocation(MIXED_OBSERVATION)

        assert scene.state.writes == []


class TestVoidAgainstTypedCatalogColumns:
    @pytest.mark.parametrize("policy", POLICIES_OF_PRESETS)
    @pytest.mark.parametrize(("catalog", "observed"), VOID_OVER_TYPED_COLUMNS)
    def test_quarantines_the_void_and_leaves_the_table_untouched(
        self, policy: EvolutionPolicy, catalog: Schema, observed: Schema
    ) -> None:
        scene = scene_of(policy)
        before = scene.create_table(catalog)

        result = scene.commit(observed)

        assert result.decision is CommitDecision.QUARANTINED
        assert scene.table() == before
        assert not has_bottom(scene.written_table().schema)
        assert [type(event) for event in result.events] == [SchemaQuarantined]

    @pytest.mark.parametrize(("catalog", "observed"), VOID_OVER_TYPED_COLUMNS)
    def test_does_not_evolve_the_table_for_a_new_typed_column_beside_the_void(
        self, catalog: Schema, observed: Schema
    ) -> None:
        scene = scene_of(ADDITIVE)
        before = scene.create_table(catalog)
        beside = Schema((*observed.columns, Column.of("quantity", "int")))

        result = scene.commit(beside)

        assert result.decision is CommitDecision.QUARANTINED
        assert scene.table() == before
        assert [type(event) for event in result.events] == [SchemaQuarantined]
        assert scene.remembered(beside) is None


class TestShadowContractsWithVoid:
    def setup_method(self) -> None:
        self.scene = scene_of(ADDITIVE_BOOTSTRAP)
        self.shadow = table_contract(
            layout=REGION_LAYOUT,
            evolution=ADDITIVE_BOOTSTRAP,
            database=SHADOW_DATABASE,
            mode=TableMode.SHADOW,
        )
        self.shadow_ref = table_ref_of(self.shadow)

    def test_bootstraps_active_and_shadow_tables_separately_from_one_observation(
        self,
    ) -> None:
        active = self.scene.commit(MIXED_OBSERVATION)

        shadow = self.scene.committer.commit(
            self.shadow, MIXED_OBSERVATION, self.scene.sample
        )

        shadow_table = self.scene.lake.catalog.get_table(self.shadow_ref)
        assert shadow.decision is CommitDecision.CREATED
        assert shadow_table is not None
        assert shadow_table.schema == MIXED_TYPED
        assert self.scene.written_table().schema == MIXED_TYPED
        assert shadow.table == shadow_table
        assert {event.table for event in active.events + shadow.events} == {
            self.scene.ref,
            self.shadow_ref,
        }
        assert [
            record.id for record in self.scene.lake.state.changes(self.shadow_ref)
        ] != [record.id for record in self.scene.changes()]

    def test_announces_the_missing_shadow_table_without_touching_the_active_one(
        self,
    ) -> None:
        self.scene.create_table(INVENTORY_SCHEMA)
        self.scene.state.forget_calls()

        shadow = self.scene.committer.commit(self.shadow, ALL_VOID, self.scene.sample)

        assert shadow == SchemaCommit(
            CommitDecision.TABLE_MISSING,
            None,
            (
                SchemaQuarantined.table_missing(
                    self.shadow_ref, self.scene.sample, self.scene.lake.clock.now()
                ),
            ),
        )
        assert self.scene.lake.catalog.get_table(self.shadow_ref) is None
        assert self.scene.written_table().schema == INVENTORY_SCHEMA
        assert self.scene.state.writes == []


class TestOwnershipOfTablesSeenWithVoid:
    @pytest.mark.parametrize("owner", ["other-prod", None], ids=["foreign", "unowned"])
    @pytest.mark.parametrize(
        "observed", [ALL_VOID, INVENTORY_WITH_QUANTITY_AND_VOID], ids=["void", "mixed"]
    )
    def test_refuses_to_touch_a_table_crawlio_does_not_own(
        self, owner: str | None, observed: Schema
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        before = scene.lake.create_table(scene.contract, owner=owner)

        result = scene.commit(observed)

        assert result.decision is CommitDecision.NOT_OWNED
        assert scene.table() == before
        assert scene.state.writes == []
        assert scene.changes() == []

    def test_explains_void_only_evidence_on_a_foreign_table_as_unowned(self) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.lake.create_table(scene.contract, owner="other-prod")

        explanation = scene.explain(ALL_VOID)

        assert explanation.decision is EvolutionOutcome.UNCHANGED
        assert explanation.owned is False
        assert "owned: no" in explanation.lines()


class TestRivalCreationWithVoid:
    def test_evolves_the_rival_table_by_the_typed_columns_only(self) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.start_new_invocation(RivalWinsCatalog(scene.lake.catalog, ID_ONLY))

        result = scene.commit(MID_VOID)

        events = schema_changed_events_of(result)
        assert result.decision is CommitDecision.EVOLVED
        assert scene.written_table().schema == INVENTORY_SCHEMA
        assert not has_bottom(scene.written_table().schema)
        assert [event.previous_fingerprint for event in events] == [
            ID_ONLY.fingerprint()
        ]
        assert [event.fingerprint for event in events] == [
            INVENTORY_SCHEMA.fingerprint()
        ]
        assert [record.status for record in scene.changes()] == [
            ChangeStatus.APPLYING,
            ChangeStatus.APPLYING,
        ]

    def test_replays_the_typed_bootstrap_when_the_rival_created_the_same_table(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.start_new_invocation(RivalWinsCatalog(scene.lake.catalog, MIXED_TYPED))

        result = scene.commit(MIXED_OBSERVATION)

        assert result.decision is CommitDecision.CREATED
        assert result.events == (scene.bootstrap_event(MIXED_OBSERVATION, MIXED_TYPED),)
        assert scene.written_table().schema == MIXED_TYPED


class TestMemoisedVoidDecisions:
    def test_serves_void_only_evidence_on_an_existing_table_without_touching_state(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        scene.create_table(INVENTORY_SCHEMA)
        first = scene.commit(ALL_VOID)
        scene.state.forget_calls()

        second = scene.commit(ALL_VOID)

        assert second == first
        assert scene.state.calls == []

    def test_serves_a_proposal_for_partly_void_evidence_without_touching_state(
        self,
    ) -> None:
        scene = scene_of(MANUAL)
        scene.create_table(INVENTORY_SCHEMA)
        first = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)
        scene.state.forget_calls()

        second = scene.commit(INVENTORY_WITH_QUANTITY_AND_VOID)

        assert first.decision is CommitDecision.PROPOSED
        assert second == first
        assert scene.state.calls == []

    @pytest.mark.parametrize(
        ("policy", "observed"),
        [
            pytest.param(ADDITIVE_BOOTSTRAP, ALL_VOID, id="void-only"),
            pytest.param(ADDITIVE, MID_VOID, id="bootstrap-not-enabled"),
        ],
    )
    def test_does_not_memoise_a_missing_table(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = scene_of(policy)
        missing = scene.commit(observed)
        scene.create_table(INVENTORY_SCHEMA)
        scene.tables.clear()

        result = scene.commit(observed)

        assert missing.decision is CommitDecision.TABLE_MISSING
        assert result.decision is CommitDecision.UNCHANGED

    def test_does_not_write_state_again_for_an_undelivered_typed_bootstrap(
        self,
    ) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)
        first = scene.commit(MIXED_OBSERVATION)
        scene.state.forget_calls()

        repeated = scene.commit(MIXED_OBSERVATION)

        assert repeated == first
        assert scene.state.writes == []


class TestExplainAcrossFileFormatsAgreesWithTheCommitter:
    @pytest.mark.parametrize("file_format", FORMATS)
    @pytest.mark.parametrize("policy", [MANUAL, ADDITIVE_BOOTSTRAP, MANUAL_BOOTSTRAP])
    @pytest.mark.parametrize(
        "observed", [ALL_VOID, TRAILING_VOID_WITH_QUANTITY, MIXED_OBSERVATION]
    )
    @pytest.mark.parametrize("table_exists", [True, False], ids=["exists", "missing"])
    def test_predicts_the_outcome_the_committer_acts_on(
        self,
        file_format: FileFormat,
        policy: EvolutionPolicy,
        observed: Schema,
        table_exists: bool,
    ) -> None:
        scene = format_scene(file_format, policy)
        if table_exists:
            scene.create_contract_table(INVENTORY_SCHEMA)

        explained = scene.explain(observed).decision
        committed = scene.commit(observed).decision

        assert explained is OUTCOME_ACTED_ON[committed]

    def test_explains_a_bootstrap_of_partly_void_evidence_as_a_creation(self) -> None:
        scene = scene_of(ADDITIVE_BOOTSTRAP)

        explanation = scene.explain(MIXED_OBSERVATION)

        observed_lines = [
            line for line in explanation.lines() if line.startswith("observed:")
        ]
        assert explanation.decision is EvolutionOutcome.CREATE
        assert explanation.observed == MIXED_OBSERVATION
        assert len(observed_lines) == 1
        assert "void" in observed_lines[0]
