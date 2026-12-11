import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.application.readmission import READMIT_BATCH_SIZE, Readmission
from crawlio.application.schema_refresh import RefreshLatest
from crawlio.domain.events import EventOrigin
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ReceiptStatus
from crawlio.ports.receipt_store import ReceiptStore

from .application_fixtures import (
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    STRICT,
    table_contract,
)
from .ingest_fixtures import QUANTITY_FILE, ingest_service
from .refresh_fixtures import (
    INVENTORY_FILE,
    READMIT_CORRELATION_ID,
    OrderedReceipts,
    RefreshScene,
)

OTHER_TABLE = TableRef(DATABASE, "rates")
CLAIM = "claim"
REOPEN = "reopen"


def quarantined_files(scene: RefreshScene, count: int) -> list[ObjectVersion]:
    versions = []
    for position in range(count):
        version = scene.put(f"part-{position}.parquet", INVENTORY_FILE)
        scene.seed_receipt(version, ReceiptStatus.QUARANTINED)
        versions.append(version)

    return versions


def readmission_over(
    scene: RefreshScene, receipts: ReceiptStore, batch_size: int | None = None
) -> Readmission:
    service = ingest_service(scene.lake, scene.contract, receipts=receipts)
    if batch_size is None:
        return Readmission(receipts=receipts, ingest=service, clock=scene.lake.clock)

    return Readmission(
        receipts=receipts, ingest=service, clock=scene.lake.clock, batch_size=batch_size
    )


def quarantined_versions(scene: RefreshScene) -> list[ObjectVersion]:
    return [
        receipt.version
        for receipt in scene.lake.receipts.receipts_for_table(
            scene.ref, ReceiptStatus.QUARANTINED
        )
    ]


def alternating_runs(batch_sizes: list[int]) -> list[tuple[str, int]]:
    return [(kind, size) for size in batch_sizes for kind in (REOPEN, CLAIM)]


class TestReadmissionPlan:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=STRICT))
        self.receipts = OrderedReceipts(self.scene.lake.receipts)

    def test_lists_the_quarantined_files_newest_first(self) -> None:
        oldest, middle, newest = quarantined_files(self.scene, 3)

        plan = readmission_over(self.scene, self.receipts).plan(self.scene.ref)

        assert plan == (newest, middle, oldest)

    def test_leaves_out_receipts_of_other_statuses_and_other_tables(self) -> None:
        quarantined = quarantined_files(self.scene, 1)
        for status in [
            ReceiptStatus.COMMITTED,
            ReceiptStatus.REJECTED,
            ReceiptStatus.IGNORED,
            ReceiptStatus.SUPERSEDED,
        ]:
            other = self.scene.put(f"{status.value}.parquet", INVENTORY_FILE)
            self.scene.seed_receipt(other, status)
        elsewhere = self.scene.put("rates.parquet", INVENTORY_FILE)
        self.scene.seed_receipt(elsewhere, ReceiptStatus.QUARANTINED, OTHER_TABLE)

        plan = readmission_over(self.scene, self.receipts).plan(self.scene.ref)

        assert plan == tuple(quarantined)

    def test_lists_nothing_when_no_receipt_is_quarantined(self) -> None:
        assert readmission_over(self.scene, self.receipts).plan(self.scene.ref) == ()

    def test_reopens_and_claims_nothing(self) -> None:
        quarantined_files(self.scene, 2)

        readmission_over(self.scene, self.receipts).plan(self.scene.ref)

        assert self.receipts.log == []
        assert len(quarantined_versions(self.scene)) == 2


