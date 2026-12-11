from collections.abc import Callable, Collection

import pytest
from crawlio.application.schema_committer import (
    CommitDecision,
    SchemaCommit,
    SchemaCommitter,
)
from crawlio.application.table_cache import TableCache
from crawlio.domain.contract import TableContract
from crawlio.domain.identity import ObjectVersion, TableRef
from crawlio.domain.state import ChangeRecord, ChangeStatus, InlineSnapshot

from .application_fixtures import (
    ADDITIVE,
    DATABASE,
    INVENTORY_SCHEMA,
    INVENTORY_WITH_QUANTITY,
    Lake,
    parquet_bytes,
    table_contract,
)
from .schema_committer_fixtures import (
    PARTITION_VALUES,
    PRICE_SCHEMA,
    QUANTITY_ADDED,
    RecordingStateStore,
    Scene,
    schema_changed_event_ids_of,
)

COLLECTION_TYPES = [
    pytest.param(list, id="list"),
    pytest.param(tuple, id="tuple"),
    pytest.param(set, id="set"),
    pytest.param(frozenset, id="frozenset"),
]
EMPTY_COLLECTIONS = [
    pytest.param([], id="empty-list"),
    pytest.param((), id="empty-tuple"),
    pytest.param(set(), id="empty-set"),
    pytest.param(frozenset(), id="empty-frozenset"),
]
UNDELIVERABLE_STATUSES = [
    pytest.param(status, id=status.value)
    for status in ChangeStatus
    if status is not ChangeStatus.APPLYING
]
SECOND_CHANGE_ID = "second-change"
DECIDED_CHANGE_ID = "decided-change"


class Estate:
    def __init__(self) -> None:
        self.lake = Lake.create()
        self.state = RecordingStateStore(self.lake.state)
        self.inventory = table_contract("inventory", evolution=ADDITIVE)
        self.rates = table_contract("rates", evolution=ADDITIVE)
        self.samples: dict[str, ObjectVersion] = {}
        for contract in (self.inventory, self.rates):
            self.lake.create_table(contract)
            self.samples[contract.name] = self.lake.put_in_partition(
                contract, PARTITION_VALUES, "part-0.parquet", parquet_bytes({"id": [1]})
            )
        self.committer = self._new_committer()

    def start_new_invocation(self) -> None:
        self.committer = self._new_committer()

    def evolve(self, contract: TableContract) -> SchemaCommit:
        return self.committer.commit(
            contract, INVENTORY_WITH_QUANTITY, self.samples[contract.name]
        )

    def confirm(self, contract: TableContract, event_ids: Collection[str]) -> None:
        self.committer.confirm_delivered(self.ref_of(contract), event_ids)

    def statuses(self, contract: TableContract) -> list[ChangeStatus]:
        changes = self.lake.state.changes(self.ref_of(contract))

        return [change.status for change in changes]

    @staticmethod
    def ref_of(contract: TableContract) -> TableRef:
        return TableRef(contract.database, contract.name)

    def _new_committer(self) -> SchemaCommitter:
        return SchemaCommitter(
            self.lake.owned,
            TableCache(self.lake.owned),
            self.state,
            self.lake.archive,
            self.lake.clock,
        )


