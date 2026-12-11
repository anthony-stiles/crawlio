from collections.abc import Mapping
from dataclasses import replace

import pytest
from crawlio.application.schema_committer import CommitDecision
from crawlio.domain.catalog import CatalogTable, NewTable
from crawlio.domain.evolution import EvolutionPolicy, EvolutionPreset
from crawlio.domain.file_format import CsvFormat, FileFormat, JsonFormat, ParquetFormat
from crawlio.domain.schema import Column, Schema
from crawlio.domain.storage_formats import StorageFormats

from .application_fixtures import (
    ADDITIVE,
    ADDITIVE_BOOTSTRAP,
    CORRELATION_ID,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    MANUAL,
    STRICT,
    table_contract,
)
from .rollback_fixtures import build_service
from .schema_committer_fixtures import (
    ID_AS_TEXT,
    PRICE_SCHEMA,
    DelegatingCatalog,
    RivalWinsCatalog,
    Scene,
    change_ids_of,
)

AUTO = EvolutionPolicy.from_preset(EvolutionPreset.AUTO)
ID_ONLY_SCHEMA = Schema((Column.of("id", "bigint"),))
HAND_EDITED_SERDE = {"paths": "id,name,legacy", "ignore.malformed.json": "true"}


def customers_schema(id_type: str = "bigint", **columns: str) -> Schema:
    return Schema(
        (
            Column.of("id", id_type),
            *(Column.of(name, type_text) for name, type_text in columns.items()),
        )
    )


def current_table(scene: Scene) -> CatalogTable:
    table = scene.table()
    assert table is not None

    return table


def serde_parameters_of(scene: Scene) -> dict[str, str]:
    return dict(current_table(scene).storage_format.serde_parameters)


def json_scene(evolution: EvolutionPolicy) -> Scene:
    return Scene(
        table_contract("customers", file_format=JsonFormat(), evolution=evolution)
    )


def scene_with_table(
    contract_format: FileFormat,
    evolution: EvolutionPolicy,
    schema: Schema = INVENTORY_SCHEMA,
    serde_parameters: Mapping[str, str] | None = None,
) -> Scene:
    contract = table_contract(
        "customers",
        file_format=contract_format,
        evolution=evolution,
        baseline=INVENTORY_SCHEMA,
    )
    scene = Scene(contract)
    formats = StorageFormats()
    derived = formats.for_format(contract_format).for_schema(schema)
    scene.lake.catalog.create_table(
        NewTable(
            ref=scene.ref,
            schema=schema,
            partition_keys=contract.layout.names,
            location=contract.location,
            storage_format=replace(
                derived,
                serde_parameters={
                    **derived.serde_parameters,
                    **(serde_parameters or {}),
                },
            ),
            parameters=formats.table_parameters(contract),
        )
    )

    return scene


def json_scene_with_table(
    evolution: EvolutionPolicy,
    schema: Schema = INVENTORY_SCHEMA,
    serde_parameters: Mapping[str, str] | None = None,
) -> Scene:
    return scene_with_table(JsonFormat(), evolution, schema, serde_parameters)


