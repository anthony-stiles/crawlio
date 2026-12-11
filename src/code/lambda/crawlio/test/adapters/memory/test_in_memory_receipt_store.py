import re
import secrets
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from itertools import count
from threading import Event

import pytest
from crawlio.adapters.memory.clock import ManualClock
from crawlio.adapters.memory.receipt_store import InMemoryReceiptStore
from crawlio.domain.events import Envelope
from crawlio.domain.identity import (
    ChecksumType,
    ObjectChecksum,
    ObjectVersion,
    Sequencer,
    WriteEvidence,
)
from crawlio.domain.state import ClaimStatus, Receipt, ReceiptStatus
from crawlio.ports.receipt_store import (
    ReceiptStore,
    StagedEnvelopesTooLarge,
)

from ...contracts.receipt_store_contract import (
    CHECKSUM,
    INVENTORY,
    KEY,
    LEASE,
    NEWER_EVIDENCE,
    NEWER_LAST_MODIFIED,
    NEWER_PAIR,
    NEWER_SEQUENCER,
    NEWEST_EVIDENCE,
    NEWEST_SEQUENCER,
    OTHER_KEY_VERSION,
    STAGED_ENVELOPES,
    START,
    STORED_LAST_MODIFIED,
    STORED_SEQUENCER,
    VERSION,
    ReceiptStoreContract,
    acquired_claim,
    claim_after_rewrite,
    complete_as_committed,
    complete_for_table,
    complete_rewritable,
    evidence_of,
    final_receipt_of,
    layout_violation_envelope,
    let_lease_expire,
    listed_receipts,
    receipt_with_evidence,
    receipts_of_object,
    token_of,
)

TOKEN_PATTERN = re.compile(r"[0-9a-f]{32}")
STAGED_LIMIT = len(STAGED_ENVELOPES)
MANY_ENVELOPES = 500
PART_COUNT_SUFFIXES = ["-3", "-10"]
PAUSE_LIMIT_SECONDS = 10.0
CONTENDER_GRACE_SECONDS = 0.2


def envelopes_numbered(count: int) -> tuple[Envelope, ...]:
    return tuple(layout_violation_envelope(number) for number in range(count))


def composite_version(part_count_suffix: str) -> ObjectVersion:
    checksum = ObjectChecksum(
        f"{CHECKSUM.sha256}{part_count_suffix}", ChecksumType.COMPOSITE
    )

    return ObjectVersion(KEY, 1024, "etag-1", checksum=checksum)


class Checkpoint:
    def __init__(self) -> None:
        self._reached = Event()
        self._resumed = Event()

    def pause(self) -> None:
        self._reached.set()
        self._resumed.wait(PAUSE_LIMIT_SECONDS)

    def wait_until_reached(self) -> None:
        assert self._reached.wait(PAUSE_LIMIT_SECONDS)

    def resume(self) -> None:
        self._resumed.set()


class PausableClock:
    def __init__(self, clock: ManualClock) -> None:
        self._clock = clock
        self._checkpoint: Checkpoint | None = None

    def pause_next_reading(self) -> Checkpoint:
        self._checkpoint = Checkpoint()

        return self._checkpoint

    def now(self) -> datetime:
        checkpoint, self._checkpoint = self._checkpoint, None
        if checkpoint is not None:
            checkpoint.pause()

        return self._clock.now()


@dataclass(frozen=True, slots=True)
class PausingSequencer(Sequencer):
    checkpoint: Checkpoint

    def __gt__(self, other: Sequencer) -> bool:
        self.checkpoint.pause()

        return self.value > other.value


@dataclass(frozen=True, slots=True)
class ReceiptThatPausesWhenStamped(Receipt):
    checkpoint: Checkpoint = field(kw_only=True)

    def __post_init__(self) -> None:
        Receipt.__post_init__(self)
        if self.completed_at is not None:
            self.checkpoint.pause()