class TestConfirmDelivered:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.change_id = self.scene.change_id(INVENTORY_WITH_QUANTITY, self.before)
        self.applying = self.scene.record(
            self.change_id,
            ChangeStatus.APPLYING,
            (QUANTITY_ADDED,),
            INVENTORY_WITH_QUANTITY,
            InlineSnapshot.of(self.before.snapshot),
            base_version_id=self.before.version_id,
            target=INVENTORY_WITH_QUANTITY,
        )
        self.result = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.event_id = schema_changed_event_ids_of(self.result)[0]
        self.scene.state.forget_calls()

    def confirm(self, event_ids: Collection[str]) -> None:
        self.scene.committer.confirm_delivered(self.scene.ref, event_ids)

    def records(self) -> dict[str, ChangeRecord]:
        return {record.id: record for record in self.scene.changes()}

    def seed_second_applying_change(self) -> tuple[ChangeRecord, str]:
        second = self.scene.record(
            SECOND_CHANGE_ID, ChangeStatus.APPLYING, (QUANTITY_ADDED,), PRICE_SCHEMA
        )
        self.scene.lake.state.record_change(second)
        event = self.scene.schema_changed(
            SECOND_CHANGE_ID, (QUANTITY_ADDED,), INVENTORY_SCHEMA, PRICE_SCHEMA
        )

        return second, event.event_id

    def test_marks_the_change_applied_once_its_schema_changed_event_was_delivered(
        self,
    ) -> None:
        self.confirm([self.event_id])

        assert self.scene.changes() == [self.applying.with_status(ChangeStatus.APPLIED)]
        assert self.scene.state.writes == ["record_change"]

    @pytest.mark.parametrize("collection", COLLECTION_TYPES)
    def test_accepts_any_collection_of_event_ids(
        self, collection: Callable[[list[str]], Collection[str]]
    ) -> None:
        self.confirm(collection([self.event_id]))

        assert self.scene.changes() == [self.applying.with_status(ChangeStatus.APPLIED)]

    def test_confirms_the_change_among_unrelated_delivered_ids(self) -> None:
        self.confirm(["unrelated-event", self.event_id, "another-event"])

        assert self.scene.changes() == [self.applying.with_status(ChangeStatus.APPLIED)]

    def test_leaves_the_change_applying_for_an_unknown_event_id(self) -> None:
        self.confirm(["no-such-event"])

        assert self.scene.changes() == [self.applying]
        assert self.scene.state.writes == []

    def test_leaves_the_change_applying_for_its_change_id(self) -> None:
        self.confirm([self.change_id])

        assert self.scene.changes() == [self.applying]
        assert self.scene.state.writes == []

    def test_leaves_the_change_applying_for_the_ids_of_its_proposal_and_quarantine(
        self,
    ) -> None:
        proposal = self.scene.proposal(self.change_id, (QUANTITY_ADDED,))
        quarantine = self.scene.quarantine(self.change_id, (QUANTITY_ADDED,))

        self.confirm([proposal.event_id, quarantine.event_id])

        assert self.scene.changes() == [self.applying]
        assert self.scene.state.writes == []

    @pytest.mark.parametrize("event_ids", EMPTY_COLLECTIONS)
    def test_reads_no_state_for_an_empty_collection_of_event_ids(
        self, event_ids: Collection[str]
    ) -> None:
        self.confirm(event_ids)

        assert self.scene.state.calls == []
        assert self.scene.changes() == [self.applying]

    def test_reads_the_applying_changes_of_the_table_once_for_a_match(self) -> None:
        self.confirm(["unrelated-event", self.event_id, "another-event"])

        assert self.scene.state.change_queries == [
            (self.scene.ref, ChangeStatus.APPLYING)
        ]

    def test_reads_the_applying_changes_of_the_table_once_without_a_match(
        self,
    ) -> None:
        self.confirm(["unrelated-event", "another-event"])

        assert self.scene.state.change_queries == [
            (self.scene.ref, ChangeStatus.APPLYING)
        ]

    def test_confirms_every_matching_change_of_the_table_with_one_read(self) -> None:
        second, second_event_id = self.seed_second_applying_change()

        self.confirm([self.event_id, second_event_id])

        assert self.records() == {
            self.change_id: self.applying.with_status(ChangeStatus.APPLIED),
            SECOND_CHANGE_ID: second.with_status(ChangeStatus.APPLIED),
        }
        assert self.scene.state.writes == ["record_change", "record_change"]
        assert self.scene.state.change_queries == [
            (self.scene.ref, ChangeStatus.APPLYING)
        ]

    def test_leaves_another_applying_change_of_the_table_untouched(self) -> None:
        second, _ = self.seed_second_applying_change()

        self.confirm([self.event_id])

        assert self.records() == {
            self.change_id: self.applying.with_status(ChangeStatus.APPLIED),
            SECOND_CHANGE_ID: second,
        }
        assert self.scene.state.writes == ["record_change"]

    @pytest.mark.parametrize("status", UNDELIVERABLE_STATUSES)
    def test_leaves_a_change_that_is_not_applying_untouched(
        self, status: ChangeStatus
    ) -> None:
        decided = self.scene.record(
            DECIDED_CHANGE_ID, status, (QUANTITY_ADDED,), PRICE_SCHEMA
        )
        self.scene.lake.state.record_change(decided)
        decided_event_id = self.scene.schema_changed(
            DECIDED_CHANGE_ID, (QUANTITY_ADDED,), INVENTORY_SCHEMA, PRICE_SCHEMA
        ).event_id

        self.confirm([decided_event_id])

        assert self.records() == {
            self.change_id: self.applying,
            DECIDED_CHANGE_ID: decided,
        }
        assert self.scene.state.writes == []

    def test_changes_nothing_when_confirmed_again(self) -> None:
        self.confirm([self.event_id])
        self.scene.state.forget_calls()

        self.confirm([self.event_id])

        assert self.scene.changes() == [self.applying.with_status(ChangeStatus.APPLIED)]
        assert self.scene.state.writes == []

    def test_is_harmless_for_a_table_without_changes(self) -> None:
        customers = TableRef(DATABASE, "customers")

        self.scene.committer.confirm_delivered(customers, [self.event_id])

        assert self.scene.changes() == [self.applying]
        assert self.scene.state.writes == []


