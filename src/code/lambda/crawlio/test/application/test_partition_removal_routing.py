from dataclasses import replace

import pytest
from crawlio.application.partition_removal import (
    PartitionRemoval,
    Removal,
    RemovalError,
    RemovalOutcome,
)
from crawlio.domain.contract import TableContract, TableMode
from crawlio.domain.events import PartitionEmptyCandidate, PartitionRemoved
from crawlio.domain.file_format import Compression, CsvFormat, JsonFormat
from crawlio.domain.identity import ObjectKey, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.domain.object_events import ObjectEventKind
from crawlio.domain.state import PartitionState, PartitionStatus

from .application_fixtures import (
    BUCKET,
    DATABASE,
    DEPLOYMENT,
    INVENTORY_SCHEMA,
    NOW,
    SHADOW_DATABASE,
    UNPARTITIONED_LAYOUT,
    Lake,
    partition_key,
    table_contract,
    table_ref_of,
)
from .partition_removal_fixtures import (
    CONTRACT,
    DIRECTORY,
    FOREIGN_OWNERS,
    IGNORED_LOCATED,
    IGNORED_UNRESOLVED,
    INVENTORY_REF,
    LIFECYCLE_EXPIRED_REASON,
    NOT_OWNED_LOCATED,
    VALUES,
    RemovalReport,
    new_removal,
    object_event,
    object_key,
    removed_report,
    report_of,
    saved_state,
    seed_partition,
)

