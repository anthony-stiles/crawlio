import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import pytest
from crawlio.application.state_comparison import (
    ComparisonFinding,
    StateCatalogComparison,
    TableComparison,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeStatus

from .application_fixtures import (
    ADDITIVE_BOOTSTRAP,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    NOW,
    SHADOW_DATABASE,
    table_contract,
)
from .schema_committer_fixtures import Scene, change_ids_of
from .state_comparison_fixtures import (
    CHANGE_ID,
    FOREIGN_DEPLOYMENT,
    ComparisonWorld,
)

UNSTAMPED_STATUSES = (ChangeStatus.APPLIED, ChangeStatus.APPLYING)
DISAGREEING_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status not in UNSTAMPED_STATUSES
]
BLANK_STAMPS = [
    pytest.param("", id="empty"),
    pytest.param(" ", id="space"),
    pytest.param("  \t\n ", id="mixed-whitespace"),
]
NOT_OWNED_OWNERS = [
    pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
    pytest.param(None, id="no-owner"),
    pytest.param(f"{DEPLOYMENT}-eu", id="owner-extending-the-deployment-name"),
]
LATER = timedelta(minutes=5)


def detail_of(comparison: TableComparison, finding: ComparisonFinding) -> str:
    prefix = f"  {finding.value}: "
    matching = [line for line in comparison.lines()[1:] if line.startswith(prefix)]
    assert len(matching) == 1
    return matching[0].removeprefix(prefix)


def drifted_world() -> ComparisonWorld:
    world = ComparisonWorld()
    world.create_table(stamp="change-external")
    world.record_change("change-b", ChangeStatus.APPLYING)
    world.record_change("change-a", ChangeStatus.APPLYING, created_at=NOW + LATER)

    return world


def in_sync_world() -> ComparisonWorld:
    world = ComparisonWorld()
    world.in_sync_table()

    return world


def missing_world() -> ComparisonWorld:
    world = ComparisonWorld()
    world.record_change("change-a", ChangeStatus.APPLYING)

    return world


def foreign_world() -> ComparisonWorld:
    world = ComparisonWorld()
    world.create_table(owner=FOREIGN_DEPLOYMENT, stamp="foreign-change")

    return world


class TestComparisonFindingNames:
    def test_declares_the_findings_in_report_order_under_their_wire_names(
        self,
    ) -> None:
        declared = [(finding.name, finding.value) for finding in ComparisonFinding]

        assert declared == [
            ("TABLE_MISSING", "tableMissing"),
            ("NOT_OWNED", "notOwned"),
            ("SCHEMA_UNKNOWN_TO_STATE", "schemaUnknownToState"),
            ("CHANGE_APPLYING", "changeApplying"),
            ("CHANGE_UNKNOWN_TO_STATE", "changeUnknownToState"),
            ("CHANGE_STATUS_DISAGREES", "changeStatusDisagrees"),
            ("STAMP_MISSING", "stampMissing"),
        ]