class TestConfirmDeliveredPerTable:
    def setup_method(self) -> None:
        self.estate = Estate()
        self.inventory_result = self.estate.evolve(self.estate.inventory)
        self.rates_result = self.estate.evolve(self.estate.rates)
        self.inventory_event_ids = schema_changed_event_ids_of(self.inventory_result)
        self.rates_event_ids = schema_changed_event_ids_of(self.rates_result)
        self.estate.state.forget_calls()

    def test_confirms_only_the_table_it_is_given_even_when_other_tables_ids_are_passed(
        self,
    ) -> None:
        self.estate.confirm(
            self.estate.inventory, [*self.inventory_event_ids, *self.rates_event_ids]
        )

        assert self.estate.statuses(self.estate.inventory) == [ChangeStatus.APPLIED]
        assert self.estate.statuses(self.estate.rates) == [ChangeStatus.APPLYING]

    def test_ignores_the_event_ids_of_another_table(self) -> None:
        self.estate.confirm(self.estate.rates, self.inventory_event_ids)

        assert self.estate.statuses(self.estate.inventory) == [ChangeStatus.APPLYING]
        assert self.estate.statuses(self.estate.rates) == [ChangeStatus.APPLYING]
        assert self.estate.state.writes == []

    def test_keeps_redelivering_the_table_that_was_not_confirmed(self) -> None:
        self.estate.confirm(self.estate.inventory, self.inventory_event_ids)
        self.estate.start_new_invocation()

        inventory_again = self.estate.evolve(self.estate.inventory)
        rates_again = self.estate.evolve(self.estate.rates)

        assert inventory_again.decision is CommitDecision.UNCHANGED
        assert inventory_again.events == ()
        assert rates_again.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(rates_again) == self.rates_event_ids


