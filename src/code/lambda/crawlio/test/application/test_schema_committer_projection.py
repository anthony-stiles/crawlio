import hashlib
import json

import pytest
from crawlio.adapters.memory.state_store import RememberedSchema
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import (
    SchemaChangeCause,
    SchemaChanged,
    SchemaChangeProposed,
    SchemaQuarantined,
)
from crawlio.domain.evolution import ChangeKind, EvolutionPolicy, SchemaChange
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    DAILY_LAYOUT,
    HOURLY_LAYOUT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    NOW,
    STRICT,
    Lake,
    parquet_bytes,
    resolved_changes,
    table_contract,
)
from .schema_committer_fixtures import applied_bootstrap_of

PARTITION_VALUES = ("2026", "10", "28", "15")

QUANTITY_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "quantity", None, PrimitiveType("int")
)
HOUR_ADDED = SchemaChange(
    ChangeKind.COLUMN_ADDED, "arrivalhour", None, PrimitiveType("string")
)
INVENTORY_WITH_HOUR = INVENTORY_SCHEMA.with_columns(
    (Column.of("arrivalhour", "string"),)
)
INVENTORY_WITH_UPPERCASE_HOUR = INVENTORY_SCHEMA.with_columns(
    (Column.of("ARRIVALHOUR", "string"),)
)
INVENTORY_WITH_INT_HOUR = INVENTORY_SCHEMA.with_columns(
    (Column.of("arrivalhour", "int"),)
)
HOUR_BEFORE_THE_DATA = Schema((Column.of("arrivalHour", "string"),)).with_columns(
    INVENTORY_SCHEMA.columns
)
INVENTORY_WITH_EVERY_PARTITION_KEY = INVENTORY_SCHEMA.with_columns(
    tuple(Column.of(name, "string") for name in HOURLY_LAYOUT.names)
)
QUANTITY_AND_HOUR = INVENTORY_WITH_QUANTITY.with_columns(
    (Column.of("arrivalhour", "string"),)
)

POLICIES = [
    pytest.param(MANUAL, id="manual"),
    pytest.param(ADDITIVE, id="additive"),
    pytest.param(STRICT, id="strict"),
]
OBSERVED_WITH_PARTITION_COLUMNS = [
    pytest.param(INVENTORY_WITH_HOUR, id="lowercase-name"),
    pytest.param(INVENTORY_WITH_UPPERCASE_HOUR, id="uppercase-name"),
    pytest.param(INVENTORY_WITH_INT_HOUR, id="typed-differently-from-the-key"),
    pytest.param(HOUR_BEFORE_THE_DATA, id="listed-first"),
    pytest.param(INVENTORY_WITH_EVERY_PARTITION_KEY, id="every-partition-key"),
]


def change_id_for(ref: TableRef, observed: Schema, version_id: str | None) -> str:
    identity = [ref.qualified_name, observed.fingerprint(), version_id or ""]
    encoded = json.dumps(identity, separators=(",", ":"))

    return hashlib.sha256(encoded.encode()).hexdigest()


