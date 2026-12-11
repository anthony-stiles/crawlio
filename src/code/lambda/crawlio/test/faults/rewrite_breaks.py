from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from crawlio.adapters.faults.crash_plan import CrashPoint
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectVersion, WriteEvidence
from crawlio.domain.state import Claim, Receipt

from ..application.integrity_fixtures import SHA256
from .convergence import CHANGE_RECORDS, EVENTS, RECEIPTS
from .fault_matrix import (
    completes_receipts_as_ignored,
    drops_published_events,
    publishes_rewritten,
    renames_changes_on_every_write,
)
from .rewrite_fault_matrix import RewriteFlow
from .rewrite_verification import (
    ANNOUNCEMENT_IDS,
    CRASH_AFTER_COMPLETE,
    CRASH_BEFORE_COMPLETE,
    REWRITE_OUTCOME,
)


def every_flow(_flow: RewriteFlow) -> bool:
    return True


def announces_each_write(flow: RewriteFlow) -> bool:
    return flow.variant.announces_each_write


def records_a_change(flow: RewriteFlow) -> bool:
    return flow.variant.records_change


def reaches_the_rewrite_check(flow: RewriteFlow) -> bool:
    return not (flow.mode is SHA256 and flow.sequenced)


def announces_and_reaches_the_rewrite_check(flow: RewriteFlow) -> bool:
    return announces_each_write(flow) and reaches_the_rewrite_check(flow)


@dataclass(frozen=True, slots=True)
class BrokenRewrite:
    breaks: Callable[[pytest.MonkeyPatch], None]
    caught_by: tuple[str, ...]
    applies_to: Callable[[RewriteFlow], bool] = every_flow
    crash_at: CrashPoint = CRASH_BEFORE_COMPLETE


def reopens_nothing(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(InMemoryReceiptStore, "reopen_rewritten", lambda *_: False)


def claims_every_write_as_the_first(patch: pytest.MonkeyPatch) -> None:
    claim = InMemoryReceiptStore.claim

    def claim_as_first_write(
        store: InMemoryReceiptStore, version: ObjectVersion, lease: timedelta
    ) -> Claim:
        claimed = claim(store, version, lease)
        if not claimed.is_acquired:
            return claimed

        return replace(claimed, write_ordinal=0)

    patch.setattr(InMemoryReceiptStore, "claim", claim_as_first_write)


def announces_the_rewrite_under_a_second_id(patch: pytest.MonkeyPatch) -> None:
    publishes_rewritten(
        patch,
        lambda envelopes: [
            *envelopes,
            *(
                replace(envelope, id=f"{envelope.id}-twin")
                for envelope in envelopes
                if envelope.type is EventType.PARTITION_AVAILABLE
            ),
        ],
    )


def treats_every_redelivery_as_a_rewrite(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(Receipt, "is_rewritten_by", lambda *_: True)


def treats_any_different_write_as_a_rewrite(patch: pytest.MonkeyPatch) -> None:
    def differs(receipt: Receipt, evidence: WriteEvidence) -> bool:
        if receipt.sequencer is not None and evidence.sequencer is not None:
            return evidence.sequencer != receipt.sequencer

        return evidence.last_modified != receipt.last_modified

    patch.setattr(Receipt, "is_rewritten_by", differs)


def ignores_claim_tokens(patch: pytest.MonkeyPatch) -> None:
    claim = InMemoryReceiptStore.claim
    stage = InMemoryReceiptStore.stage
    complete = InMemoryReceiptStore.complete
    newest: dict[ObjectVersion, Claim] = {}

    def remember_newest(
        store: InMemoryReceiptStore, version: ObjectVersion, lease: timedelta
    ) -> Claim:
        claimed = claim(store, version, lease)
        if claimed.is_acquired:
            newest[version] = claimed

        return claimed

    def stage_as_newest(
        store: InMemoryReceiptStore,
        held: Claim,
        pending: Sequence[Envelope],
        intended_receipt: Receipt | None = None,
    ) -> None:
        stage(store, newest.get(held.version, held), pending, intended_receipt)

    def complete_as_newest(
        store: InMemoryReceiptStore, held: Claim, receipt: Receipt
    ) -> None:
        complete(store, newest.get(held.version, held), receipt)

    patch.setattr(InMemoryReceiptStore, "claim", remember_newest)
    patch.setattr(InMemoryReceiptStore, "stage", stage_as_newest)
    patch.setattr(InMemoryReceiptStore, "complete", complete_as_newest)


PUBLICATION_CHECKS = (EVENTS, ANNOUNCEMENT_IDS, REWRITE_OUTCOME)
RECEIPT_CHECKS = (RECEIPTS, REWRITE_OUTCOME)

BROKEN_REWRITES = (
    BrokenRewrite(reopens_nothing, RECEIPT_CHECKS),
    BrokenRewrite(reopens_nothing, PUBLICATION_CHECKS, announces_each_write),
    BrokenRewrite(
        claims_every_write_as_the_first, PUBLICATION_CHECKS, announces_each_write
    ),
    BrokenRewrite(
        announces_the_rewrite_under_a_second_id,
        PUBLICATION_CHECKS,
        announces_each_write,
    ),
    BrokenRewrite(drops_published_events, PUBLICATION_CHECKS, announces_each_write),
    BrokenRewrite(completes_receipts_as_ignored, RECEIPT_CHECKS),
    BrokenRewrite(
        renames_changes_on_every_write,
        (CHANGE_RECORDS, REWRITE_OUTCOME),
        records_a_change,
    ),
    BrokenRewrite(
        treats_every_redelivery_as_a_rewrite,
        RECEIPT_CHECKS,
        reaches_the_rewrite_check,
        CRASH_AFTER_COMPLETE,
    ),
    BrokenRewrite(
        treats_every_redelivery_as_a_rewrite,
        PUBLICATION_CHECKS,
        announces_and_reaches_the_rewrite_check,
        CRASH_AFTER_COMPLETE,
    ),
)
BROKEN_STALE_REDELIVERIES = (
    BrokenRewrite(
        treats_any_different_write_as_a_rewrite,
        RECEIPT_CHECKS,
        reaches_the_rewrite_check,
        CRASH_AFTER_COMPLETE,
    ),
    BrokenRewrite(
        treats_any_different_write_as_a_rewrite,
        PUBLICATION_CHECKS,
        announces_and_reaches_the_rewrite_check,
        CRASH_AFTER_COMPLETE,
    ),
    BrokenRewrite(
        treats_every_redelivery_as_a_rewrite,
        RECEIPT_CHECKS,
        reaches_the_rewrite_check,
        CRASH_AFTER_COMPLETE,
    ),
)
