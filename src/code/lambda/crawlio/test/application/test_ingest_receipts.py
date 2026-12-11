from collections.abc import Sequence

import pytest
from crawlio.adapters.memory.catalog import InMemoryCatalog
from crawlio.application.ingest import IngestOutcome
from crawlio.application.owned_catalog import OwnedCatalog
from crawlio.domain.catalog import CatalogPartition, CatalogTable
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.object_events import ObjectEvent
from crawlio.domain.state import Receipt, ReceiptStatus
from crawlio.ports.catalog import NotOwned

from .application_fixtures import (
    ADDITIVE,
    DEPLOYMENT,
    UNPARTITIONED_LAYOUT,
    Lake,
    partition_key,
    table_contract,
)
from .ingest_fixtures import (
    CONTRACT,
    LATER,
    NOT_PARQUET,
    QUANTITY_FILE,
    RATES_CONTRACT,
    RATES_REF,
    STRICT_CONTRACT,
    TABLE_REF,
    VALUES,
    RecordingReceipts,
    ScriptedSink,
    active_lake,
    ingest_service,
    inventory_rows,
    put_rows,
)

FOREIGN_DEPLOYMENT = "other-prod"
UNPARTITIONED_CONTRACT = table_contract(layout=UNPARTITIONED_LAYOUT, evolution=ADDITIVE)

OWNED_TABLES = [
    pytest.param(CONTRACT, TABLE_REF, id="inventory"),
    pytest.param(RATES_CONTRACT, RATES_REF, id="rates"),
]
FOREIGN_OWNERS = [
    pytest.param(FOREIGN_DEPLOYMENT, id="foreign-owner"),
    pytest.param(None, id="missing-owner"),
]
REPLAYED_CASES = [
    pytest.param(
        CONTRACT,
        inventory_rows(3),
        EventType.PARTITION_AVAILABLE,
        IngestOutcome.REGISTERED,
        ReceiptStatus.COMMITTED,
        id="committed",
    ),
    pytest.param(
        CONTRACT,
        NOT_PARQUET,
        EventType.OBJECT_REJECTED,
        IngestOutcome.REJECTED,
        ReceiptStatus.REJECTED,
        id="rejected",
    ),
    pytest.param(
        STRICT_CONTRACT,
        QUANTITY_FILE,
        EventType.SCHEMA_QUARANTINED,
        IngestOutcome.QUARANTINED,
        ReceiptStatus.QUARANTINED,
        id="quarantined",
    ),
]


class DisownedOnRegistration(InMemoryCatalog):
    def create_partitions(
        self, table: CatalogTable, partitions: Sequence[CatalogPartition]
    ) -> None:
        raise NotOwned(table.ref, None, DEPLOYMENT)


def versions_with(
    lake: Lake, table: TableRef, status: ReceiptStatus
) -> list[ObjectVersion]:
    return [
        receipt.version for receipt in lake.receipts.receipts_for_table(table, status)
    ]


def completing(
    lake: Lake, contract: TableContract, event: ObjectEvent
) -> list[Receipt]:
    receipts = RecordingReceipts(lake.receipts)
    ingest_service(lake, contract, receipts=receipts).handle_batch([event])

    return receipts.completed


class TestCommittedReceipts:
    @pytest.mark.parametrize(("contract", "table"), OWNED_TABLES)
    def test_carry_the_table_of_a_registered_partition(
        self, contract: TableContract, table: TableRef
    ) -> None:
        lake = active_lake(contract)
        version = put_rows(lake, contract, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, contract).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert versions_with(lake, table, ReceiptStatus.COMMITTED) == [version]

    def test_carry_the_table_of_an_unpartitioned_table(self) -> None:
        lake = active_lake(UNPARTITIONED_CONTRACT)
        key = partition_key(UNPARTITIONED_CONTRACT, (), "part-0.parquet")
        version = lake.put(key, inventory_rows(3))
        event = lake.created(version)

        outcomes = ingest_service(lake, UNPARTITIONED_CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REGISTERED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.COMMITTED) == [version]


class TestQuarantinedReceipts:
    def test_carry_the_table_of_an_object_quarantined_by_its_evolution_policy(
        self,
    ) -> None:
        lake = active_lake(STRICT_CONTRACT)
        version = lake.put_in_partition(
            STRICT_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )
        event = lake.created(version)

        outcomes = ingest_service(lake, STRICT_CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.QUARANTINED) == [version]

    def test_carry_the_table_of_an_object_whose_table_is_missing(self) -> None:
        lake = Lake.create()
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.QUARANTINED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.QUARANTINED) == [version]


