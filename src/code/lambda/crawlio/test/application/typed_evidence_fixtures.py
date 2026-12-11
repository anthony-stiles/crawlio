import pytest
from crawlio.application.explain import Explainer, Explanation
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.schema_committer import (
    SchemaCommit,
    SchemaCommitter,
    change_id,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.counts import RecordCount
from crawlio.domain.events import SchemaChangeCause, SchemaChanged, SchemaQuarantined
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import (
    NULL_TYPE,
    ArrayType,
    HiveType,
    MapType,
    PrimitiveType,
    StructField,
    StructType,
)
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.domain.storage_formats import StorageFormats
from crawlio.formats.arrow_footer import PyArrowFooterDecoder
from crawlio.formats.inspection import FileInspector, InspectionResult
from crawlio.ports.byte_source import ByteSource

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    INVENTORY_SCHEMA,
    MANUAL,
    NOW,
    REGION_LAYOUT,
    STRICT,
    Lake,
    parquet_bytes,
    table_contract,
    table_ref_of,
)

REGION_VALUES = ("eu",)
OTHER_REGION_VALUES = ("us",)
SAMPLE_FILE = parquet_bytes({"id": [1, 2]})
SAMPLE_ROWS = 2

STRING = PrimitiveType("string")
INT = PrimitiveType("int")
BIGINT = PrimitiveType("bigint")


def void_column(name: str) -> Column:
    return Column(name, NULL_TYPE)


def struct_of(**fields: HiveType) -> StructType:
    return StructType(
        tuple(StructField(name, hive_type) for name, hive_type in fields.items())
    )


def schema_of(**columns: HiveType) -> Schema:
    return Schema(tuple(Column(name, hive_type) for name, hive_type in columns.items()))


AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
MANUAL_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.MANUAL, bootstrap=True)
STRICT_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.STRICT, bootstrap=True)
AUTO_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.AUTO, bootstrap=True)
MISSING_COLUMNS_QUARANTINED = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
MISSING_COLUMNS_QUARANTINED_BOOTSTRAP = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE,
    {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE},
    bootstrap=True,
)

POLICIES_WITHOUT_BOOTSTRAP = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
    pytest.param(AUTO, id="auto"),
    pytest.param(MISSING_COLUMNS_QUARANTINED, id="missing-columns-quarantined"),
]
BOOTSTRAP_POLICIES = [
    pytest.param(MANUAL_BOOTSTRAP, id="manual-bootstrap"),
    pytest.param(ADDITIVE_BOOTSTRAP, id="additive-bootstrap"),
    pytest.param(STRICT_BOOTSTRAP, id="strict-bootstrap"),
    pytest.param(AUTO_BOOTSTRAP, id="auto-bootstrap"),
    pytest.param(
        MISSING_COLUMNS_QUARANTINED_BOOTSTRAP,
        id="missing-columns-quarantined-bootstrap",
    ),
]
POLICIES = [*POLICIES_WITHOUT_BOOTSTRAP, *BOOTSTRAP_POLICIES]

ALL_VOID = Schema((void_column("note"), void_column("memo")))
VOID_NAMED_LIKE_CATALOG_COLUMNS = Schema((void_column("id"), void_column("name")))
VOID_STRUCT = schema_of(detail=struct_of(left=NULL_TYPE, right=NULL_TYPE))
VOID_ARRAY = schema_of(tags=ArrayType(NULL_TYPE))
VOID_ARRAY_OF_STRUCTS = schema_of(lines=ArrayType(struct_of(note=NULL_TYPE)))
VOID_MAP = schema_of(attrs=MapType(STRING, NULL_TYPE))
VOID_NESTED_STRUCT = schema_of(
    detail=struct_of(
        inner=struct_of(note=NULL_TYPE),
        items=ArrayType(NULL_TYPE),
        extras=MapType(STRING, struct_of(flag=NULL_TYPE)),
    )
)
VOID_OF_EVERY_KIND = Schema(
    (
        void_column("note"),
        *VOID_STRUCT.columns,
        *VOID_ARRAY.columns,
        *VOID_ARRAY_OF_STRUCTS.columns,
        *VOID_MAP.columns,
    )
)
VOID_NEXT_TO_A_PARTITION_COLUMN = Schema(
    (Column.of("region", "string"), *ALL_VOID.columns)
)
PARTITION_COLUMN_NEXT_TO_VOID = Schema(
    (
        Column.of("region", "string"),
        Column.of("id", "bigint"),
        void_column("note"),
        Column.of("name", "string"),
    )
)