class TestReadmitInBatches:
    @pytest.mark.parametrize(
        ("count", "batch_size", "batches"),
        [
            pytest.param(5, 2, [2, 2, 1], id="remainder-batch"),
            pytest.param(4, 2, [2, 2], id="exact-batches"),
            pytest.param(3, 5, [3], id="single-short-batch"),
            pytest.param(2, 1, [1, 1], id="one-at-a-time"),
        ],
    )
    def test_reopens_one_batch_and_ingests_it_before_reopening_the_next(
        self, count: int, batch_size: int, batches: list[int]
    ) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        versions = quarantined_files(scene, count)
        receipts = OrderedReceipts(scene.lake.receipts)

        readmission_over(scene, receipts, batch_size).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        newest_first = list(reversed(versions))
        assert [(kind, len(group)) for kind, group in receipts.runs()] == (
            alternating_runs(batches)
        )
        assert receipts.versions_logged(REOPEN) == newest_first
        first_batch = newest_first[: batches[0]]
        assert set(receipts.runs()[1][1]) == set(first_batch)

    def test_readmits_one_hundred_receipts_at_a_time_by_default(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        quarantined_files(scene, READMIT_BATCH_SIZE + 1)
        receipts = OrderedReceipts(scene.lake.receipts)

        outcomes = readmission_over(scene, receipts).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert [(kind, len(group)) for kind, group in receipts.runs()] == (
            alternating_runs([READMIT_BATCH_SIZE, 1])
        )
        assert len(outcomes) == READMIT_BATCH_SIZE + 1

    def test_returns_the_outcome_of_every_readmitted_file(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        versions = quarantined_files(scene, 5)
        receipts = OrderedReceipts(scene.lake.receipts)

        outcomes = readmission_over(scene, receipts, 2).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert dict(outcomes) == {
            version: IngestOutcome.REGISTERED for version in versions
        }
        assert quarantined_versions(scene) == []

    def test_does_nothing_when_no_receipt_is_quarantined(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        receipts = OrderedReceipts(scene.lake.receipts)

        outcomes = readmission_over(scene, receipts).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert dict(outcomes) == {}
        assert receipts.log == []
        assert scene.lake.sink.published == ()

    def test_leaves_the_quarantined_receipts_of_other_tables_alone(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        [own] = quarantined_files(scene, 1)
        elsewhere = scene.put("rates.parquet", INVENTORY_FILE)
        scene.seed_receipt(elsewhere, ReceiptStatus.QUARANTINED, OTHER_TABLE)
        receipts = OrderedReceipts(scene.lake.receipts)

        outcomes = readmission_over(scene, receipts).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert dict(outcomes) == {own: IngestOutcome.REGISTERED}
        assert receipts.versions_logged(REOPEN) == [own]
        assert [
            receipt.version
            for receipt in scene.lake.receipts.receipts_for_table(
                OTHER_TABLE, ReceiptStatus.QUARANTINED
            )
        ] == [elsewhere]


class TestReadmitSkipsRefusedReopens:
    def test_skips_a_receipt_whose_reopen_is_refused(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        oldest, refused, newest = quarantined_files(scene, 3)
        receipts = OrderedReceipts(scene.lake.receipts, refused=[refused])

        outcomes = readmission_over(scene, receipts, 2).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert dict(outcomes) == {
            newest: IngestOutcome.REGISTERED,
            oldest: IngestOutcome.REGISTERED,
        }
        assert refused not in receipts.versions_logged(CLAIM)
        assert receipts.versions_logged(REOPEN) == [newest, refused, oldest]

    def test_ingests_nothing_when_every_reopen_is_refused(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        versions = quarantined_files(scene, 2)
        receipts = OrderedReceipts(scene.lake.receipts, refused=versions)

        outcomes = readmission_over(scene, receipts).readmit(
            scene.ref, READMIT_CORRELATION_ID
        )

        assert dict(outcomes) == {}
        assert receipts.versions_logged(CLAIM) == []
        assert scene.lake.sink.published == ()


class TestReadmitStampsProvenance:
    def test_publishes_operator_events_under_the_given_correlation_id(self) -> None:
        scene = RefreshScene(table_contract(evolution=STRICT))
        quarantined_files(scene, 2)
        receipts = OrderedReceipts(scene.lake.receipts)

        readmission_over(scene, receipts).readmit(scene.ref, READMIT_CORRELATION_ID)

        published = scene.lake.sink.published
        assert published
        assert {envelope.origin for envelope in published} == {EventOrigin.OPERATOR}
        assert {envelope.correlation_id for envelope in published} == {
            READMIT_CORRELATION_ID
        }


class TestReadmitAfterARefresh:
    def setup_method(self) -> None:
        self.scene = RefreshScene(table_contract(evolution=STRICT))
        self.plain = self.scene.put("plain.parquet", INVENTORY_FILE)
        self.extended = self.scene.put("quantity.parquet", QUANTITY_FILE)
        self.scene.ingest(self.plain)
        self.scene.ingest(self.extended)
        self.readmission = Readmission(
            receipts=self.scene.lake.receipts,
            ingest=self.scene.ingest_service(),
            clock=self.scene.lake.clock,
        )

    def test_starts_with_the_new_column_file_quarantined(self) -> None:
        assert self.readmission.plan(self.scene.ref) == (self.extended,)
        assert self.scene.table().schema == INVENTORY_SCHEMA

    def test_quarantines_the_file_again_without_a_refresh(self) -> None:
        outcomes = self.readmission.readmit(self.scene.ref, READMIT_CORRELATION_ID)

        assert dict(outcomes) == {self.extended: IngestOutcome.QUARANTINED}
        assert self.readmission.plan(self.scene.ref) == (self.extended,)
        assert self.scene.table().schema == INVENTORY_SCHEMA

    def test_registers_the_file_once_the_refresh_evolved_the_table(self) -> None:
        result = self.scene.apply(RefreshLatest(10))
        assert result.readmits is True

        outcomes = self.readmission.readmit(self.scene.ref, READMIT_CORRELATION_ID)

        committed = [
            receipt.version
            for receipt in self.scene.lake.receipts.receipts_for_table(
                self.scene.ref, ReceiptStatus.COMMITTED
            )
        ]
        assert dict(outcomes) == {self.extended: IngestOutcome.REGISTERED}
        assert quarantined_versions(self.scene) == []
        assert self.extended in committed
        assert self.scene.table().schema == INVENTORY_WITH_QUANTITY

    def test_readmits_nothing_the_second_time(self) -> None:
        self.scene.apply(RefreshLatest(10))
        self.readmission.readmit(self.scene.ref, READMIT_CORRELATION_ID)

        outcomes = self.readmission.readmit(self.scene.ref, READMIT_CORRELATION_ID)

        assert dict(outcomes) == {}