class TestTableInSync:
    def test_reports_no_findings_when_the_state_agrees_with_the_catalog(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()

        comparison = world.compare()

        assert comparison.findings == ()
        assert comparison.in_sync is True

    def test_reports_the_catalog_side_of_the_table(self) -> None:
        world = ComparisonWorld()
        table = world.in_sync_table()

        comparison = world.compare()

        assert comparison.table == TableRef(DATABASE, "inventory")
        assert comparison.catalog_fingerprint == INVENTORY_SCHEMA.fingerprint()
        assert comparison.catalog_version_id == table.version_id
        assert comparison.catalog_version_id is not None
        assert comparison.catalog_change_id == CHANGE_ID
        assert comparison.applying_change_ids == ()

    def test_stays_in_sync_when_the_stamped_change_evolved_the_schema(self) -> None:
        world = ComparisonWorld()
        world.remember(INVENTORY_SCHEMA)
        world.create_table(INVENTORY_WITH_QUANTITY, stamp=CHANGE_ID)
        world.remember(INVENTORY_WITH_QUANTITY)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == ()
        assert comparison.catalog_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_ignores_the_changes_of_other_tables(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()
        rates = TableRef(DATABASE, "rates")
        world.record_change("change-rates", ChangeStatus.APPLYING, table=rates)
        world.record_change(CHANGE_ID, ChangeStatus.ROLLED_BACK, table=rates)

        comparison = world.compare()

        assert comparison.findings == ()
        assert comparison.applying_change_ids == ()

    def test_reads_the_table_of_the_contract_database(self) -> None:
        world = ComparisonWorld(table_contract(database=SHADOW_DATABASE))
        world.in_sync_table()

        comparison = world.compare()

        assert comparison.table == TableRef(SHADOW_DATABASE, "inventory")
        assert comparison.lines() == (f"{SHADOW_DATABASE}.inventory in sync",)


class TestTableMissing:
    def test_reports_the_missing_table_without_catalog_fields(self) -> None:
        world = ComparisonWorld()

        comparison = world.compare()

        assert comparison.table == TableRef(DATABASE, "inventory")
        assert comparison.findings == (ComparisonFinding.TABLE_MISSING,)
        assert comparison.in_sync is False
        assert comparison.catalog_fingerprint is None
        assert comparison.catalog_version_id is None
        assert comparison.catalog_change_id is None
        assert comparison.applying_change_ids == ()

    def test_adds_change_applying_when_a_change_is_still_applying(self) -> None:
        world = ComparisonWorld()
        world.record_change("change-b", ChangeStatus.APPLYING)
        world.record_change("change-a", ChangeStatus.APPLYING, created_at=NOW + LATER)

        comparison = world.compare()

        assert comparison.findings == (
            ComparisonFinding.TABLE_MISSING,
            ComparisonFinding.CHANGE_APPLYING,
        )
        assert comparison.applying_change_ids == ("change-a", "change-b")
        assert comparison.catalog_fingerprint is None
        assert comparison.catalog_version_id is None
        assert comparison.catalog_change_id is None

    def test_reports_only_the_missing_table_when_no_change_is_applying(self) -> None:
        world = ComparisonWorld()
        world.record_change("change-1", ChangeStatus.APPLIED)
        world.record_change("change-2", ChangeStatus.PROPOSED)
        world.record_change(
            "change-3", ChangeStatus.APPLYING, table=TableRef(DATABASE, "rates")
        )

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.TABLE_MISSING,)
        assert comparison.applying_change_ids == ()

    def test_reports_a_table_missing_from_the_contract_database_only(self) -> None:
        world = ComparisonWorld(table_contract(database=SHADOW_DATABASE))
        world.lake.create_table(table_contract())

        comparison = world.compare()

        assert comparison.table == TableRef(SHADOW_DATABASE, "inventory")
        assert comparison.findings == (ComparisonFinding.TABLE_MISSING,)

    def test_reports_a_table_missing_under_the_contract_name_only(self) -> None:
        world = ComparisonWorld(table_contract("rates"))
        world.lake.create_table(table_contract("inventory"))

        comparison = world.compare()

        assert comparison.table == TableRef(DATABASE, "rates")
        assert comparison.findings == (ComparisonFinding.TABLE_MISSING,)


class TestTableNotOwned:
    @pytest.mark.parametrize("owner", NOT_OWNED_OWNERS)
    def test_reports_only_not_owned_for_a_table_of_another_owner(
        self, owner: str | None
    ) -> None:
        world = ComparisonWorld()
        world.create_table(owner=owner, stamp="foreign-change")

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.NOT_OWNED,)
        assert comparison.in_sync is False

    def test_fills_the_catalog_fields_of_the_table_it_does_not_own(self) -> None:
        world = foreign_world()
        table = world.lake.table(world.contract)
        assert table is not None

        comparison = world.compare()

        assert comparison.catalog_fingerprint == INVENTORY_SCHEMA.fingerprint()
        assert comparison.catalog_version_id == table.version_id
        assert comparison.catalog_version_id is not None
        assert comparison.catalog_change_id == "foreign-change"

    def test_skips_every_other_check_when_the_table_is_not_owned(self) -> None:
        world = foreign_world()
        world.record_change("change-a", ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.NOT_OWNED,)
        assert comparison.applying_change_ids == ()

    def test_skips_the_stamp_check_when_a_foreign_table_has_no_stamp(self) -> None:
        world = ComparisonWorld()
        world.create_table(owner=FOREIGN_DEPLOYMENT)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.NOT_OWNED,)
        assert comparison.catalog_change_id is None

    def test_does_not_read_the_state_of_a_table_it_does_not_own(self) -> None:
        world = foreign_world()
        world.record_change("change-a", ChangeStatus.APPLYING)

        world.compare()

        assert world.state.calls == []

    def test_judges_ownership_by_the_deployment_of_the_contract(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()
        other_deployment = replace(world.contract, deployment=FOREIGN_DEPLOYMENT)

        comparison = world.comparison.compare(other_deployment)

        assert comparison.findings == (ComparisonFinding.NOT_OWNED,)


class TestSchemaUnknownToState:
    def test_reports_a_catalog_schema_the_state_never_remembered(self) -> None:
        world = ComparisonWorld()
        world.create_table(stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,)
        assert comparison.catalog_fingerprint == INVENTORY_SCHEMA.fingerprint()

    def test_reports_a_catalog_schema_when_only_another_schema_is_remembered(
        self,
    ) -> None:
        world = ComparisonWorld()
        world.remember(INVENTORY_SCHEMA)
        world.create_table(INVENTORY_WITH_QUANTITY, stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,)
        assert comparison.catalog_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()

    def test_reports_a_catalog_schema_only_another_table_remembered(self) -> None:
        world = ComparisonWorld()
        world.create_table(stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)
        world.lake.state.remember_schema(
            TableRef(DATABASE, "rates"), INVENTORY_SCHEMA, world.sample, NOW
        )

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,)

    def test_accepts_a_catalog_schema_among_several_remembered_ones(self) -> None:
        world = ComparisonWorld()
        world.remember(INVENTORY_SCHEMA)
        world.remember(INVENTORY_WITH_QUANTITY)
        world.create_table(INVENTORY_WITH_QUANTITY, stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == ()


class TestChangesApplying:
    def test_reports_an_applying_change_the_table_does_not_carry(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()
        world.record_change("change-pending", ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_APPLYING,)
        assert comparison.applying_change_ids == ("change-pending",)
        assert comparison.catalog_change_id == CHANGE_ID

    def test_lists_the_applying_change_ids_sorted_not_in_creation_order(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()
        world.record_change("change-c", ChangeStatus.APPLYING, created_at=NOW)
        world.record_change("change-a", ChangeStatus.APPLYING, created_at=NOW + LATER)
        world.record_change("change-b", ChangeStatus.APPLYING, created_at=NOW - LATER)

        comparison = world.compare()

        assert comparison.applying_change_ids == ("change-a", "change-b", "change-c")

    def test_lists_only_the_applying_changes_of_this_table(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()
        world.record_change("change-pending", ChangeStatus.APPLYING)
        world.record_change("change-done", ChangeStatus.APPLIED)
        world.record_change("change-proposed", ChangeStatus.PROPOSED)
        world.record_change("change-quarantined", ChangeStatus.QUARANTINED)
        world.record_change(
            "change-elsewhere", ChangeStatus.APPLYING, table=TableRef(DATABASE, "rates")
        )

        comparison = world.compare()

        assert comparison.applying_change_ids == ("change-pending",)

    def test_reports_the_stamped_change_itself_as_applying_without_disagreement(
        self,
    ) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_APPLYING,)
        assert comparison.applying_change_ids == (CHANGE_ID,)

    def test_reports_no_applying_change_once_the_applying_change_is_applied(
        self,
    ) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=ChangeStatus.APPLYING)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == ()
        assert comparison.applying_change_ids == ()


class TestStampMissing:
    def test_reports_a_table_that_carries_no_stamp(self) -> None:
        world = ComparisonWorld()
        table = world.create_table()
        world.remember(table.schema)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.STAMP_MISSING,)
        assert comparison.catalog_change_id is None

    @pytest.mark.parametrize("stamp", BLANK_STAMPS)
    def test_reports_a_blank_stamp_and_keeps_its_raw_value(self, stamp: str) -> None:
        world = ComparisonWorld()
        table = world.create_table(stamp=stamp)
        world.remember(table.schema)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.STAMP_MISSING,)
        assert comparison.catalog_change_id == stamp