class TestBootstrapOfAJsonTable:
    def setup_method(self) -> None:
        self.scene = json_scene(ADDITIVE_BOOTSTRAP)

    def test_creates_the_table_with_paths_listing_its_columns(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.CREATED
        assert serde_parameters_of(self.scene) == {"paths": "id,name,quantity"}

    def test_returns_the_created_table_carrying_the_same_paths(self) -> None:
        result = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.table == current_table(self.scene)
        assert dict(current_table(self.scene).storage_format.serde_parameters) == {
            "paths": "id,name,quantity"
        }

    def test_lists_the_columns_in_the_observed_order_rather_than_alphabetically(
        self,
    ) -> None:
        observed = Schema(
            (
                Column.of("quantity", "int"),
                Column.of("id", "bigint"),
                Column.of("name", "string"),
            )
        )

        self.scene.commit(observed)

        assert serde_parameters_of(self.scene) == {"paths": "quantity,id,name"}

    def test_leaves_the_partition_columns_out_of_the_paths(self) -> None:
        observed = Schema(
            (
                Column.of("id", "bigint"),
                Column.of("arrivalyear", "string"),
                Column.of("name", "string"),
                Column.of("arrivalhour", "string"),
            )
        )

        result = self.scene.commit(observed)

        assert result.decision is CommitDecision.CREATED
        assert current_table(self.scene).schema == INVENTORY_SCHEMA
        assert serde_parameters_of(self.scene) == {"paths": "id,name"}


class TestBootstrapOfAParquetOrCsvTable:
    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(ParquetFormat(), id="parquet"),
            pytest.param(CsvFormat(), id="csv"),
        ],
    )
    def test_creates_the_table_without_paths(self, file_format: FileFormat) -> None:
        contract = table_contract(
            "rates",
            file_format=file_format,
            evolution=ADDITIVE_BOOTSTRAP,
            baseline=INVENTORY_SCHEMA,
        )
        scene = Scene(contract)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.CREATED
        assert serde_parameters_of(scene) == dict(
            StorageFormats().for_format(file_format).serde_parameters
        )


class TestEvolveOfAJsonTable:
    def test_adding_a_top_level_column_appends_it_to_the_paths(self) -> None:
        scene = json_scene_with_table(ADDITIVE)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert current_table(scene).schema == INVENTORY_WITH_QUANTITY
        assert serde_parameters_of(scene) == {"paths": "id,name,quantity"}

    def test_adding_several_columns_appends_them_to_the_paths_in_column_order(
        self,
    ) -> None:
        scene = json_scene_with_table(ADDITIVE)
        observed = INVENTORY_SCHEMA.with_columns(
            (Column.of("quantity", "int"), Column.of("price", "double"))
        )

        scene.commit(observed)

        assert serde_parameters_of(scene) == {"paths": "id,name,quantity,price"}

    def test_observed_partition_columns_never_join_the_paths(self) -> None:
        scene = json_scene_with_table(ADDITIVE)
        observed = INVENTORY_WITH_QUANTITY.with_columns(
            (Column.of("arrivalhour", "string"),)
        )

        result = scene.commit(observed)

        assert result.decision is CommitDecision.EVOLVED
        assert serde_parameters_of(scene) == {"paths": "id,name,quantity"}

    def test_the_columns_and_the_paths_change_in_one_catalog_update(self) -> None:
        scene = json_scene_with_table(ADDITIVE)
        before = current_table(scene)
        catalog = DelegatingCatalog(scene.lake.catalog)
        scene.use_catalog(catalog)

        scene.commit(INVENTORY_WITH_QUANTITY)

        after = current_table(scene)
        assert catalog.update_attempts == 1
        assert after.version_id != before.version_id
        assert after.schema.names == ("id", "name", "quantity")
        assert after.storage_format.serde_parameters["paths"] == "id,name,quantity"

    def test_the_other_serde_parameters_survive_the_evolve(self) -> None:
        scene = json_scene_with_table(
            ADDITIVE, serde_parameters={"ignore.malformed.json": "true"}
        )

        scene.commit(INVENTORY_WITH_QUANTITY)

        assert serde_parameters_of(scene) == {
            "ignore.malformed.json": "true",
            "paths": "id,name,quantity",
        }

    def test_an_evolve_that_lost_a_race_lists_the_columns_of_both_writers(self) -> None:
        scene = json_scene_with_table(ADDITIVE)
        scene.use_catalog(RivalWinsCatalog(scene.lake.catalog, PRICE_SCHEMA))

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert current_table(scene).schema.names == ("id", "name", "price", "quantity")
        assert serde_parameters_of(scene) == {"paths": "id,name,price,quantity"}

    @pytest.mark.parametrize(
        ("policy", "before", "after", "expected_paths"),
        [
            pytest.param(
                ADDITIVE,
                customers_schema(details="struct<size:int>"),
                customers_schema(details="struct<size:int,color:string>"),
                "id,details",
                id="nested-field-added",
            ),
            pytest.param(
                AUTO,
                customers_schema(details="struct<size:smallint>"),
                customers_schema(details="struct<size:int>"),
                "id,details",
                id="nested-type-widened",
            ),
            pytest.param(
                AUTO,
                customers_schema("smallint", name="string"),
                customers_schema("int", name="string"),
                "id,name",
                id="top-level-type-widened",
            ),
        ],
    )
    def test_a_nested_field_or_a_widened_type_leaves_the_paths_as_they_were(
        self,
        policy: EvolutionPolicy,
        before: Schema,
        after: Schema,
        expected_paths: str,
    ) -> None:
        scene = json_scene_with_table(policy, before)

        result = scene.commit(after)

        assert result.decision is CommitDecision.EVOLVED
        assert current_table(scene).schema == after
        assert serde_parameters_of(scene) == {"paths": expected_paths}