TYPED_EMPTY_EVIDENCE = [
    pytest.param(ALL_VOID, id="void-columns"),
    pytest.param(VOID_STRUCT, id="struct-of-void-fields"),
    pytest.param(VOID_ARRAY, id="array-of-void"),
    pytest.param(VOID_ARRAY_OF_STRUCTS, id="array-of-struct-of-void"),
    pytest.param(VOID_MAP, id="map-to-void"),
    pytest.param(VOID_NESTED_STRUCT, id="nested-void"),
    pytest.param(VOID_OF_EVERY_KIND, id="void-of-every-kind"),
]
PROJECTED_TYPED_EMPTY_EVIDENCE = [
    *TYPED_EMPTY_EVIDENCE,
    pytest.param(VOID_NEXT_TO_A_PARTITION_COLUMN, id="void-next-to-partition-column"),
]
VOID_MATCHING_THE_TABLE = [
    pytest.param(VOID_NAMED_LIKE_CATALOG_COLUMNS, id="void-named-like-catalog-columns"),
]
VOID_MATCHING_THE_TABLE_CHANGES = (
    SchemaChange(ChangeKind.TYPE_NARROWER_IN_FILE, "id", BIGINT, NULL_TYPE),
    SchemaChange(ChangeKind.TYPE_NARROWER_IN_FILE, "name", STRING, NULL_TYPE),
)
VOID_AGAINST_A_MISSING_TABLE = [
    *PROJECTED_TYPED_EMPTY_EVIDENCE,
    *VOID_MATCHING_THE_TABLE,
]

QUANTITY_ADDED = SchemaChange(ChangeKind.COLUMN_ADDED, "quantity", None, INT)
INVENTORY_WITH_QUANTITY_AND_VOID = Schema(
    (
        Column.of("id", "bigint"),
        void_column("note"),
        Column.of("name", "string"),
        Column.of("quantity", "int"),
        void_column("memo"),
    )
)
DETAIL_ONLY_SCHEMA = schema_of(id=BIGINT, detail=struct_of(a=STRING))
DETAIL_WITH_VOID = schema_of(
    id=BIGINT,
    detail=struct_of(a=STRING, b=INT, c=NULL_TYPE),
    extra=ArrayType(struct_of(k=STRING, v=NULL_TYPE)),
    tags=ArrayType(NULL_TYPE),
)
DETAIL_TYPED = schema_of(
    id=BIGINT,
    detail=struct_of(a=STRING, b=INT),
    extra=ArrayType(struct_of(k=STRING)),
)
DETAIL_CHANGES_APPLIED = (
    SchemaChange(ChangeKind.FIELD_ADDED, "detail.b", None, INT),
    SchemaChange(
        ChangeKind.COLUMN_ADDED, "extra", None, ArrayType(struct_of(k=STRING))
    ),
)

