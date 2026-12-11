from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import Receipt, ReceiptStatus

from ..application.application_fixtures import Lake, table_ref_of
from ..application.rewrite_fixtures import announcement_of
from .convergence import (
    ANNOUNCEMENTS,
    INVARIANTS,
    RECEIPTS,
    Convergence,
    announcement_ids_by_object,
    final_receipts,
    require_equal,
)
from .crash_harness import Settlement, settle
from .replay_harness import positioned_points
from .rewrite_fault_matrix import (
    CLAIM,
    COMPLETE,
    FIRST_ORDINAL,
    REOPEN_REWRITTEN,
    REWRITE_FLOWS,
    REWRITE_ORDINAL,
    STAGE,
    RewriteFlow,
    RewrittenLake,
    arrange_rewrite,
)

ANNOUNCEMENT_IDS = "announcement ids"
REWRITE_OUTCOME = "rewrite outcome"
REWRITE_CHECKS = (
    *(name for name in INVARIANTS if name != ANNOUNCEMENTS),
    ANNOUNCEMENT_IDS,
    REWRITE_OUTCOME,
)
ACQUIRING_CLAIM_NUMBER = 2
FLOW_IDS = [flow.name for flow in REWRITE_FLOWS]
SEQUENCED_FLOWS = [flow for flow in REWRITE_FLOWS if flow.sequenced]
CRASH_AFTER_COMPLETE = CrashPoint(COMPLETE, CrashTiming.AFTER)
CRASH_BEFORE_COMPLETE = CrashPoint(COMPLETE, CrashTiming.BEFORE)


def calls_performed(
    trace: tuple[PortCall, ...], position: int, point: CrashPoint
) -> tuple[PortCall, ...]:
    performed = position + (1 if point.timing is CrashTiming.AFTER else 0)

    return trace[:performed]


def holds_rewrite_claim(flow: RewriteFlow, position: int, point: CrashPoint) -> bool:
    performed = calls_performed(flow.trace, position, point)

    return performed.count(CLAIM) >= ACQUIRING_CLAIM_NUMBER


def is_reopened_and_unfinished(
    flow: RewriteFlow, position: int, point: CrashPoint
) -> bool:
    performed = calls_performed(flow.trace, position, point)

    return REOPEN_REWRITTEN in performed and COMPLETE not in performed


def is_reopened_and_unstaged(
    flow: RewriteFlow, position: int, point: CrashPoint
) -> bool:
    performed = calls_performed(flow.trace, position, point)

    return REOPEN_REWRITTEN in performed and STAGE not in performed


def replay_outcome(flow: RewriteFlow, point: CrashPoint) -> IngestOutcome:
    if point == CRASH_AFTER_COMPLETE:
        return IngestOutcome.DUPLICATE

    return flow.variant.first_outcome


def fault_free_rewrite(flow: RewriteFlow) -> RewrittenLake:
    arranged = arrange_rewrite(flow)
    plan = CrashPlan()
    settlement = settle(arranged.lake, arranged.contract, arranged.events, plan)
    assert plan.fired == ()
    assert settlement.attempts == 1
    assert settlement.outcomes == (flow.variant.first_outcome,)

    return arranged


def crashed_rewrite(
    flow: RewriteFlow, plan: CrashPlan
) -> tuple[RewrittenLake, Settlement]:
    arranged = arrange_rewrite(flow)
    settlement = settle(arranged.lake, arranged.contract, arranged.events, plan)

    return arranged, settlement


def announced_ids(lake: Lake) -> set[str]:
    return {
        envelope.id
        for envelope in lake.sink.published
        if envelope.type is EventType.PARTITION_AVAILABLE
    }


def expected_announcement_ids(run: RewrittenLake) -> set[str]:
    second = announcement_of(run.contract, run.second)
    if not run.flow.variant.announces_each_write:
        return {second}

    return {
        second,
        announcement_of(run.contract, run.first),
        announcement_of(run.contract, run.first, write_ordinal=REWRITE_ORDINAL),
    }


@dataclass(frozen=True, slots=True)
class WriteState:
    status: ReceiptStatus | None
    write_ordinal: int | None

    @classmethod
    def of(cls, receipt: Receipt | None) -> WriteState:
        if receipt is None:
            return cls(None, None)

        return cls(receipt.status, receipt.write_ordinal)


@dataclass(frozen=True, slots=True)
class RewriteOutcome:
    rewritten: WriteState
    overwriting: WriteState
    announced: frozenset[str]
    change_records: int
    change_announcements: int


def expected_outcome(run: RewrittenLake) -> RewriteOutcome:
    variant = run.flow.variant
    changes = 1 if variant.records_change else 0

    return RewriteOutcome(
        WriteState(variant.first_status, REWRITE_ORDINAL),
        WriteState(ReceiptStatus.COMMITTED, FIRST_ORDINAL),
        frozenset(expected_announcement_ids(run)),
        changes,
        changes,
    )


def actual_outcome(run: RewrittenLake) -> RewriteOutcome:
    receipts = final_receipts(run.lake, (run.contract,))
    change_event = run.flow.variant.change_event

    return RewriteOutcome(
        WriteState.of(receipts.get(run.first)),
        WriteState.of(receipts.get(run.second)),
        frozenset(announced_ids(run.lake)),
        len(list(run.lake.state.changes(table_ref_of(run.contract)))),
        len(
            {
                envelope.id
                for envelope in run.lake.sink.published
                if change_event is not None and envelope.type is change_event
            }
        ),
    )


def verify_rewrite_outcome(run: RewrittenLake) -> None:
    require_equal(
        REWRITE_OUTCOME,
        "the rewritten generation and the write between its two writes",
        expected_outcome(run),
        actual_outcome(run),
    )


def verify_rewrite_replay(
    reference: RewrittenLake, actual: RewrittenLake, *checks: str
) -> None:
    selected = checks or REWRITE_CHECKS
    Convergence(reference.lake, actual.lake).verify_only(
        actual.inputs(), *(name for name in selected if name in INVARIANTS)
    )
    if ANNOUNCEMENT_IDS in selected:
        require_equal(
            ANNOUNCEMENT_IDS,
            "ids by object",
            announcement_ids_by_object(reference.lake),
            announcement_ids_by_object(actual.lake),
        )
    if REWRITE_OUTCOME in selected:
        verify_rewrite_outcome(actual)


def receipts_without_last_modified(run: RewrittenLake) -> dict[ObjectVersion, Receipt]:
    return {
        version: replace(receipt, last_modified=None)
        for version, receipt in final_receipts(run.lake, (run.contract,)).items()
    }


def verify_rewrite_replay_except_last_modified(
    reference: RewrittenLake, actual: RewrittenLake
) -> None:
    verify_rewrite_replay(
        reference, actual, *(name for name in REWRITE_CHECKS if name != RECEIPTS)
    )
    require_equal(
        RECEIPTS,
        "receipts without last_modified",
        receipts_without_last_modified(reference),
        receipts_without_last_modified(actual),
    )


POSITIONED_CASES = [
    pytest.param(flow, position, point, id=f"{flow.name}::{point}")
    for flow in REWRITE_FLOWS
    for position, point in positioned_points(flow.trace)
]
