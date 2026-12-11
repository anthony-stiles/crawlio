from dataclasses import dataclass
from enum import StrEnum

from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import TableRef
from crawlio.domain.state import ChangeStatus
from crawlio.ports.state_store import StateStore

_IN_SYNC = "in sync"
_OUT_OF_SYNC = "out of sync"
_ID_SEPARATOR = ", "
_WRITING_STATUSES = frozenset({ChangeStatus.APPLIED, ChangeStatus.APPLYING})


class ComparisonFinding(StrEnum):
    TABLE_MISSING = "tableMissing"
    NOT_OWNED = "notOwned"
    SCHEMA_UNKNOWN_TO_STATE = "schemaUnknownToState"
    CHANGE_APPLYING = "changeApplying"
    CHANGE_UNKNOWN_TO_STATE = "changeUnknownToState"
    CHANGE_STATUS_DISAGREES = "changeStatusDisagrees"
    STAMP_MISSING = "stampMissing"


_DETAIL_TEMPLATES = {
    ComparisonFinding.TABLE_MISSING: "table is not in the catalog",
    ComparisonFinding.NOT_OWNED: "table is not owned by this deployment",
    ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE: "schema {fingerprint} is not remembered",
    ComparisonFinding.CHANGE_APPLYING: "{applying_ids}",
    ComparisonFinding.CHANGE_UNKNOWN_TO_STATE: "change {change_id} is not recorded",
    ComparisonFinding.CHANGE_STATUS_DISAGREES: (
        "change {change_id} is neither applied nor applying"
    ),
    ComparisonFinding.STAMP_MISSING: "table carries no change stamp",
}


@dataclass(frozen=True, slots=True)
class TableComparison:
    table: TableRef
    catalog_fingerprint: str | None
    catalog_version_id: str | None
    catalog_change_id: str | None
    applying_change_ids: tuple[str, ...]
    findings: tuple[ComparisonFinding, ...]

    @property
    def in_sync(self) -> bool:
        return not self.findings

    def lines(self) -> tuple[str, ...]:
        verdict = _IN_SYNC if self.in_sync else _OUT_OF_SYNC
        finding_lines = (
            f"  {finding.value}: {self._detail_of(finding)}"
            for finding in self.findings
        )

        return (f"{self.table.qualified_name} {verdict}", *finding_lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "table": self.table.qualified_name,
            "catalogFingerprint": self.catalog_fingerprint,
            "catalogVersionId": self.catalog_version_id,
            "catalogChangeId": self.catalog_change_id,
            "applyingChangeIds": list(self.applying_change_ids),
            "inSync": self.in_sync,
            "findings": [finding.value for finding in self.findings],
        }

    def _detail_of(self, finding: ComparisonFinding) -> str:
        return _DETAIL_TEMPLATES[finding].format(
            fingerprint=self.catalog_fingerprint,
            applying_ids=_ID_SEPARATOR.join(self.applying_change_ids),
            change_id=self.catalog_change_id,
        )


class StateCatalogComparison:
    def __init__(self, catalog: OwnedCatalog, state: StateStore) -> None:
        self._catalog = catalog
        self._state = state

    def compare(self, contract: TableContract) -> TableComparison:
        ref = TableRef(contract.database, contract.name)
        table = self._catalog.get_table(ref)
        if table is None:
            return self._missing(ref)
        if not table.is_owned_by(contract.deployment):
            return self._described(ref, table, (), (ComparisonFinding.NOT_OWNED,))

        return self._owned(ref, table)

    def _missing(self, ref: TableRef) -> TableComparison:
        applying_ids = self._applying_ids(ref)
        findings = (
            ComparisonFinding.TABLE_MISSING,
            *self._applying_findings(applying_ids),
        )

        return TableComparison(ref, None, None, None, applying_ids, findings)

    def _owned(self, ref: TableRef, table: CatalogTable) -> TableComparison:
        applying_ids = self._applying_ids(ref)
        findings = (
            *self._schema_findings(ref, table),
            *self._applying_findings(applying_ids),
            *self._stamp_findings(ref, table),
        )

        return self._described(ref, table, applying_ids, findings)

    def _described(
        self,
        ref: TableRef,
        table: CatalogTable,
        applying_ids: tuple[str, ...],
        findings: tuple[ComparisonFinding, ...],
    ) -> TableComparison:
        return TableComparison(
            ref,
            table.schema.fingerprint(),
            table.version_id,
            table.change_id,
            applying_ids,
            findings,
        )

    def _applying_ids(self, ref: TableRef) -> tuple[str, ...]:
        applying = self._state.changes(ref, ChangeStatus.APPLYING)

        return tuple(sorted(change.id for change in applying))

    def _applying_findings(
        self, applying_ids: tuple[str, ...]
    ) -> tuple[ComparisonFinding, ...]:
        return (ComparisonFinding.CHANGE_APPLYING,) if applying_ids else ()

    def _schema_findings(
        self, ref: TableRef, table: CatalogTable
    ) -> tuple[ComparisonFinding, ...]:
        remembered = self._state.remembered_schema(ref, table.schema.fingerprint())
        if remembered is None:
            return (ComparisonFinding.SCHEMA_UNKNOWN_TO_STATE,)

        return ()

    def _stamp_findings(
        self, ref: TableRef, table: CatalogTable
    ) -> tuple[ComparisonFinding, ...]:
        stamp = table.change_id
        if stamp is None or not stamp.strip():
            return (ComparisonFinding.STAMP_MISSING,)
        change = self._state.find_change(ref, stamp)
        if change is None:
            return (ComparisonFinding.CHANGE_UNKNOWN_TO_STATE,)
        if change.status not in _WRITING_STATUSES:
            return (ComparisonFinding.CHANGE_STATUS_DISAGREES,)

        return ()