RATES_CONTRACT = table_contract("rates")
UNPARTITIONED_CONTRACT = table_contract(layout=UNPARTITIONED_LAYOUT)
CSV_CONTRACT = table_contract(
    "customers",
    file_format=CsvFormat(compression=Compression.GZIP),
    baseline=INVENTORY_SCHEMA,
)
JSON_CONTRACT = table_contract("rates", file_format=JsonFormat())
FINANCE_RATES_CONTRACT = replace(
    table_contract("rates"), location=S3Location(BUCKET, "warehouse/finance/rates/")
)
FINANCE_CUSTOMERS_CONTRACT = replace(
    table_contract("customers"),
    location=S3Location(BUCKET, "warehouse/finance/customers/"),
)
FINANCE_RATES_DIRECTORY = S3Location(
    BUCKET,
    "warehouse/finance/rates/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
RATES_DIRECTORY = S3Location(
    BUCKET,
    "lake/rates/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/",
)
FINANCE_RATES_PARTITION = PartitionRef(
    TableRef(DATABASE, "rates"), FINANCE_RATES_CONTRACT.layout.names, VALUES
)

EVENT_KINDS = [
    pytest.param(ObjectEventKind.REMOVED, id="removed"),
    pytest.param(ObjectEventKind.LIFECYCLE_EXPIRED, id="lifecycle-expired"),
]
FORMAT_FILE_NAMES = [
    pytest.param(CSV_CONTRACT, "part-0.csv.gz", "part-1.csv.gz", id="gzip-csv"),
    pytest.param(
        CSV_CONTRACT, "part-0.csv.gz", "part-00001", id="csv-without-extension"
    ),
    pytest.param(JSON_CONTRACT, "part-0.json", "part-1.json", id="json"),
    pytest.param(JSON_CONTRACT, "part-0.json", "part-1.jsonl", id="json-lines"),
]
UNRESOLVED_KEYS = [
    pytest.param(
        ObjectKey(
            "other-lake",
            "lake/inventory/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/part-0.parquet",
        ),
        id="other-bucket",
    ),
    pytest.param(ObjectKey(BUCKET, "elsewhere/part-0.parquet"), id="outside-any-table"),
    pytest.param(partition_key(CONTRACT, VALUES, "_SUCCESS"), id="success-marker"),
    pytest.param(
        partition_key(CONTRACT, VALUES, "part-0.parquet_$folder$"), id="folder-marker"
    ),
    pytest.param(partition_key(CONTRACT, VALUES, ""), id="directory-marker"),
    pytest.param(
        partition_key(CONTRACT, VALUES, "part-0.parquet.crc"),
        id="excluded-by-the-contract",
    ),
    pytest.param(
        partition_key(CONTRACT, VALUES, "archive/part-0.parquet"), id="nested-deeper"
    ),
    pytest.param(
        ObjectKey(BUCKET, "lake/inventory/part-0.parquet"),
        id="misplaced-at-the-table-root",
    ),
    pytest.param(
        ObjectKey(
            BUCKET,
            "lake/inventory/arrivalYear=2026/arrivalMonth=10/part-0.parquet",
        ),
        id="misplaced-above-the-partitions",
    ),
    pytest.param(
        ObjectKey(
            BUCKET,
            "lake/inventory-archive/arrivalYear=2026/arrivalMonth=10/arrivalDay=27/arrivalHour=14/part-0.parquet",
        ),
        id="sibling-location-sharing-a-name-prefix",
    ),
    pytest.param(
        ObjectKey(
            BUCKET,
            "lake/inventory/arrivalYear=26/arrivalMonth=10/arrivalDay=27/arrivalHour=14/part-0.parquet",
        ),
        id="invalid-partition-value",
    ),
]


@pytest.fixture
def lake() -> Lake:
    return Lake.create()


@pytest.fixture
def removal(lake: Lake) -> PartitionRemoval:
    return new_removal(lake, CONTRACT)


class TestPartitionRemovalUnresolvedKeys:
    @pytest.mark.parametrize("kind", EVENT_KINDS)
    @pytest.mark.parametrize("key", UNRESOLVED_KEYS)
    def test_ignores_keys_that_are_not_data_objects_of_a_partition(
        self,
        lake: Lake,
        removal: PartitionRemoval,
        kind: ObjectEventKind,
        key: ObjectKey,
    ) -> None:
        seed_partition(lake)

        result = removal.handle(object_event(lake, kind, key))

        assert result == IGNORED_UNRESOLVED
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert saved_state(lake) is None

    @pytest.mark.parametrize("kind", EVENT_KINDS)
    def test_ignores_removals_when_the_catalog_has_no_table(
        self, lake: Lake, removal: PartitionRemoval, kind: ObjectEventKind
    ) -> None:
        result = removal.handle(object_event(lake, kind, object_key()))

        assert result == IGNORED_LOCATED
        assert saved_state(lake) is None

    @pytest.mark.parametrize("kind", EVENT_KINDS)
    def test_ignores_removals_from_an_unpartitioned_table(
        self, lake: Lake, kind: ObjectEventKind
    ) -> None:
        lake.create_table(UNPARTITIONED_CONTRACT)
        unpartitioned_removal = new_removal(lake, UNPARTITIONED_CONTRACT)
        key = partition_key(UNPARTITIONED_CONTRACT, (), "part-0.parquet")

        result = unpartitioned_removal.handle(object_event(lake, kind, key))

        assert result == Removal(
            outcome=RemovalOutcome.IGNORED, contract=UNPARTITIONED_CONTRACT
        )
        assert lake.state.find_partition(INVENTORY_REF, ()) is None


class TestPartitionRemovalOwnership:
    @pytest.mark.parametrize("kind", EVENT_KINDS)
    @pytest.mark.parametrize("owner", FOREIGN_OWNERS)
    def test_reports_not_owned_and_writes_nothing_for_a_table_of_another_owner(
        self,
        lake: Lake,
        removal: PartitionRemoval,
        kind: ObjectEventKind,
        owner: str | None,
    ) -> None:
        seed_partition(lake, owner)

        result = removal.handle(object_event(lake, kind, object_key()))

        assert result == NOT_OWNED_LOCATED
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}
        assert saved_state(lake) is None

    @pytest.mark.parametrize("kind", EVENT_KINDS)
    def test_reports_not_owned_even_while_another_data_object_remains(
        self, lake: Lake, removal: PartitionRemoval, kind: ObjectEventKind
    ) -> None:
        seed_partition(lake, "other-prod")
        lake.put(object_key("part-1.parquet"), b"remaining")

        result = removal.handle(object_event(lake, kind, object_key()))

        assert result == NOT_OWNED_LOCATED

    @pytest.mark.parametrize("kind", EVENT_KINDS)
    def test_ignores_an_unresolved_key_of_a_table_of_another_owner(
        self, lake: Lake, removal: PartitionRemoval, kind: ObjectEventKind
    ) -> None:
        seed_partition(lake, "other-prod")

        result = removal.handle(object_event(lake, kind, object_key("_SUCCESS")))

        assert result == IGNORED_UNRESOLVED

    def test_removes_partitions_of_tables_that_the_deployment_owns(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake, DEPLOYMENT)

        result = removal.handle(lake.expired(object_key()))

        assert report_of(result) == removed_report(NOW)