def newer_evidence_pausing_on(checkpoint: Checkpoint) -> WriteEvidence:
    sequencer = PausingSequencer(NEWER_SEQUENCER.value, checkpoint)

    return WriteEvidence(sequencer, NEWER_LAST_MODIFIED)


def give_contender_a_chance[Result](contender: Future[Result]) -> None:
    wait([contender], timeout=CONTENDER_GRACE_SECONDS)


def race_paused_against[First, Second](
    pause: Checkpoint, paused: Callable[[], First], contender: Callable[[], Second]
) -> tuple[Future[First], Future[Second]]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        paused_future = pool.submit(paused)
        pause.wait_until_reached()
        contender_future = pool.submit(contender)
        give_contender_a_chance(contender_future)
        pause.resume()

    return paused_future, contender_future


def finishes_while_paused(
    pause: Checkpoint, paused: Callable[[], object], other: Callable[[], object]
) -> bool:
    with ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(paused)
        pause.wait_until_reached()
        other_future = pool.submit(other)
        finished, _ = wait([other_future], timeout=PAUSE_LIMIT_SECONDS)
        pause.resume()
    other_future.result()

    return bool(finished)


class PausingFirstTokenGeneration:
    def __init__(self, checkpoint: Checkpoint) -> None:
        self._checkpoint = checkpoint
        self._calls = count()
        self._generate_token = secrets.token_hex

    def __call__(self, nbytes: int | None = None) -> str:
        if next(self._calls) == 0:
            self._checkpoint.pause()

        return self._generate_token(nbytes)


class EnvelopesPausingWhenRead(list[Envelope]):
    def __init__(self, envelopes: Iterable[Envelope], checkpoint: Checkpoint) -> None:
        super().__init__(envelopes)
        self._checkpoint = checkpoint

    def __iter__(self) -> Iterator[Envelope]:
        self._checkpoint.pause()

        return super().__iter__()


class TestInMemoryReceiptStore(ReceiptStoreContract):
    @pytest.fixture
    def receipt_store(self, clock: ManualClock) -> ReceiptStore:
        return InMemoryReceiptStore(clock, max_staged_envelopes=STAGED_LIMIT)

    def envelopes_too_large_to_stage(self) -> tuple[Envelope, ...]:
        return envelopes_numbered(STAGED_LIMIT + 1)


class TestInMemoryReceiptStoreTokens:
    def setup_method(self) -> None:
        self.receipt_store: ReceiptStore = InMemoryReceiptStore(ManualClock(START))

    def test_token_is_128_bits_of_lowercase_hex(self) -> None:
        claim = self.receipt_store.claim(VERSION, LEASE)

        assert TOKEN_PATTERN.fullmatch(token_of(claim))

    def test_every_claim_gets_a_fresh_token(self) -> None:
        first = acquired_claim(self.receipt_store, VERSION)
        second = acquired_claim(self.receipt_store, OTHER_KEY_VERSION)

        assert token_of(first) != token_of(second)