class TestIgnoredReceipts:
    @pytest.mark.parametrize("owner", FOREIGN_OWNERS)
    def test_carry_the_table_of_an_object_of_a_table_owned_by_someone_else(
        self, owner: str | None
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT, owner=owner)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.NOT_OWNED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.IGNORED) == [version]

    def test_carry_the_table_of_an_object_whose_table_was_taken_over_while_registering(
        self,
    ) -> None:
        catalog = DisownedOnRegistration()
        lake = Lake.create()
        lake.catalog = catalog
        lake.owned = OwnedCatalog(catalog, DEPLOYMENT)
        lake.create_table(CONTRACT)
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.NOT_OWNED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.IGNORED) == [version]


class TestRejectedReceipts:
    def test_carry_the_table_of_an_object_that_failed_inspection(self) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", NOT_PARQUET)
        event = lake.created(version)

        outcomes = ingest_service(lake, CONTRACT).handle_batch([event])

        assert outcomes == {event: IngestOutcome.REJECTED}
        assert versions_with(lake, TABLE_REF, ReceiptStatus.REJECTED) == [version]


class TestReplayedReceipts:
    @pytest.mark.parametrize(
        ("contract", "data", "withheld", "outcome", "status"), REPLAYED_CASES
    )
    def test_carry_the_table_of_the_object_whose_staged_envelopes_were_replayed(
        self,
        contract: TableContract,
        data: bytes,
        withheld: EventType,
        outcome: IngestOutcome,
        status: ReceiptStatus,
    ) -> None:
        lake = active_lake(contract)
        version = lake.put_in_partition(contract, VALUES, "a.parquet", data)
        sink = ScriptedSink()
        sink.rejected_types = {withheld}
        service = ingest_service(lake, contract, sink=sink)
        failed = lake.created(version)
        failure = service.handle_batch([failed])
        interim = versions_with(lake, TABLE_REF, status)
        lake.clock.advance(LATER)
        lake.objects.delete(version.key)
        sink.recover()
        redelivery = lake.created(version, "message-2")

        replayed = service.handle_batch([redelivery])

        assert failure == {failed: IngestOutcome.RETRY}
        assert interim == []
        assert replayed == {redelivery: outcome}
        assert versions_with(lake, TABLE_REF, status) == [version]


class TestReceiptsOfObjectsThatRegisterNothing:
    def test_a_quarantined_object_is_receipted_with_its_table_only(self) -> None:
        lake = active_lake(STRICT_CONTRACT)
        version = lake.put_in_partition(
            STRICT_CONTRACT, VALUES, "a.parquet", QUANTITY_FILE
        )

        completed = completing(lake, STRICT_CONTRACT, lake.created(version))

        assert completed == [
            Receipt(
                version,
                ReceiptStatus.QUARANTINED,
                table=TABLE_REF,
                last_modified=version.last_modified,
            )
        ]

    def test_an_object_of_a_missing_table_is_receipted_with_its_table_only(
        self,
    ) -> None:
        lake = Lake.create()
        version = put_rows(lake, CONTRACT, VALUES, "part-0.parquet")

        completed = completing(lake, CONTRACT, lake.created(version))

        assert completed == [
            Receipt(
                version,
                ReceiptStatus.QUARANTINED,
                table=TABLE_REF,
                last_modified=version.last_modified,
            )
        ]

    def test_a_rejected_object_is_receipted_with_its_table_only(self) -> None:
        lake = active_lake(CONTRACT)
        version = lake.put_in_partition(CONTRACT, VALUES, "part-0.parquet", NOT_PARQUET)

        completed = completing(lake, CONTRACT, lake.created(version))

        assert completed == [
            Receipt(
                version,
                ReceiptStatus.REJECTED,
                table=TABLE_REF,
                last_modified=version.last_modified,
            )
        ]

    def test_an_object_of_a_foreign_table_is_receipted_with_its_table_only(
        self,
    ) -> None:
        lake = Lake.create()
        lake.create_table(CONTRACT, owner=FOREIGN_DEPLOYMENT)
        version = lake.put_in_partition(CONTRACT, VALUES, "a.parquet", QUANTITY_FILE)

        completed = completing(lake, CONTRACT, lake.created(version))

        assert completed == [
            Receipt(
                version,
                ReceiptStatus.IGNORED,
                table=TABLE_REF,
                last_modified=version.last_modified,
            )
        ]
