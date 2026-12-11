from collections import Counter

import pytest
from crawlio.application.ingest_work import RepublishOutcome
from crawlio.domain.events import EventType
from crawlio.domain.state import ChangeStatus, ClaimStatus

from .ingest_fixtures import (
    CONTRACT,
    OTHER_VALUES,
    QUANTITY_FILE,
    RATES_CONTRACT,
    RATES_REF,
    TABLE_REF,
    ScriptedSink,
    type_counts,
)
from .republish_fixtures import Bench, ids_of

REPUBLISHED = RepublishOutcome.REPUBLISHED
FAILED = RepublishOutcome.FAILED
SCHEMA_CHANGED = EventType.SCHEMA_CHANGED
PARTITION_AVAILABLE = EventType.PARTITION_AVAILABLE


class TestRepublishedDeliveryOrder:
    @pytest.mark.parametrize("evolving_first", [True, False], ids=["first", "last"])
    def test_sends_every_version_in_one_attempt_with_partition_available_last(
        self, evolving_first: bool
    ) -> None:
        bench = Bench.create()
        evolving, plain = bench.stage(
            bench.put("a.parquet", data=QUANTITY_FILE),
            bench.put("b.parquet", OTHER_VALUES),
        )
        versions = [evolving, plain] if evolving_first else [plain, evolving]

        outcomes = bench.republisher().republish(versions)

        (attempt,) = bench.sink.attempts
        assert dict(outcomes) == {evolving: REPUBLISHED, plain: REPUBLISHED}
        assert [each.type for each in attempt] == [
            SCHEMA_CHANGED,
            PARTITION_AVAILABLE,
            PARTITION_AVAILABLE,
        ]

    def test_keeps_the_input_order_among_envelopes_of_the_same_type(self) -> None:
        bench = Bench.create()
        first, second = bench.staged_pair()
        staged_second = bench.pending(second)
        staged_first = bench.pending(first)

        bench.republisher().republish([second, first])

        (attempt,) = bench.sink.attempts
        assert [each.id for each in attempt] == [
            *(each.id for each in staged_second),
            *(each.id for each in staged_first),
        ]


class TestRepublishedSchemaChanges:
    def test_applies_the_change_once_the_envelopes_are_delivered(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        staged = bench.pending(version)
        before = bench.state.change_statuses(TABLE_REF)

        outcomes = bench.republisher().republish([version])

        assert before == [ChangeStatus.APPLYING]
        assert dict(outcomes) == {version: REPUBLISHED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert ids_of(bench.sink.accepted) == ids_of(staged)
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize(
        "rejected",
        [
            pytest.param({SCHEMA_CHANGED}, id="schema-changed-rejected"),
            pytest.param({PARTITION_AVAILABLE}, id="partition-available-rejected"),
        ],
    )
    def test_keeps_the_change_applying_when_the_sink_rejects_an_envelope(
        self, rejected: set[EventType]
    ) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        staged = bench.pending(version)
        bench.sink.rejected_types = rejected

        outcomes = bench.republisher().republish([version])

        probe = bench.probe(version)
        assert dict(outcomes) == {version: FAILED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]
        assert (probe.status, probe.pending) == (ClaimStatus.ACQUIRED, staged)

    def test_keeps_the_change_applying_when_the_sink_is_down(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        bench.sink.raising = True

        outcomes = bench.republisher().republish([version])

        assert dict(outcomes) == {version: FAILED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLYING]

    def test_applies_the_change_when_a_rejected_envelope_is_republished(self) -> None:
        bench = Bench.create()
        (version,) = bench.stage(bench.put("a.parquet", data=QUANTITY_FILE))
        bench.sink.rejected_types = {PARTITION_AVAILABLE}
        service = bench.republisher()
        service.republish([version])
        bench.sink.recover()

        outcomes = service.republish([version])

        assert dict(outcomes) == {version: REPUBLISHED}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert bench.claim_status(version) is ClaimStatus.FINALIZED

    def test_leaves_only_the_version_whose_confirmation_failed_publishing(
        self,
    ) -> None:
        bench = Bench.create(CONTRACT, RATES_CONTRACT)
        inventory, rates = bench.stage(
            bench.put("a.parquet", data=QUANTITY_FILE),
            bench.put("a.parquet", data=QUANTITY_FILE, contract=RATES_CONTRACT),
        )
        staged = bench.pending(inventory)
        bench.state.fail_recording(
            ChangeStatus.APPLIED, "inventory", RuntimeError("state store is down")
        )
        service = bench.republisher()

        failure = service.republish([inventory, rates])
        interim = bench.probe(inventory)
        bench.state.recover()
        recovery = service.republish([inventory, rates])

        assert dict(failure) == {inventory: FAILED, rates: REPUBLISHED}
        assert (interim.status, interim.pending) == (ClaimStatus.ACQUIRED, staged)
        assert bench.state.change_statuses(RATES_REF) == [ChangeStatus.APPLIED]
        assert dict(recovery) == {
            inventory: REPUBLISHED,
            rates: RepublishOutcome.ALREADY_FINAL,
        }
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]

    def test_reads_the_applying_changes_once_per_table(self) -> None:
        bench = Bench.create(CONTRACT, RATES_CONTRACT)
        versions = bench.stage(
            bench.put("a.parquet", data=QUANTITY_FILE),
            bench.put("b.parquet", data=QUANTITY_FILE),
            bench.put("a.parquet", data=QUANTITY_FILE, contract=RATES_CONTRACT),
        )
        sink = ScriptedSink(on_publish=bench.state.start_counting_reads)

        outcomes = bench.republisher(sink).republish(versions)

        assert dict(outcomes) == dict.fromkeys(versions, REPUBLISHED)
        assert Counter(bench.state.reads_after_publish) == {TABLE_REF: 1, RATES_REF: 1}
        assert bench.state.change_statuses(TABLE_REF) == [ChangeStatus.APPLIED]
        assert bench.state.change_statuses(RATES_REF) == [ChangeStatus.APPLIED]

    def test_reads_no_changes_when_no_schema_changed_is_published(self) -> None:
        bench = Bench.create()
        versions = bench.staged_pair()
        sink = ScriptedSink(on_publish=bench.state.start_counting_reads)

        outcomes = bench.republisher(sink).republish(versions)

        assert dict(outcomes) == dict.fromkeys(versions, REPUBLISHED)
        assert bench.state.reads_after_publish == []
        assert type_counts(sink.accepted) == {PARTITION_AVAILABLE: 2}