class TestInMemoryReceiptStoreCompositeChecksums:
    def setup_method(self) -> None:
        self.receipt_store: ReceiptStore = InMemoryReceiptStore(ManualClock(START))

    def test_claims_of_one_digest_with_different_part_counts_do_not_block_each_other(
        self,
    ) -> None:
        acquired_claim(self.receipt_store, composite_version("-3"))

        other_part_count = self.receipt_store.claim(composite_version("-10"), LEASE)
        single_part = self.receipt_store.claim(composite_version("-1"), LEASE)
        same_part_count = self.receipt_store.claim(composite_version("-3"), LEASE)

        assert other_part_count.status is ClaimStatus.ACQUIRED
        assert single_part.status is ClaimStatus.ACQUIRED
        assert same_part_count.status is ClaimStatus.BUSY

    @pytest.mark.parametrize("part_count_suffix", PART_COUNT_SUFFIXES)
    def test_a_listed_receipt_keeps_the_composite_generation_verbatim(
        self, part_count_suffix: str
    ) -> None:
        complete_for_table(self.receipt_store, composite_version(part_count_suffix))

        listed = listed_receipts(self.receipt_store, INVENTORY, ReceiptStatus.COMMITTED)

        assert [receipt.version.generation for receipt in listed] == [
            f"s:sha256:{CHECKSUM.sha256}{part_count_suffix}"
        ]

    def test_an_object_reports_each_part_count_of_a_composite_digest_as_a_generation(
        self,
    ) -> None:
        complete_for_table(self.receipt_store, composite_version("-3"))
        acquired_claim(self.receipt_store, composite_version("-10"))
        acquired_claim(self.receipt_store, composite_version("-1"))

        reported = self.receipt_store.receipts_for_object(KEY)

        assert [receipt.version.generation for receipt in reported.final] == [
            f"s:sha256:{CHECKSUM.sha256}-3"
        ]
        assert [version.generation for version in reported.in_flight] == [
            f"s:sha256:{CHECKSUM.sha256}-1",
            f"s:sha256:{CHECKSUM.sha256}-10",
        ]


