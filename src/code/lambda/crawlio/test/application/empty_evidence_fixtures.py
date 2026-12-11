import pyarrow as pa
import pytest
from crawlio.application.explain import Explainer, Explanation
from crawlio.application.inspector_factory import InspectorFactory
from crawlio.application.schema_committer import SchemaCommit, SchemaCommitter
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable, PartitionValues
from crawlio.domain.contract import TableContract
from crawlio.domain.events import SchemaQuarantined
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    EvolutionPolicy,
    EvolutionPreset,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord
from crawlio.formats.arrow_footer import PyArrowFooterDecoder

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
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
INSPECTORS = InspectorFactory(PyArrowFooterDecoder())

NO_COLUMNS = Schema(())
REGION_COLUMN_ONLY = Schema((Column.of("region", "string"),))
INVENTORY_WITH_REGION = INVENTORY_SCHEMA.with_columns(REGION_COLUMN_ONLY.columns)
QUANTITY_WITH_REGION = INVENTORY_WITH_QUANTITY.with_columns(REGION_COLUMN_ONLY.columns)
QUANTITY_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")
)

INVENTORY_ARROW = pa.schema([("id", pa.int64()), ("name", pa.string())])
QUANTITY_ARROW = pa.schema(
    [("id", pa.int64()), ("name", pa.string()), ("quantity", pa.int32())]
)
REGION_ONLY_FILE = parquet_bytes({"region": ["eu", "eu"]})
REGION_ONLY_ROWS = 2
ID_ONLY_FILE = parquet_bytes({"id": [1, 2]}, pa.schema([("id", pa.int64())]))
INVENTORY_FILE = parquet_bytes({"id": [1, 2], "name": ["a", "b"]}, INVENTORY_ARROW)
INVENTORY_WITH_REGION_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "region": ["eu", "eu"]}
)
QUANTITY_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6]}, QUANTITY_ARROW
)
QUANTITY_WITH_REGION_FILE = parquet_bytes(
    {"id": [1, 2], "name": ["a", "b"], "quantity": [5, 6], "region": ["eu", "eu"]},
    QUANTITY_ARROW.append(pa.field("region", pa.string())),
)

AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
MANUAL_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.MANUAL, bootstrap=True)
STRICT_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.STRICT, bootstrap=True)
AUTO_BOOTSTRAP = EvolutionPolicy.from_preset(EvolutionPreset.AUTO, bootstrap=True)
MISSING_COLUMNS_QUARANTINED = EvolutionPolicy.from_preset(
    EvolutionPreset.MANUAL, {ChangeKind.COLUMN_MISSING: EvolutionAction.QUARANTINE}
)
MISSING_COLUMNS_PROPOSED = EvolutionPolicy.from_preset(
    EvolutionPreset.ADDITIVE,
    {ChangeKind.COLUMN_MISSING: EvolutionAction.PROPOSE},
    bootstrap=True,
)

POLICIES = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
    pytest.param(AUTO, id="auto"),
    pytest.param(MANUAL_BOOTSTRAP, id="manual-bootstrap"),
    pytest.param(ADDITIVE_BOOTSTRAP, id="additive-bootstrap"),
    pytest.param(STRICT_BOOTSTRAP, id="strict-bootstrap"),
    pytest.param(AUTO_BOOTSTRAP, id="auto-bootstrap"),
    pytest.param(MISSING_COLUMNS_QUARANTINED, id="missing-columns-quarantined"),
    pytest.param(MISSING_COLUMNS_PROPOSED, id="missing-columns-proposed"),
]
POLICIES_WITHOUT_BOOTSTRAP = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
    pytest.param(AUTO, id="auto"),
]
EMPTY_EVIDENCE = [
    pytest.param(NO_COLUMNS, id="no-columns"),
    pytest.param(REGION_COLUMN_ONLY, id="partition-column-only"),
]


def region_contract(policy: EvolutionPolicy) -> TableContract:
    return table_contract(layout=REGION_LAYOUT, evolution=policy)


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

    def put(
        self,
        file_name: str,
        data: bytes = INVENTORY_FILE,
        values: PartitionValues = REGION_VALUES,
    ) -> ObjectVersion:
        return self.lake.put_in_partition(self.contract, values, file_name, data)

    def create_table(
        self, schema: Schema = INVENTORY_SCHEMA, *, owner: str = DEPLOYMENT
    ) -> CatalogTable:
        return self.lake.create_table(self.contract, schema, owner=owner)

    def table(self) -> CatalogTable | None:
        return self.lake.table(self.contract)

    def commit(self, observed: Schema, sample: ObjectVersion) -> SchemaCommit:
        return self.committer.commit(self.contract, observed, sample)

    def changes(self) -> list[ChangeRecord]:
        return list(self.lake.state.changes(self.ref))

    def remembers(self, schema: Schema) -> bool:
        remembered = self.lake.state.remembered_schema(self.ref, schema.fingerprint())

        return remembered is not None

    def announcement_for(self, sample: ObjectVersion) -> SchemaQuarantined:
        return SchemaQuarantined.table_missing(self.ref, sample, NOW)

    def inspect(self, sample: ObjectVersion) -> Schema:
        inspector = INSPECTORS.for_contract(self.contract)

        return inspector.inspect(self.lake.objects.open(sample)).schema

    def explain(self, sample: ObjectVersion) -> Explanation:
        explainer = Explainer(
            self.lake.registry(self.contract),
            self.lake.objects,
            INSPECTORS,
            self.lake.owned,
        )

        return explainer.explain(sample.key)
