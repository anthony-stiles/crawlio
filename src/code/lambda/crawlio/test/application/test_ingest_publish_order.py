import pytest
from crawlio.application.ingest import IngestOutcome
from crawlio.domain.contract import TableContract
from crawlio.domain.events import EventType
from crawlio.domain.state import ChangeStatus

from .application_fixtures import ADDITIVE_BOOTSTRAP, Lake, table_contract
from .ingest_fixtures import (
    CONTRACT,
    MANUAL_CONTRACT,
    OTHER_VALUES,
    QUANTITY_FILE,
    TABLE_REF,
    VALUES,
    ScriptedState,
    active_lake,
    ingest_service,
    put_rows,
)

BOOTSTRAP_CONTRACT = table_contract(evolution=ADDITIVE_BOOTSTRAP)

COMMIT_EVENTS = [
    pytest.param(CONTRACT, EventType.SCHEMA_CHANGED, id="evolution"),
    pytest.param(MANUAL_CONTRACT, EventType.SCHEMA_CHANGE_PROPOSED, id="proposal"),
]
SECOND_PARTITIONS = [
    pytest.param(VALUES, 1, id="same-partition"),
    pytest.param(OTHER_VALUES, 2, id="other-partition"),
]


class TestPublishOrderOfABatch:
    @pytest.mark.parametrize(("second_values", "announcements"), SECOND_PARTITIONS)
    @pytest.mark.parametrize(("contract", "commit_event"), COMMIT_EVENTS)
    def test_publishes_the_commit_event_of_a_later_object_before_every_announcement(
        self,
        contract: TableContract,
        commit_event: EventType,
        second_values: tuple[str, ...],
        announcements: int,
    ) -> None:
        lake = active_lake(contract)
        unchanged = put_rows(lake, contract, VALUES, "a.parquet")
        changing = lake.put_in_partition(
            contract, second_values, "b.parquet", QUANTITY_FILE
        )
        events = [lake.created(unchanged), lake.created(changing)]

        outcomes = ingest_service(lake, contract).handle_batch(events)

        assert set(outcomes.values()) == {IngestOutcome.REGISTERED}
        assert [envelope.type for envelope in lake.sink.published] == [
            commit_event,
            *[EventType.PARTITION_AVAILABLE] * announcements,
        ]

    def test_publishes_the_bootstrap_event_before_the_announcements_of_every_object(
        self,
    ) -> None:
        lake = Lake.create()
        state = ScriptedState()
        lake.state = state
        first = put_rows(lake, BOOTSTRAP_CONTRACT, VALUES, "a.parquet")
        second = put_rows(lake, BOOTSTRAP_CONTRACT, OTHER_VALUES, "b.parquet")
        events = [lake.created(first), lake.created(second)]

        outcomes = ingest_service(lake, BOOTSTRAP_CONTRACT).handle_batch(events)

        assert set(outcomes.values()) == {IngestOutcome.REGISTERED}
        assert [envelope.type for envelope in lake.sink.published] == [
            EventType.SCHEMA_CHANGED,
            EventType.PARTITION_AVAILABLE,
            EventType.PARTITION_AVAILABLE,
        ]
        assert state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