class TestPartitionRemovalSiblingTables:
    def test_marks_a_partition_empty_while_a_sibling_table_holds_data_for_the_same_values(
        self, lake: Lake
    ) -> None:
        lake.create_table(FINANCE_RATES_CONTRACT)
        lake.add_catalog_partition(FINANCE_RATES_CONTRACT, VALUES)
        lake.create_table(FINANCE_CUSTOMERS_CONTRACT)
        lake.put_in_partition(
            FINANCE_CUSTOMERS_CONTRACT, VALUES, "part-0.parquet", b"customers"
        )
        sibling_removal = new_removal(
            lake, FINANCE_RATES_CONTRACT, FINANCE_CUSTOMERS_CONTRACT
        )
        rates_key = partition_key(FINANCE_RATES_CONTRACT, VALUES, "part-0.parquet")

        result = sibling_removal.handle(lake.removed(rates_key))

        assert result == Removal(
            outcome=RemovalOutcome.MARKED_EMPTY,
            contract=FINANCE_RATES_CONTRACT,
            events=(
                PartitionEmptyCandidate(
                    FINANCE_RATES_PARTITION,
                    FINANCE_RATES_DIRECTORY,
                    empty_since=NOW,
                    occurred_at=NOW,
                ),
            ),
        )
        assert (
            lake.state.find_partition(table_ref_of(FINANCE_CUSTOMERS_CONTRACT), VALUES)
            is None
        )

    def test_removes_a_partition_while_a_sibling_table_holds_data_for_the_same_values(
        self, lake: Lake
    ) -> None:
        lake.create_table(FINANCE_RATES_CONTRACT)
        lake.add_catalog_partition(FINANCE_RATES_CONTRACT, VALUES)
        lake.create_table(FINANCE_CUSTOMERS_CONTRACT)
        lake.add_catalog_partition(FINANCE_CUSTOMERS_CONTRACT, VALUES)
        lake.put_in_partition(
            FINANCE_CUSTOMERS_CONTRACT, VALUES, "part-0.parquet", b"customers"
        )
        sibling_removal = new_removal(
            lake, FINANCE_RATES_CONTRACT, FINANCE_CUSTOMERS_CONTRACT
        )
        rates_key = partition_key(FINANCE_RATES_CONTRACT, VALUES, "part-0.parquet")

        result = sibling_removal.handle(lake.expired(rates_key))

        event = PartitionRemoved(
            FINANCE_RATES_PARTITION,
            FINANCE_RATES_DIRECTORY,
            reason=LIFECYCLE_EXPIRED_REASON,
            occurred_at=NOW,
        )
        assert report_of(result) == RemovalReport(
            RemovalOutcome.REMOVED,
            FINANCE_RATES_CONTRACT,
            (event,),
            event,
            PartitionState(
                FINANCE_RATES_PARTITION,
                PartitionStatus.REMOVED,
                FINANCE_RATES_DIRECTORY,
                None,
                NOW,
            ),
        )
        assert lake.catalog_partition_values(FINANCE_RATES_CONTRACT) == set()
        assert lake.catalog_partition_values(FINANCE_CUSTOMERS_CONTRACT) == {VALUES}

    def test_confirming_a_sibling_table_removal_records_the_state_of_that_table_only(
        self, lake: Lake
    ) -> None:
        lake.create_table(FINANCE_RATES_CONTRACT)
        lake.add_catalog_partition(FINANCE_RATES_CONTRACT, VALUES)
        lake.create_table(FINANCE_CUSTOMERS_CONTRACT)
        lake.add_catalog_partition(FINANCE_CUSTOMERS_CONTRACT, VALUES)
        sibling_removal = new_removal(
            lake, FINANCE_RATES_CONTRACT, FINANCE_CUSTOMERS_CONTRACT
        )
        rates_key = partition_key(FINANCE_RATES_CONTRACT, VALUES, "part-0.parquet")
        result = sibling_removal.handle(lake.expired(rates_key))

        sibling_removal.confirm(result)

        rates_state = lake.state.find_partition(TableRef(DATABASE, "rates"), VALUES)
        assert rates_state is not None
        assert rates_state.status is PartitionStatus.REMOVED
        assert rates_state.location == FINANCE_RATES_DIRECTORY
        assert (
            lake.state.find_partition(table_ref_of(FINANCE_CUSTOMERS_CONTRACT), VALUES)
            is None
        )