class Scene:
    def __init__(self, contract: TableContract) -> None:
        self.contract = contract
        self.ref = TableRef(contract.database, contract.name)
        self.lake = Lake.create()
        values = PARTITION_VALUES[: len(contract.layout.keys)]
        self.sample = self.lake.put_in_partition(
            contract, values, "part-0.parquet", parquet_bytes({"id": [1]})
        )
        self.committer = self._new_committer()

    def start_new_invocation(self) -> None:
        self.committer = self._new_committer()

    def create_table(self, schema: Schema = INVENTORY_SCHEMA) -> CatalogTable:
        return self.lake.create_table(self.contract, schema)

    def table(self) -> CatalogTable | None:
        return self.lake.table(self.contract)

    def changes(self) -> list[ChangeRecord]:
        return list(self.lake.state.changes(self.ref))

    def commit(self, observed: Schema) -> SchemaCommit:
        return self.committer.commit(self.contract, observed, self.sample)

    def change_id(self, observed: Schema, table: CatalogTable) -> str:
        return change_id_for(self.ref, observed, table.version_id)

    def remembered(self, schema: Schema) -> RememberedSchema | None:
        return self.lake.state.remembered_schema_record(self.ref, schema.fingerprint())

    def confirm(self, result: SchemaCommit) -> None:
        delivered = [
            event.event_id
            for event in result.events
            if isinstance(event, SchemaChanged)
        ]
        self.committer.confirm_delivered(self.ref, delivered)

    def bootstrap_event(self, schema: Schema) -> SchemaChanged:
        return SchemaChanged.bootstrap(
            self.ref,
            change_id_for(self.ref, schema, None),
            schema,
            schema.fingerprint(),
            NOW,
        )

    def bootstrap_record(self, schema: Schema) -> ChangeRecord:
        return ChangeRecord(
            change_id_for(self.ref, schema, None),
            self.ref,
            ChangeStatus.APPLYING,
            applied_bootstrap_of(schema),
            schema.fingerprint(),
            self.sample,
            None,
            NOW,
            None,
            schema.fingerprint(),
        )

    def _new_committer(self) -> SchemaCommitter:
        return SchemaCommitter(
            self.lake.owned,
            TableCache(self.lake.owned),
            self.lake.state,
            self.lake.archive,
            self.lake.clock,
        )


class TestPartitionColumnsInTheObservedSchema:
    @pytest.mark.parametrize("observed", OBSERVED_WITH_PARTITION_COLUMNS)
    @pytest.mark.parametrize("policy", POLICIES)
    def test_leaves_a_table_without_those_columns_unchanged(
        self, policy: EvolutionPolicy, observed: Schema
    ) -> None:
        scene = Scene(table_contract(evolution=policy))
        before = scene.create_table()

        result = scene.commit(observed)

        assert result == SchemaCommit(CommitDecision.UNCHANGED, before)
        assert scene.table() == before
        assert scene.changes() == []
        assert scene.remembered(observed) is None
        assert scene.remembered(INVENTORY_SCHEMA) is None

    def test_keeps_a_column_that_is_not_a_partition_key_of_the_contract_layout(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE, layout=DAILY_LAYOUT))
        before = scene.create_table()

        result = scene.commit(INVENTORY_WITH_HOUR)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_HOUR
        assert result.events == (
            SchemaChanged(
                scene.ref,
                scene.change_id(INVENTORY_WITH_HOUR, before),
                (HOUR_ADDED,),
                INVENTORY_SCHEMA.fingerprint(),
                INVENTORY_WITH_HOUR.fingerprint(),
                NOW,
                SchemaChangeCause.INGEST,
            ),
        )