class TestStampedChangeUnknownToState:
    def test_reports_a_stamp_no_change_record_explains(self) -> None:
        world = ComparisonWorld()
        table = world.create_table(stamp="change-external")
        world.remember(table.schema)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_UNKNOWN_TO_STATE,)
        assert comparison.catalog_change_id == "change-external"

    def test_reports_a_stamp_only_another_table_recorded(self) -> None:
        world = ComparisonWorld()
        table = world.create_table(stamp=CHANGE_ID)
        world.remember(table.schema)
        world.record_change(
            CHANGE_ID, ChangeStatus.APPLIED, table=TableRef(DATABASE, "rates")
        )

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_UNKNOWN_TO_STATE,)

    def test_looks_the_stamp_up_exactly_as_the_catalog_holds_it(self) -> None:
        world = ComparisonWorld()
        table = world.create_table(stamp=f" {CHANGE_ID} ")
        world.remember(table.schema)
        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_UNKNOWN_TO_STATE,)
        assert comparison.catalog_change_id == f" {CHANGE_ID} "


class TestStampedChangeStatusDisagrees:
    @pytest.mark.parametrize("status", DISAGREEING_STATUSES)
    def test_reports_a_stamp_whose_change_is_no_longer_an_applied_write(
        self, status: ChangeStatus
    ) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=status)

        comparison = world.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_STATUS_DISAGREES,)
        assert comparison.catalog_change_id == CHANGE_ID
        assert comparison.applying_change_ids == ()

    @pytest.mark.parametrize("status", [ChangeStatus.APPLIED, ChangeStatus.APPLYING])
    def test_accepts_a_stamp_whose_change_is_applied_or_applying(
        self, status: ChangeStatus
    ) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=status)

        comparison = world.compare()

        assert ComparisonFinding.CHANGE_STATUS_DISAGREES not in comparison.findings
        assert ComparisonFinding.CHANGE_UNKNOWN_TO_STATE not in comparison.findings


