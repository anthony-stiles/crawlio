import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.events import SchemaChanged
from crawlio.domain.evolution import ChangeKind, SchemaChange
from crawlio.domain.hive_types import PrimitiveType
from crawlio.domain.schema import Column, Schema
from crawlio.domain.state import ChangeStatus, InlineSnapshot

from .application_fixtures import ADDITIVE, table_contract
from .schema_committer_fixtures import Scene

INT = PrimitiveType("int")
BIGINT = PrimitiveType("bigint")
STRING = PrimitiveType("string")


def schema_of(**columns: str) -> Schema:
    return Schema(
        (
            Column.of("id", "bigint"),
            *(Column.of(name, type_text) for name, type_text in columns.items()),
        )
    )


RESUMED_CHANGES = [
    pytest.param(
        schema_of(items="array<struct<sku:string>>"),
        schema_of(items="array<struct<sku:string,qty:int>>"),
        (SchemaChange(ChangeKind.FIELD_ADDED, "items.element.qty", None, INT),),
        id="field-added-inside-an-array-of-structs",
    ),
    pytest.param(
        schema_of(attrs="map<string,struct<unit:string>>"),
        schema_of(attrs="map<string,struct<unit:string,scale:int>>"),
        (SchemaChange(ChangeKind.FIELD_ADDED, "attrs.value.scale", None, INT),),
        id="field-added-inside-a-map-value-struct",
    ),
    pytest.param(
        schema_of(details="struct<size:int,color:string>"),
        schema_of(details="struct<size:bigint,color:string>"),
        (SchemaChange(ChangeKind.TYPE_WIDENED, "details.size", INT, BIGINT),),
        id="type-widened-inside-a-struct",
    ),
    pytest.param(
        schema_of(details="struct<dims:struct<width:int>,color:string>"),
        schema_of(details="struct<dims:struct<width:bigint>,color:string>"),
        (SchemaChange(ChangeKind.TYPE_WIDENED, "details.dims.width", INT, BIGINT),),
        id="type-widened-inside-a-struct-nested-in-a-struct",
    ),
    pytest.param(
        schema_of(items="array<struct<sku:string,qty:int>>"),
        schema_of(items="array<struct<sku:string,qty:bigint>>"),
        (SchemaChange(ChangeKind.TYPE_WIDENED, "items.element.qty", INT, BIGINT),),
        id="type-widened-inside-an-array-of-structs",
    ),
    pytest.param(
        schema_of(
            items="array<struct<sku:string>>",
            attrs="map<string,struct<unit:string,scale:int>>",
        ),
        schema_of(
            items="array<struct<sku:string,qty:int>>",
            attrs="map<string,struct<unit:string,scale:bigint>>",
        ),
        (
            SchemaChange(ChangeKind.FIELD_ADDED, "items.element.qty", None, INT),
            SchemaChange(ChangeKind.TYPE_WIDENED, "attrs.value.scale", INT, BIGINT),
        ),
        id="field-added-in-an-array-and-type-widened-in-a-map-value",
    ),
]


class TestResumeOfANestedChange:
    @pytest.mark.parametrize(("before", "after", "changes"), RESUMED_CHANGES)
    def test_publishes_the_fingerprint_of_the_schema_before_the_change(
        self, before: Schema, after: Schema, changes: tuple[SchemaChange, ...]
    ) -> None:
        scene = Scene(table_contract(evolution=ADDITIVE))
        table = scene.create_table(before)
        scene.lake.catalog.update_schema(table, after)
        interrupted = scene.record(
            "interrupted-change",
            ChangeStatus.APPLYING,
            changes,
            after,
            InlineSnapshot.of(table.snapshot),
        )
        scene.lake.state.record_change(interrupted)

        result = scene.commit(after)

        (event,) = result.events
        assert result.decision is CommitDecision.EVOLVED
        assert isinstance(event, SchemaChanged)
        assert event.previous_fingerprint == before.fingerprint()
        assert event.fingerprint == after.fingerprint()
        assert event == scene.schema_changed(
            "interrupted-change", changes, before, after
        )
        assert scene.changes() == [interrupted]