class TestPartitionColumnsAlongsideARealChange:
    def test_evolves_the_table_without_the_partition_column(self) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()

        result = scene.commit(QUANTITY_AND_HOUR)

        assert result.decision is CommitDecision.EVOLVED
        assert result.table == scene.table()
        assert result.table is not None
        assert result.table.schema == INVENTORY_WITH_QUANTITY
        assert result.table.partition_keys == before.partition_keys
        assert result.events == (
            SchemaChanged(
                scene.ref,
                scene.change_id(INVENTORY_WITH_QUANTITY, before),
                (QUANTITY_ADDED,),
                INVENTORY_SCHEMA.fingerprint(),
                INVENTORY_WITH_QUANTITY.fingerprint(),
                NOW,
                SchemaChangeCause.INGEST,
            ),
        )

    def test_records_and_remembers_the_schema_without_the_partition_column(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        before = scene.create_table()

        scene.commit(QUANTITY_AND_HOUR)

        assert scene.changes() == [
            ChangeRecord(
                scene.change_id(INVENTORY_WITH_QUANTITY, before),
                scene.ref,
                ChangeStatus.APPLYING,
                resolved_changes(scene.contract, (QUANTITY_ADDED,)),
                INVENTORY_WITH_QUANTITY.fingerprint(),
                scene.sample,
                InlineSnapshot.of(before.snapshot),
                NOW,
                before.version_id,
                INVENTORY_WITH_QUANTITY.fingerprint(),
            )
        ]
        assert scene.remembered(INVENTORY_WITH_QUANTITY) == RememberedSchema(
            INVENTORY_WITH_QUANTITY, scene.sample, NOW
        )
        assert scene.remembered(QUANTITY_AND_HOUR) is None

    def test_proposes_only_the_change_that_is_not_a_partition_column(self) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        before = scene.create_table()

        result = scene.commit(QUANTITY_AND_HOUR)

        assert result == SchemaCommit(
            CommitDecision.PROPOSED,
            before,
            (
                SchemaChangeProposed(
                    scene.ref,
                    scene.change_id(INVENTORY_WITH_QUANTITY, before),
                    resolved_changes(scene.contract, (QUANTITY_ADDED,)),
                    scene.sample,
                    NOW,
                ),
            ),
        )
        assert [change.changes for change in scene.changes()] == [
            resolved_changes(scene.contract, (QUANTITY_ADDED,))
        ]

    def test_quarantines_only_the_change_that_is_not_a_partition_column(self) -> None:
        scene = Scene(table_contract(evolution=STRICT))
        before = scene.create_table()

        result = scene.commit(QUANTITY_AND_HOUR)

        assert result == SchemaCommit(
            CommitDecision.QUARANTINED,
            before,
            (
                SchemaQuarantined(
                    scene.ref,
                    scene.change_id(INVENTORY_WITH_QUANTITY, before),
                    resolved_changes(scene.contract, (QUANTITY_ADDED,)),
                    scene.sample,
                    NOW,
                ),
            ),
        )
        assert [change.changes for change in scene.changes()] == [
            resolved_changes(scene.contract, (QUANTITY_ADDED,))
        ]

    def test_derives_one_change_id_for_files_with_and_without_the_partition_column(
        self,
    ) -> None:
        scene = Scene(table_contract(evolution=MANUAL))
        scene.create_table()
        with_column = scene.commit(QUANTITY_AND_HOUR)
        scene.start_new_invocation()

        without_column = scene.commit(INVENTORY_WITH_QUANTITY)

        assert with_column.events == without_column.events
        assert len(scene.changes()) == 1


class TestBootstrapWithPartitionColumns:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))

    @pytest.mark.parametrize("observed", OBSERVED_WITH_PARTITION_COLUMNS)
    def test_creates_the_table_without_the_partition_column(
        self, observed: Schema
    ) -> None:
        result = self.scene.commit(observed)

        assert result.decision is CommitDecision.CREATED
        assert result.events == (self.scene.bootstrap_event(INVENTORY_SCHEMA),)
        assert result.table == self.scene.table()
        assert result.table is not None
        assert result.table.schema == INVENTORY_SCHEMA
        assert result.table.partition_keys == HOURLY_LAYOUT.names

    def test_remembers_the_schema_without_the_partition_column(self) -> None:
        self.scene.commit(INVENTORY_WITH_HOUR)

        assert self.scene.remembered(INVENTORY_SCHEMA) == RememberedSchema(
            INVENTORY_SCHEMA, self.scene.sample, NOW
        )
        assert self.scene.remembered(INVENTORY_WITH_HOUR) is None

    def test_records_the_creation_of_the_columns_without_the_partition_column(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_HOUR)

        assert self.scene.changes() == [self.scene.bootstrap_record(INVENTORY_SCHEMA)]

    def test_finds_the_table_unchanged_when_the_next_file_carries_the_column_too(
        self,
    ) -> None:
        created = self.scene.commit(INVENTORY_WITH_HOUR)
        self.scene.confirm(created)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_HOUR)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())
        assert self.scene.changes() == [
            self.scene.bootstrap_record(INVENTORY_SCHEMA).with_status(
                ChangeStatus.APPLIED
            )
        ]

    def test_resumes_the_unconfirmed_creation_when_the_next_file_carries_the_column_too(
        self,
    ) -> None:
        self.scene.commit(INVENTORY_WITH_HOUR)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_HOUR)

        assert again == SchemaCommit(
            CommitDecision.CREATED,
            self.scene.table(),
            (self.scene.bootstrap_event(INVENTORY_SCHEMA),),
        )