class TestEvolveOfAParquetOrCsvTable:
    @pytest.mark.parametrize(
        "file_format",
        [
            pytest.param(ParquetFormat(), id="parquet"),
            pytest.param(CsvFormat(), id="csv"),
        ],
    )
    def test_adding_a_column_does_not_introduce_paths(
        self, file_format: FileFormat
    ) -> None:
        scene = scene_with_table(file_format, ADDITIVE)

        result = scene.commit(INVENTORY_WITH_QUANTITY)

        assert result.decision is CommitDecision.EVOLVED
        assert serde_parameters_of(scene) == dict(
            StorageFormats().for_format(file_format).serde_parameters
        )


class TestCommitsThatDoNotChangeTheSchema:
    @pytest.mark.parametrize(
        ("policy", "observed", "decision"),
        [
            pytest.param(
                ADDITIVE, INVENTORY_SCHEMA, CommitDecision.UNCHANGED, id="unchanged"
            ),
            pytest.param(
                ADDITIVE,
                ID_ONLY_SCHEMA,
                CommitDecision.UNCHANGED,
                id="column-missing-from-the-data",
            ),
            pytest.param(
                MANUAL,
                INVENTORY_WITH_QUANTITY,
                CommitDecision.PROPOSED,
                id="proposed-column",
            ),
            pytest.param(
                STRICT,
                INVENTORY_WITH_QUANTITY,
                CommitDecision.QUARANTINED,
                id="quarantined-column",
            ),
            pytest.param(
                ADDITIVE,
                ID_AS_TEXT,
                CommitDecision.QUARANTINED,
                id="quarantined-type-conflict",
            ),
        ],
    )
    def test_leave_the_table_and_its_serde_parameters_untouched(
        self, policy: EvolutionPolicy, observed: Schema, decision: CommitDecision
    ) -> None:
        scene = json_scene_with_table(policy, serde_parameters=HAND_EDITED_SERDE)
        before = current_table(scene)

        result = scene.commit(observed)

        assert result.decision is decision
        assert current_table(scene) == before
        assert serde_parameters_of(scene) == HAND_EDITED_SERDE


class TestRollbackOfAJsonEvolve:
    @staticmethod
    def evolve_then_roll_back(scene: Scene) -> None:
        result = scene.commit(INVENTORY_WITH_QUANTITY)
        scene.confirm(result)
        [change_id] = change_ids_of(result)
        service = build_service(scene.lake, (scene.contract,))

        service.apply(scene.ref, change_id, CORRELATION_ID)

    def test_restores_the_paths_the_table_had_before_the_evolve(self) -> None:
        scene = json_scene_with_table(
            ADDITIVE, serde_parameters={"ignore.malformed.json": "true"}
        )
        original = current_table(scene)

        self.evolve_then_roll_back(scene)

        assert current_table(scene).schema == INVENTORY_SCHEMA
        assert current_table(scene).storage_format == original.storage_format
        assert serde_parameters_of(scene) == {
            "ignore.malformed.json": "true",
            "paths": "id,name",
        }

    def test_restores_hand_edited_paths_verbatim_instead_of_deriving_them(self) -> None:
        scene = json_scene_with_table(ADDITIVE, serde_parameters=HAND_EDITED_SERDE)

        self.evolve_then_roll_back(scene)

        assert serde_parameters_of(scene) == HAND_EDITED_SERDE