BOOTSTRAP_CASES = [
    pytest.param(
        Schema(
            (
                Column.of("id", "bigint"),
                void_column("note"),
                Column.of("name", "string"),
            )
        ),
        INVENTORY_SCHEMA,
        id="void-column",
    ),
    pytest.param(
        Schema(
            (
                void_column("note"),
                Column.of("name", "string"),
                void_column("memo"),
                Column.of("id", "bigint"),
            )
        ),
        schema_of(name=STRING, id=BIGINT),
        id="column-order",
    ),
    pytest.param(
        schema_of(
            id=BIGINT, detail=struct_of(a=NULL_TYPE, b=INT, c=NULL_TYPE, d=STRING)
        ),
        schema_of(id=BIGINT, detail=struct_of(b=INT, d=STRING)),
        id="struct-fields",
    ),
    pytest.param(
        schema_of(id=BIGINT, lines=ArrayType(struct_of(sku=STRING, note=NULL_TYPE))),
        schema_of(id=BIGINT, lines=ArrayType(struct_of(sku=STRING))),
        id="array-of-struct",
    ),
    pytest.param(
        schema_of(id=BIGINT, attrs=MapType(STRING, struct_of(x=INT, y=NULL_TYPE))),
        schema_of(id=BIGINT, attrs=MapType(STRING, struct_of(x=INT))),
        id="map-of-struct",
    ),
    pytest.param(
        schema_of(
            id=BIGINT,
            detail=struct_of(
                inner=struct_of(x=NULL_TYPE, y=INT),
                items=ArrayType(NULL_TYPE),
                label=STRING,
            ),
        ),
        schema_of(id=BIGINT, detail=struct_of(inner=struct_of(y=INT), label=STRING)),
        id="nested-struct",
    ),
    pytest.param(
        schema_of(
            id=BIGINT,
            tags=ArrayType(NULL_TYPE),
            detail=struct_of(left=NULL_TYPE),
            attrs=MapType(STRING, NULL_TYPE),
        ),
        schema_of(id=BIGINT),
        id="void-columns-of-every-kind",
    ),
]
MIXED_OBSERVATION = Schema(
    (
        void_column("note"),
        Column.of("id", "bigint"),
        Column("detail", struct_of(a=NULL_TYPE, b=INT, c=NULL_TYPE, d=STRING)),
        Column("lines", ArrayType(struct_of(sku=STRING, note=NULL_TYPE))),
        Column("attrs", MapType(STRING, struct_of(x=INT, y=NULL_TYPE))),
        Column("tags", ArrayType(NULL_TYPE)),
    )
)
MIXED_TYPED = schema_of(
    id=BIGINT,
    detail=struct_of(b=INT, d=STRING),
    lines=ArrayType(struct_of(sku=STRING)),
    attrs=MapType(STRING, struct_of(x=INT)),
)


def bootstrap_changes_of(schema: Schema) -> tuple[SchemaChange, ...]:
    return tuple(
        SchemaChange(ChangeKind.COLUMN_ADDED, column.name, None, column.type)
        for column in schema.columns
    )


def applied(changes: tuple[SchemaChange, ...]) -> tuple[ResolvedChange, ...]:
    return tuple(
        ResolvedChange(change, EvolutionAction.APPLY, EvolutionAction.APPLY)
        for change in changes
    )


def has_bottom(schema: Schema) -> bool:
    return any(column.type.contains_bottom for column in schema.columns)


def change_lines_of(explanation: Explanation) -> list[str]:
    return [
        line for line in explanation.lines() if line.startswith(("+", "~", "!", "-"))
    ]


def region_contract(policy: EvolutionPolicy) -> TableContract:
    return table_contract(layout=REGION_LAYOUT, evolution=policy)


class FixedInspector:
    def __init__(self, result: InspectionResult) -> None:
        self._result = result

    def inspect(self, source: ByteSource) -> InspectionResult:
        return self._result


class FixedInspectors(InspectorFactory):
    def __init__(self, schema: Schema) -> None:
        super().__init__(PyArrowFooterDecoder())
        self._inspector = FixedInspector(
            InspectionResult(schema, RecordCount.exact(SAMPLE_ROWS))
        )

    def for_contract(self, contract: TableContract) -> FileInspector:
        return self._inspector


