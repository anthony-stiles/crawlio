from datetime import datetime

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.application.state_comparison import (
    StateCatalogComparison,
    TableComparison,
)
from crawlio.domain.catalog import CHANGE_ID_PARAMETER, CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.evolution import (
    ChangeKind,
    EvolutionAction,
    ResolvedChange,
    SchemaChange,
)
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus
from crawlio.ports.catalog import Catalog

from .application_fixtures import (
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    NOW,
    Lake,
    parquet_bytes,
    table_contract,
    table_ref_of,
)
from .schema_committer_fixtures import DelegatingCatalog, RecordingStateStore

CHANGE_ID = "change-1"
FOREIGN_DEPLOYMENT = "other-prod"
PARTITION_VALUES = ("2026", "10", "28", "15")
QUANTITY_APPLIED = (
    ResolvedChange(
        SchemaChange(ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")),
        EvolutionAction.APPLY,
        EvolutionAction.APPLY,
    ),
)


class CountingCatalog(DelegatingCatalog):
    def __init__(self, inner: Catalog) -> None:
        super().__init__(inner)
        self.table_reads = 0

    def get_table(self, ref: TableRef) -> CatalogTable | None:
        self.table_reads += 1

        return super().get_table(ref)


class ComparisonWorld:
    def __init__(self, contract: TableContract | None = None) -> None:
        self.contract = table_contract() if contract is None else contract
        self.ref = table_ref_of(self.contract)
        self.lake = Lake.create()
        self.sample = self.lake.put_in_partition(
            self.contract,
            PARTITION_VALUES,
            "part-0.parquet",
            parquet_bytes({"id": [1]}),
        )
        self.state = RecordingStateStore(self.lake.state)
        self.catalog = CountingCatalog(self.lake.catalog)
        self.comparison = StateCatalogComparison(
            OwnedCatalog(self.catalog, DEPLOYMENT), self.state
        )

    def create_table(
        self,
        schema: Schema = INVENTORY_SCHEMA,
        *,
        owner: str | None = DEPLOYMENT,
        stamp: str | None = None,
    ) -> CatalogTable:
        parameters = {} if stamp is None else {CHANGE_ID_PARAMETER: stamp}

        return self.lake.create_table(
            self.contract, schema, owner=owner, parameters=parameters
        )

    def remember(self, schema: Schema = INVENTORY_SCHEMA) -> None:
        self.lake.state.remember_schema(self.ref, schema, self.sample, NOW)

    def record_change(
        self,
        change_id: str,
        status: ChangeStatus,
        *,
        table: TableRef | None = None,
        created_at: datetime = NOW,
    ) -> None:
        self.lake.state.record_change(
            ChangeRecord(
                change_id,
                self.ref if table is None else table,
                status,
                QUANTITY_APPLIED,
                INVENTORY_SCHEMA.fingerprint(),
                self.sample,
                None,
                created_at,
            )
        )

    def in_sync_table(
        self, stamp: str = CHANGE_ID, status: ChangeStatus = ChangeStatus.APPLIED
    ) -> CatalogTable:
        table = self.create_table(stamp=stamp)
        self.remember(table.schema)
        self.record_change(stamp, status)

        return table

    def compare(self) -> TableComparison:
        return self.comparison.compare(self.contract)