class TestInMemoryReceiptStoreStagingLimit:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)

    def test_without_a_limit_any_number_of_envelopes_is_staged(self) -> None:
        receipt_store = InMemoryReceiptStore(self.clock)
        envelopes = envelopes_numbered(MANY_ENVELOPES)
        receipt_store.stage(acquired_claim(receipt_store), envelopes)
        let_lease_expire(self.clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == envelopes

    def test_an_explicitly_unlimited_store_stages_any_number_of_envelopes(self) -> None:
        receipt_store = InMemoryReceiptStore(self.clock, max_staged_envelopes=None)
        envelopes = envelopes_numbered(MANY_ENVELOPES)
        receipt_store.stage(acquired_claim(receipt_store), envelopes)
        let_lease_expire(self.clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == envelopes

    def test_as_many_envelopes_as_the_limit_are_staged(self) -> None:
        receipt_store = InMemoryReceiptStore(self.clock, max_staged_envelopes=2)
        envelopes = envelopes_numbered(2)
        receipt_store.stage(acquired_claim(receipt_store), envelopes)
        let_lease_expire(self.clock)

        claim = acquired_claim(receipt_store)

        assert claim.pending == envelopes

    def test_one_envelope_more_than_the_limit_is_refused(self) -> None:
        receipt_store = InMemoryReceiptStore(self.clock, max_staged_envelopes=2)
        holder = acquired_claim(receipt_store)

        with pytest.raises(StagedEnvelopesTooLarge) as refused:
            receipt_store.stage(holder, envelopes_numbered(3))

        assert refused.value.version == VERSION


class TestInMemoryReceiptStoreConcurrentRewrites:
    def setup_method(self) -> None:
        self.receipt_store = InMemoryReceiptStore(ManualClock(START))

    def race_a_rewrite_against(
        self, contender: Callable[[], bool]
    ) -> tuple[bool, bool]:
        pause = Checkpoint()
        paused = partial(
            self.receipt_store.reopen_rewritten,
            VERSION,
            newer_evidence_pausing_on(pause),
        )

        paused_rewrite, contending = race_paused_against(pause, paused, contender)

        return paused_rewrite.result(), contending.result()

    def test_exactly_one_of_two_identical_concurrent_rewrites_reports_true(
        self,
    ) -> None:
        complete_rewritable(self.receipt_store)

        outcomes = self.race_a_rewrite_against(
            partial(self.receipt_store.reopen_rewritten, VERSION, NEWER_EVIDENCE)
        )

        assert outcomes.count(True) == 1

    def test_the_claim_after_two_identical_concurrent_rewrites_has_write_ordinal_one(
        self,
    ) -> None:
        complete_rewritable(self.receipt_store)
        self.race_a_rewrite_against(
            partial(self.receipt_store.reopen_rewritten, VERSION, NEWER_EVIDENCE)
        )

        claim = self.receipt_store.claim(VERSION, LEASE)

        assert claim.write_ordinal == 1

    def test_a_rewrite_and_a_quarantine_reopen_of_one_generation_do_not_both_report_true(
        self,
    ) -> None:
        complete_rewritable(self.receipt_store, VERSION, ReceiptStatus.QUARANTINED)

        rewritten, reopened = self.race_a_rewrite_against(
            partial(self.receipt_store.reopen, VERSION)
        )

        assert rewritten is not reopened

    def test_a_generation_rewritten_against_a_quarantine_reopen_is_not_listed_as_reopened(
        self,
    ) -> None:
        complete_rewritable(self.receipt_store, VERSION, ReceiptStatus.QUARANTINED)

        rewritten, _ = self.race_a_rewrite_against(
            partial(self.receipt_store.reopen, VERSION)
        )

        listed = self.receipt_store.reopened_for_table(INVENTORY)
        assert listed == () or not rewritten


class TestInMemoryReceiptStoreConcurrentStaleCompletions:
    def setup_method(self) -> None:
        self.receipt_store = InMemoryReceiptStore(ManualClock(START))

    def race_a_stale_completion_against(self, contender: Callable[[], bool]) -> bool:
        complete_rewritable(self.receipt_store)
        holder = claim_after_rewrite(self.receipt_store)
        pause = Checkpoint()
        stale = receipt_with_evidence(
            PausingSequencer(STORED_SEQUENCER.value, pause), STORED_LAST_MODIFIED
        )

        completing, contending = race_paused_against(
            pause, partial(self.receipt_store.complete, holder, stale), contender
        )

        completing.result()

        return contending.result()

    def test_a_replay_of_the_rewrite_racing_a_stale_completion_is_refused(
        self,
    ) -> None:
        replayed = self.race_a_stale_completion_against(
            partial(self.receipt_store.reopen_rewritten, VERSION, NEWER_EVIDENCE)
        )

        claim = self.receipt_store.claim(VERSION, LEASE)
        assert replayed is False
        assert claim.status is ClaimStatus.FINALIZED
        assert final_receipt_of(claim).write_ordinal == 1
        assert evidence_of(final_receipt_of(claim)) == NEWER_PAIR

    def test_evidence_newer_than_any_seen_racing_a_stale_completion_rewrites_the_completed_generation(
        self,
    ) -> None:
        rewritten = self.race_a_stale_completion_against(
            partial(self.receipt_store.reopen_rewritten, VERSION, NEWEST_EVIDENCE)
        )

        reported = receipts_of_object(self.receipt_store)
        assert rewritten is True
        assert [version.sequencer for version in reported.in_flight] == [
            NEWEST_SEQUENCER.value
        ]
        assert self.receipt_store.claim(VERSION, LEASE).write_ordinal == 2


class TestInMemoryReceiptStoreConcurrentHolders:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.pausable_clock = PausableClock(self.clock)
        self.receipt_store = InMemoryReceiptStore(self.pausable_clock)

    def test_a_takeover_racing_the_completion_of_the_displaced_holder_leaves_one_finisher(
        self,
    ) -> None:
        displaced = acquired_claim(self.receipt_store)
        let_lease_expire(self.clock)
        pause = self.pausable_clock.pause_next_reading()

        completing, taking_over = race_paused_against(
            pause,
            partial(complete_as_committed, self.receipt_store, displaced),
            partial(self.receipt_store.claim, VERSION, LEASE),
        )

        displaced_holder_finalized = completing.exception() is None
        taker_found_it_finalized = taking_over.result().status is ClaimStatus.FINALIZED
        assert displaced_holder_finalized is taker_found_it_finalized

    def test_a_claim_racing_the_completion_of_the_live_holder_never_leases_the_finalized_generation(
        self,
    ) -> None:
        holder = acquired_claim(self.receipt_store)
        pause = self.pausable_clock.pause_next_reading()

        claiming, _ = race_paused_against(
            pause,
            partial(self.receipt_store.claim, VERSION, LEASE),
            partial(complete_as_committed, self.receipt_store, holder),
        )

        assert claiming.result().status is not ClaimStatus.ACQUIRED

    def test_a_takeover_racing_the_staging_of_the_displaced_holder_leaves_one_owner_of_the_envelopes(
        self,
    ) -> None:
        displaced = acquired_claim(self.receipt_store)
        let_lease_expire(self.clock)
        pause = Checkpoint()

        staging, taking_over = race_paused_against(
            pause,
            partial(
                self.receipt_store.stage,
                displaced,
                EnvelopesPausingWhenRead(STAGED_ENVELOPES, pause),
            ),
            partial(self.receipt_store.claim, VERSION, LEASE),
        )

        displaced_holder_staged = staging.exception() is None
        taker_inherited_the_envelopes = taking_over.result().pending == STAGED_ENVELOPES
        assert displaced_holder_staged is taker_inherited_the_envelopes


class TestInMemoryReceiptStoreConcurrentClaims:
    def setup_method(self) -> None:
        self.clock = ManualClock(START)
        self.receipt_store = InMemoryReceiptStore(self.clock)

    def statuses_of_two_claims_racing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> list[ClaimStatus]:
        pause = Checkpoint()
        monkeypatch.setattr(secrets, "token_hex", PausingFirstTokenGeneration(pause))
        claiming = partial(self.receipt_store.claim, VERSION, LEASE)

        first, second = race_paused_against(pause, claiming, claiming)

        return sorted([first.result().status, second.result().status])

    def test_exactly_one_of_two_concurrent_claims_of_a_new_generation_is_acquired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        statuses = self.statuses_of_two_claims_racing(monkeypatch)

        assert statuses == [ClaimStatus.ACQUIRED, ClaimStatus.BUSY]

    def test_exactly_one_of_two_concurrent_claims_takes_over_an_expired_lease(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        acquired_claim(self.receipt_store)
        let_lease_expire(self.clock)

        statuses = self.statuses_of_two_claims_racing(monkeypatch)

        assert statuses == [ClaimStatus.ACQUIRED, ClaimStatus.BUSY]


class TestInMemoryReceiptStoreIndependentInstances:
    def test_a_store_paused_inside_its_lock_does_not_hold_up_another_store(
        self,
    ) -> None:
        pausable_clock = PausableClock(ManualClock(START))
        paused_store = InMemoryReceiptStore(pausable_clock)
        other_store = InMemoryReceiptStore(ManualClock(START))
        holder = acquired_claim(paused_store)
        pause = pausable_clock.pause_next_reading()

        other_store_finished = finishes_while_paused(
            pause,
            partial(complete_as_committed, paused_store, holder),
            partial(complete_for_table, other_store),
        )

        assert other_store_finished


class TestInMemoryReceiptStoreConcurrentListing:
    def setup_method(self) -> None:
        self.receipt_store = InMemoryReceiptStore(ManualClock(START))

    def test_listing_an_object_while_a_generation_is_rewritten_reports_it_once(
        self,
    ) -> None:
        pause = Checkpoint()
        receipt = ReceiptThatPausesWhenStamped(
            VERSION,
            ReceiptStatus.COMMITTED,
            table=INVENTORY,
            sequencer=STORED_SEQUENCER,
            last_modified=STORED_LAST_MODIFIED,
            checkpoint=pause,
        )
        self.receipt_store.complete(acquired_claim(self.receipt_store), receipt)

        listing, _ = race_paused_against(
            pause,
            partial(self.receipt_store.receipts_for_object, KEY),
            partial(self.receipt_store.reopen_rewritten, VERSION, NEWER_EVIDENCE),
        )

        reported = listing.result()
        assert len(reported.final) + len(reported.in_flight) == 1