class TestPartitionRemovalFileFormats:
    @pytest.mark.parametrize(
        ("contract", "first_name", "second_name"), FORMAT_FILE_NAMES
    )
    def test_marks_a_csv_or_json_partition_empty_once_its_final_data_object_is_removed(
        self,
        lake: Lake,
        contract: TableContract,
        first_name: str,
        second_name: str,
    ) -> None:
        lake.create_table(contract)
        lake.add_catalog_partition(contract, VALUES)
        first = lake.put_in_partition(contract, VALUES, first_name, b"one")
        second = lake.put_in_partition(contract, VALUES, second_name, b"two")
        formatted_removal = new_removal(lake, contract)
        lake.objects.delete(first.key)
        after_first_removal = formatted_removal.handle(lake.removed(first.key))
        lake.objects.delete(second.key)

        after_second_removal = formatted_removal.handle(lake.removed(second.key))

        assert after_first_removal == Removal(RemovalOutcome.IGNORED, contract)
        assert after_second_removal.outcome is RemovalOutcome.MARKED_EMPTY
        assert after_second_removal.contract == contract
        assert lake.state.find_partition(table_ref_of(contract), VALUES) is not None

    @pytest.mark.parametrize(
        ("contract", "first_name", "second_name"), FORMAT_FILE_NAMES
    )
    def test_removes_a_csv_or_json_partition_once_its_final_data_object_expires(
        self,
        lake: Lake,
        contract: TableContract,
        first_name: str,
        second_name: str,
    ) -> None:
        lake.create_table(contract)
        lake.add_catalog_partition(contract, VALUES)
        first = lake.put_in_partition(contract, VALUES, first_name, b"one")
        second = lake.put_in_partition(contract, VALUES, second_name, b"two")
        formatted_removal = new_removal(lake, contract)
        lake.objects.delete(first.key)
        after_first_expiry = formatted_removal.handle(lake.expired(first.key))
        lake.objects.delete(second.key)

        after_second_expiry = formatted_removal.handle(lake.expired(second.key))

        assert after_first_expiry == Removal(RemovalOutcome.IGNORED, contract)
        assert after_second_expiry.outcome is RemovalOutcome.REMOVED
        assert after_second_expiry.contract == contract
        assert after_second_expiry.pending is not None
        assert lake.catalog_partition_values(contract) == set()


class TestPartitionRemovalRouting:
    def test_rejects_created_events_for_keys_outside_every_table(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        version = lake.put(ObjectKey(BUCKET, "elsewhere/part-0.parquet"), b"data")

        with pytest.raises(RemovalError):
            removal.handle(lake.created(version))

    def test_rejects_created_events(
        self, lake: Lake, removal: PartitionRemoval
    ) -> None:
        seed_partition(lake)
        version = lake.put(object_key(), b"data")

        with pytest.raises(RemovalError):
            removal.handle(lake.created(version))

        assert saved_state(lake) is None
        assert lake.catalog_partition_values(CONTRACT) == {VALUES}

    def test_acts_on_the_table_that_owns_the_removed_key(self, lake: Lake) -> None:
        lake.create_table(CONTRACT)
        lake.add_catalog_partition(CONTRACT, VALUES)
        lake.create_table(RATES_CONTRACT)
        lake.add_catalog_partition(RATES_CONTRACT, VALUES)
        two_table_removal = new_removal(lake, CONTRACT, RATES_CONTRACT)
        rates_key = partition_key(RATES_CONTRACT, VALUES, "part-0.parquet")

        result = two_table_removal.handle(lake.removed(rates_key))

        rates_partition = PartitionRef(
            TableRef(DATABASE, "rates"), RATES_CONTRACT.layout.names, VALUES
        )
        assert result == Removal(
            outcome=RemovalOutcome.MARKED_EMPTY,
            contract=RATES_CONTRACT,
            events=(
                PartitionEmptyCandidate(
                    rates_partition, RATES_DIRECTORY, empty_since=NOW, occurred_at=NOW
                ),
            ),
        )
        assert saved_state(lake) is None

    def test_returns_the_shadow_contract_for_a_shadow_table(self, lake: Lake) -> None:
        shadow = table_contract(database=SHADOW_DATABASE, mode=TableMode.SHADOW)
        lake.create_table(shadow)
        lake.add_catalog_partition(shadow, VALUES)
        shadow_removal = new_removal(lake, shadow)
        shadow_partition = PartitionRef(
            TableRef(SHADOW_DATABASE, "inventory"), shadow.layout.names, VALUES
        )

        result = shadow_removal.handle(
            lake.removed(partition_key(shadow, VALUES, "part-0.parquet"))
        )

        assert result == Removal(
            outcome=RemovalOutcome.MARKED_EMPTY,
            contract=shadow,
            events=(
                PartitionEmptyCandidate(
                    shadow_partition, DIRECTORY, empty_since=NOW, occurred_at=NOW
                ),
            ),
        )