class TestRedeliveryBeforeConfirmation:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.before = self.scene.create_table()
        self.first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.event_ids = schema_changed_event_ids_of(self.first)

    def statuses(self) -> list[ChangeStatus]:
        return [change.status for change in self.scene.changes()]

    def test_a_retried_invocation_emits_schema_changed_again_with_the_same_event_id(
        self,
    ) -> None:
        self.scene.start_new_invocation()

        retried = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert len(self.event_ids) == 1
        assert retried.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(retried) == self.event_ids

    def test_a_retried_invocation_leaves_the_change_applying(self) -> None:
        self.scene.start_new_invocation()

        self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert self.statuses() == [ChangeStatus.APPLYING]
        assert len(self.scene.changes()) == 1

    def test_every_retried_invocation_emits_the_same_event_id_until_it_is_confirmed(
        self,
    ) -> None:
        emitted: list[list[str]] = []
        for _ in range(3):
            self.scene.start_new_invocation()
            retried = self.scene.commit(INVENTORY_WITH_QUANTITY)
            emitted.append(schema_changed_event_ids_of(retried))

        assert emitted == [self.event_ids] * 3
        assert self.statuses() == [ChangeStatus.APPLYING]

    def test_the_same_invocation_repeats_the_evolution_until_it_is_confirmed(
        self,
    ) -> None:
        repeated = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert repeated.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(repeated) == self.event_ids
        assert self.statuses() == [ChangeStatus.APPLYING]

    def test_a_retried_invocation_confirms_with_the_ids_of_the_first_attempt(
        self,
    ) -> None:
        self.scene.start_new_invocation()
        self.scene.commit(INVENTORY_WITH_QUANTITY)

        self.scene.committer.confirm_delivered(self.scene.ref, self.event_ids)

        assert self.statuses() == [ChangeStatus.APPLIED]


class TestAfterConfirmation:
    def setup_method(self) -> None:
        self.scene = Scene(table_contract(evolution=ADDITIVE))
        self.scene.create_table()
        self.first = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.event_ids = schema_changed_event_ids_of(self.first)

    def test_the_same_invocation_reports_nothing_for_the_same_observation(self) -> None:
        self.scene.confirm(self.first)

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())

    def test_a_new_invocation_reports_nothing_for_the_same_observation(self) -> None:
        self.scene.confirm(self.first)
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again == SchemaCommit(CommitDecision.UNCHANGED, self.scene.table())
        assert [change.status for change in self.scene.changes()] == [
            ChangeStatus.APPLIED
        ]

    def test_a_retried_invocation_that_was_confirmed_keeps_later_invocations_quiet(
        self,
    ) -> None:
        self.scene.start_new_invocation()
        retried = self.scene.commit(INVENTORY_WITH_QUANTITY)
        self.scene.confirm(retried)
        self.scene.start_new_invocation()

        later = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert later.decision is CommitDecision.UNCHANGED
        assert later.events == ()

    def test_unrelated_ids_do_not_stop_the_redelivery_in_the_same_invocation(
        self,
    ) -> None:
        self.scene.committer.confirm_delivered(self.scene.ref, ["unrelated-event"])

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(again) == self.event_ids

    def test_unrelated_ids_do_not_stop_the_redelivery_in_a_new_invocation(self) -> None:
        self.scene.committer.confirm_delivered(self.scene.ref, ["unrelated-event"])
        self.scene.start_new_invocation()

        again = self.scene.commit(INVENTORY_WITH_QUANTITY)

        assert again.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(again) == self.event_ids

    def test_a_new_invocation_redelivers_only_the_observation_that_is_still_pending(
        self,
    ) -> None:
        pending = self.scene.commit(PRICE_SCHEMA)
        pending_event_ids = schema_changed_event_ids_of(pending)
        self.scene.confirm(self.first)
        self.scene.start_new_invocation()

        delivered_again = self.scene.commit(INVENTORY_WITH_QUANTITY)
        pending_again = self.scene.commit(PRICE_SCHEMA)

        assert pending.decision is CommitDecision.EVOLVED
        assert pending_event_ids != self.event_ids
        assert delivered_again == SchemaCommit(
            CommitDecision.UNCHANGED, self.scene.table()
        )
        assert pending_again.decision is CommitDecision.EVOLVED
        assert schema_changed_event_ids_of(pending_again) == pending_event_ids