class Scene:
    def __init__(self, policy: EvolutionPolicy) -> None:
        self.contract = region_contract(policy)
        self.ref = table_ref_of(self.contract)
        self.lake = Lake.create()
        self.tables = TableCache(self.lake.owned)
        self.committer = SchemaCommitter(
            self.lake.owned,
            self.tables,
            self.lake.state,
            self.lake.archive,
            self.lake.clock,
        )
        self.sample = self.put("part-0.parquet")

    def put(
        self, file_name: str, values: PartitionValues = REGION_VALUES
    ) -> ObjectVersion:
        return self.lake.put_in_partition(self.contract, values, file_name, SAMPLE_FILE)

    def create_table(self, schema: Schema = INVENTORY_SCHEMA) -> CatalogTable:
        return self.lake.create_table(self.contract, schema)

    def table(self) -> CatalogTable | None:
        return self.lake.table(self.contract)

    def commit(
        self, observed: Schema, sample: ObjectVersion | None = None
    ) -> SchemaCommit:
        return self.committer.commit(self.contract, observed, sample or self.sample)

    def confirm(self, result: SchemaCommit) -> None:
        delivered = [
            event.event_id
            for event in result.events
            if isinstance(event, SchemaChanged)
        ]
        self.committer.confirm_delivered(self.ref, delivered)

    def changes(self) -> list[ChangeRecord]:
        return list(self.lake.state.changes(self.ref))

    def remembered(self, schema: Schema) -> Schema | None:
        return self.lake.state.remembered_schema(self.ref, schema.fingerprint())

    def announcement_for(self, sample: ObjectVersion) -> SchemaQuarantined:
        return SchemaQuarantined.table_missing(self.ref, sample, NOW)

    def projected(self, observed: Schema) -> Schema:
        return StorageFormats().table_schema(self.contract, observed)

    def bootstrap_id(self, observed: Schema) -> str:
        return change_id(self.ref, self.projected(observed).fingerprint(), None)

    def bootstrap_event(self, observed: Schema, written: Schema) -> SchemaChanged:
        return SchemaChanged(
            self.ref,
            self.bootstrap_id(observed),
            bootstrap_changes_of(written),
            None,
            written.fingerprint(),
            NOW,
            SchemaChangeCause.BOOTSTRAP,
        )

    def applying_bootstrap(self, observed: Schema, written: Schema) -> ChangeRecord:
        return ChangeRecord(
            self.bootstrap_id(observed),
            self.ref,
            ChangeStatus.APPLYING,
            applied(bootstrap_changes_of(written)),
            self.projected(observed).fingerprint(),
            self.sample,
            None,
            NOW,
            None,
            written.fingerprint(),
        )

    def evolution_id(self, observed: Schema, before: CatalogTable) -> str:
        return change_id(
            self.ref, self.projected(observed).fingerprint(), before.version_id
        )

    def ingest_event(
        self,
        observed: Schema,
        before: CatalogTable,
        changes: tuple[SchemaChange, ...],
        target: Schema,
    ) -> SchemaChanged:
        return SchemaChanged(
            self.ref,
            self.evolution_id(observed, before),
            changes,
            before.schema.fingerprint(),
            target.fingerprint(),
            NOW,
            SchemaChangeCause.INGEST,
        )

    def applying_evolution(
        self,
        observed: Schema,
        before: CatalogTable,
        changes: tuple[SchemaChange, ...],
        target: Schema,
    ) -> ChangeRecord:
        return ChangeRecord(
            self.evolution_id(observed, before),
            self.ref,
            ChangeStatus.APPLYING,
            applied(changes),
            self.projected(observed).fingerprint(),
            self.sample,
            None,
            NOW,
            before.version_id,
            target.fingerprint(),
        )

    def explain(self, observed: Schema) -> Explanation:
        explainer = Explainer(
            self.lake.registry(self.contract),
            self.lake.objects,
            FixedInspectors(observed),
            self.lake.owned,
        )

        return explainer.explain(self.sample.key)