class TestSeveralFindings:
    def test_reports_them_in_declaration_order_when_the_state_lags_behind(self) -> None:
        world = ComparisonWorld()
        world.create_table(stamp="change-external")
        world.record_change("change-a", ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (
            ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,
            ComparisonFinding.CHANGE_APPLYING,
            ComparisonFinding.CHANGE_UNKNOWN_TO_STATE,
        )

    def test_reports_them_in_declaration_order_when_the_stamped_change_was_reverted(
        self,
    ) -> None:
        world = ComparisonWorld()
        world.create_table(stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.ROLLED_BACK)
        world.record_change("change-a", ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (
            ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,
            ComparisonFinding.CHANGE_APPLYING,
            ComparisonFinding.CHANGE_STATUS_DISAGREES,
        )

    def test_reports_them_in_declaration_order_when_the_stamp_is_missing(self) -> None:
        world = ComparisonWorld()
        world.create_table(stamp=" ")
        world.record_change("change-a", ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (
            ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,
            ComparisonFinding.CHANGE_APPLYING,
            ComparisonFinding.STAMP_MISSING,
        )

    def test_reports_the_applying_change_after_the_unknown_schema_when_the_stamp_applies(
        self,
    ) -> None:
        world = ComparisonWorld()
        world.create_table(stamp=CHANGE_ID)
        world.record_change(CHANGE_ID, ChangeStatus.APPLYING)

        comparison = world.compare()

        assert comparison.findings == (
            ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,
            ComparisonFinding.CHANGE_APPLYING,
        )
        assert comparison.applying_change_ids == (CHANGE_ID,)

    def test_is_out_of_sync_whenever_any_finding_remains(self) -> None:
        comparison = drifted_world().compare()

        assert comparison.in_sync is False


class TestFindingLinesNameTheEvidence:
    def test_starts_with_the_qualified_table_name_and_its_verdict(self) -> None:
        assert in_sync_world().compare().lines()[0] == "example_db.inventory in sync"
        assert (
            drifted_world().compare().lines()[0] == "example_db.inventory out of sync"
        )

    def test_writes_one_line_per_finding_in_finding_order(self) -> None:
        comparison = drifted_world().compare()

        finding_lines = comparison.lines()[1:]

        assert [line.split(":")[0] for line in finding_lines] == [
            f"  {finding.value}" for finding in comparison.findings
        ]

    def test_names_the_missing_table_finding(self) -> None:
        comparison = ComparisonWorld().compare()

        assert comparison.lines()[0] == "example_db.inventory out of sync"
        assert detail_of(comparison, ComparisonFinding.TABLE_MISSING).strip() != ""

    def test_names_the_applying_ids_of_a_missing_table(self) -> None:
        comparison = missing_world().compare()

        detail = detail_of(comparison, ComparisonFinding.CHANGE_APPLYING)

        assert "change-a" in detail

    def test_names_the_not_owned_finding(self) -> None:
        comparison = foreign_world().compare()

        assert comparison.lines()[0] == "example_db.inventory out of sync"
        assert detail_of(comparison, ComparisonFinding.NOT_OWNED).strip() != ""

    def test_names_the_fingerprint_of_the_unknown_schema(self) -> None:
        comparison = drifted_world().compare()

        detail = detail_of(comparison, ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE)

        assert INVENTORY_SCHEMA.fingerprint() in detail

    def test_names_every_applying_change_id(self) -> None:
        comparison = drifted_world().compare()

        detail = detail_of(comparison, ComparisonFinding.CHANGE_APPLYING)

        assert "change-a" in detail
        assert "change-b" in detail

    def test_names_the_stamp_unknown_to_the_state(self) -> None:
        comparison = drifted_world().compare()

        detail = detail_of(comparison, ComparisonFinding.CHANGE_UNKNOWN_TO_STATE)

        assert "change-external" in detail

    def test_names_the_stamp_whose_status_disagrees(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=ChangeStatus.ROLLED_BACK)

        detail = detail_of(world.compare(), ComparisonFinding.CHANGE_STATUS_DISAGREES)

        assert CHANGE_ID in detail

    def test_explains_the_missing_stamp(self) -> None:
        world = ComparisonWorld()
        table = world.create_table()
        world.remember(table.schema)

        detail = detail_of(world.compare(), ComparisonFinding.STAMP_MISSING)

        assert detail.strip() != ""


class TestRenderedComparison:
    def test_renders_an_in_sync_table_as_a_single_line(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table()

        comparison = world.compare()

        assert comparison.lines() == ("example_db.inventory in sync",)

    def test_renders_an_in_sync_table_as_a_dictionary(self) -> None:
        world = ComparisonWorld()
        table = world.in_sync_table()

        comparison = world.compare()

        assert comparison.to_dict() == {
            "table": "example_db.inventory",
            "catalogFingerprint": INVENTORY_SCHEMA.fingerprint(),
            "catalogVersionId": table.version_id,
            "catalogChangeId": CHANGE_ID,
            "applyingChangeIds": [],
            "inSync": True,
            "findings": [],
        }

    def test_renders_an_out_of_sync_table_line_by_line(self) -> None:
        comparison = drifted_world().compare()

        assert comparison.lines() == (
            "example_db.inventory out of sync",
            f"  schemaUnknownToState: schema {INVENTORY_SCHEMA.fingerprint()} "
            "is not remembered",
            "  changeApplying: change-a, change-b",
            "  changeUnknownToState: change change-external is not recorded",
        )

    def test_renders_an_out_of_sync_table_as_a_dictionary(self) -> None:
        world = drifted_world()
        table = world.lake.table(world.contract)
        assert table is not None

        comparison = world.compare()

        assert comparison.to_dict() == {
            "table": "example_db.inventory",
            "catalogFingerprint": INVENTORY_SCHEMA.fingerprint(),
            "catalogVersionId": table.version_id,
            "catalogChangeId": "change-external",
            "applyingChangeIds": ["change-a", "change-b"],
            "inSync": False,
            "findings": [
                "schemaUnknownToState",
                "changeApplying",
                "changeUnknownToState",
            ],
        }

    def test_renders_a_missing_table_with_null_catalog_fields(self) -> None:
        comparison = missing_world().compare()

        assert comparison.to_dict() == {
            "table": "example_db.inventory",
            "catalogFingerprint": None,
            "catalogVersionId": None,
            "catalogChangeId": None,
            "applyingChangeIds": ["change-a"],
            "inSync": False,
            "findings": ["tableMissing", "changeApplying"],
        }

    @pytest.mark.parametrize(
        "build_world",
        [in_sync_world, drifted_world, missing_world, foreign_world],
        ids=["in-sync", "drifted", "missing", "foreign"],
    )
    def test_renders_a_dictionary_that_survives_a_json_round_trip(
        self, build_world: Callable[[], ComparisonWorld]
    ) -> None:
        comparison = build_world().compare()

        document = comparison.to_dict()

        assert json.loads(json.dumps(document)) == document


class TestComparisonIsReadOnly:
    @pytest.mark.parametrize(
        "build_world",
        [in_sync_world, drifted_world, missing_world, foreign_world],
        ids=["in-sync", "drifted", "missing", "foreign"],
    )
    def test_reads_the_catalog_table_once_per_comparison(
        self, build_world: Callable[[], ComparisonWorld]
    ) -> None:
        world = build_world()

        world.compare()

        assert world.catalog.table_reads == 1

    @pytest.mark.parametrize(
        "build_world",
        [in_sync_world, drifted_world, missing_world, foreign_world],
        ids=["in-sync", "drifted", "missing", "foreign"],
    )
    def test_writes_nothing_to_the_catalog_or_the_state(
        self, build_world: Callable[[], ComparisonWorld]
    ) -> None:
        world = build_world()
        table_before = world.lake.table(world.contract)
        changes_before = list(world.lake.state.changes(world.ref))

        world.compare()

        assert world.state.writes == []
        assert world.catalog.create_attempts == 0
        assert world.catalog.update_attempts == 0
        assert world.lake.table(world.contract) == table_before
        assert list(world.lake.state.changes(world.ref)) == changes_before

    def test_gives_the_same_answer_when_compared_again(self) -> None:
        world = drifted_world()

        first = world.compare()
        second = world.compare()

        assert second == first

    def test_follows_the_state_as_it_changes_between_comparisons(self) -> None:
        world = ComparisonWorld()
        world.in_sync_table(status=ChangeStatus.APPLYING)
        applying = world.compare()

        world.record_change(CHANGE_ID, ChangeStatus.APPLIED)
        applied = world.compare()

        assert applying.findings == (ComparisonFinding.CHANGE_APPLYING,)
        assert applied.findings == ()


class TestTablesCommittedBySchemaCommitter:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE_BOOTSTRAP))
        self.comparison = StateCatalogComparison(self.scene.owned, self.scene.state)

    def compare(self) -> TableComparison:
        return self.comparison.compare(self.scene.contract)

    def test_a_created_table_is_in_sync(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)
        self.scene.confirm(result)

        comparison = self.compare()

        assert comparison.findings == ()
        assert comparison.in_sync
        assert comparison.catalog_change_id == self.scene.bootstrap_id(INVENTORY_SCHEMA)
        assert comparison.applying_change_ids == ()

    def test_an_evolved_table_is_in_sync(self) -> None:
        self.scene.confirm(self.scene.commit(INVENTORY_SCHEMA))
        created = self.scene.table()
        evolved = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(evolved)

        comparison = self.compare()

        assert comparison.findings == ()
        assert comparison.in_sync
        assert comparison.catalog_fingerprint == INVENTORY_WITH_QUANTITY.fingerprint()
        assert comparison.catalog_change_id == self.scene.change_id(
            INVENTORY_WITH_QUANTITY, created
        )

    def test_an_unconfirmed_commit_shows_only_change_applying(self) -> None:
        result = self.scene.commit(INVENTORY_SCHEMA)

        comparison = self.compare()

        assert comparison.findings == (ComparisonFinding.CHANGE_APPLYING,)
        assert comparison.applying_change_ids == tuple(change_ids_of(result))
        assert comparison.catalog_change_id == change_ids_of(result)[0]
