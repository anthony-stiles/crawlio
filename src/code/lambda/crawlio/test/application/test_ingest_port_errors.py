from collections.abc import Callable, Iterable
from dataclasses import dataclass

import pytest
from crawlio.adapters.faults.crash_plan import CrashTiming, FailurePoint, PortCall
from crawlio.adapters.memory.event_sink import FailingSink
from crawlio.application.ingest_work import IngestOutcome
from crawlio.application.sink_router import SinkFilter, SinkRoute
from crawlio.domain.events import EventType
from crawlio.domain.identity import ObjectVersion
from crawlio.domain.state import ClaimStatus, ReceiptStatus

from .fate_fixtures import (
    FAILURES,
    MATE_TABLE,
    OPERATOR,
    TRANSIENT,
    Failure,
    Scene,
    failing,
)
from .ingest_fixtures import NOT_PARQUET, TABLE_REF, probe_claim
from .integrity_fixtures import (
    ETAG,
    OTHER_DATA,
    REGION_VALUES,
    SHA256,
    announced_keys,
    announcement_id,
    receipt_count,
)
from .rewrite_fixtures import (
    THIRD_DELIVERY,
    Rewriting,
    announcement_ids,
    announcement_of,
    write_evidence,
)
from .sink_router_fixtures import RaisingSink

REDELIVERY = "message-2"
FIRST_HEAD = 1


@dataclass(frozen=True, slots=True)
class Site:
    label: str
    call: PortCall
    timing: CrashTiming
    solo: bool = False

    def versions_of(self, scene: Scene) -> tuple[ObjectVersion, ...]:
        return (scene.target,) if self.solo else scene.batch


SITES = (
    Site("read", PortCall.OBJECTS_OPEN, CrashTiming.BEFORE),
    Site("commit", PortCall.CATALOG_GET_TABLE, CrashTiming.BEFORE),
    Site("register", PortCall.CATALOG_CREATE_PARTITIONS, CrashTiming.BEFORE),
    Site("register-landed", PortCall.CATALOG_CREATE_PARTITIONS, CrashTiming.AFTER),
    Site("stage", PortCall.RECEIPTS_STAGE, CrashTiming.BEFORE),
    Site("stage-landed", PortCall.RECEIPTS_STAGE, CrashTiming.AFTER),
    Site("publish", PortCall.SINK_PUBLISH, CrashTiming.BEFORE, solo=True),
    Site("publish-landed", PortCall.SINK_PUBLISH, CrashTiming.AFTER, solo=True),
)


def cases(sites: Iterable[Site]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        ("site", "failure"),
        [
            pytest.param(site, failure, id=f"{site.label}-{failure.label}")
            for site in sites
            for failure in FAILURES
        ],
    )


EVERY_SITE = cases(SITES)
SITES_BEFORE_THE_CALL = cases(
    site for site in SITES if site.timing is CrashTiming.BEFORE
)
SITES_SHARING_A_BATCH = cases(site for site in SITES if not site.solo)


def armed(site: Site, failure: Failure) -> Scene:
    return Scene.create(
        failures=failing(
            site.call, lambda _target: failure.raised_by(site.call.value), site.timing
        )
    )


def identify_failing(failure: Failure) -> Scene:
    return Scene.create(
        SHA256,
        failing(
            PortCall.OBJECTS_HEAD,
            lambda _target: failure.raised_by(PortCall.OBJECTS_HEAD.value),
            occurrence=FIRST_HEAD,
        ),
    )


class TestPortErrorInEveryStep:
    @EVERY_SITE
    def test_maps_the_error_to_its_outcome(self, site: Site, failure: Failure) -> None:
        scene = armed(site, failure)

        outcomes = scene.notify(*site.versions_of(scene))

        assert outcomes[0] is failure.outcome
        assert outcomes[0].disposition is failure.disposition

    @EVERY_SITE
    def test_releases_the_claim_without_a_receipt(
        self, site: Site, failure: Failure
    ) -> None:
        scene = armed(site, failure)

        scene.notify(*site.versions_of(scene))

        assert scene.claim_status(scene.target) is ClaimStatus.ACQUIRED
        assert scene.final_receipts(scene.target) == []

    @SITES_BEFORE_THE_CALL
    def test_publishes_nothing_for_the_object(
        self, site: Site, failure: Failure
    ) -> None:
        scene = armed(site, failure)

        scene.notify(*site.versions_of(scene))

        assert scene.published_for_target() == []

    @SITES_SHARING_A_BATCH
    def test_registers_the_batch_mate(self, site: Site, failure: Failure) -> None:
        scene = armed(site, failure)

        outcomes = scene.notify(*site.versions_of(scene))

        assert outcomes[1] is IngestOutcome.REGISTERED
        assert announced_keys(scene.lake) == {scene.mate.key.key}
        assert scene.claim_status(scene.mate) is ClaimStatus.FINALIZED

    @EVERY_SITE
    def test_registers_the_object_under_the_same_announcement_on_redelivery(
        self, site: Site, failure: Failure
    ) -> None:
        scene = armed(site, failure)
        versions = site.versions_of(scene)
        scene.notify(*versions)

        outcomes = scene.notify(*versions, correlation_id=REDELIVERY)

        announcement = announcement_id(scene.target_contract, scene.target)
        assert outcomes[0] is IngestOutcome.REGISTERED
        assert outcomes[1:] == [IngestOutcome.DUPLICATE] * (len(versions) - 1)
        assert {envelope.id for envelope in scene.published_for_target()} == {
            announcement
        }
        assert scene.lake.catalog_partition_values(scene.target_contract) == {
            REGION_VALUES
        }
        assert [receipt.status for receipt in scene.final_receipts(scene.target)] == [
            ReceiptStatus.COMMITTED
        ]
        assert scene.claim_status(scene.target) is ClaimStatus.FINALIZED


class TestPortErrorWhileIdentifying:
    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_maps_the_error_to_its_outcome_and_registers_the_batch_mate(
        self, failure: Failure
    ) -> None:
        scene = identify_failing(failure)

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [failure.outcome, IngestOutcome.REGISTERED]
        assert outcomes[0].disposition is failure.disposition
        assert announced_keys(scene.lake) == {scene.mate.key.key}

    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_never_claims_the_object_or_writes_a_receipt_for_it(
        self, failure: Failure
    ) -> None:
        scene = identify_failing(failure)

        scene.notify(*scene.batch)

        assert scene.receipts.claimed == [scene.mate]
        assert scene.final_receipts(scene.target) == []
        assert receipt_count(scene.lake, TABLE_REF) == 0
        assert scene.catalog.created_values() == [(MATE_TABLE, {REGION_VALUES})]

    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_registers_the_object_on_redelivery(self, failure: Failure) -> None:
        scene = identify_failing(failure)
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert announced_keys(scene.lake) == {scene.target.key.key, scene.mate.key.key}


def claim_failing(failure: Failure) -> Scene:
    return Scene.create(
        failures=failing(
            PortCall.RECEIPTS_CLAIM,
            lambda _target: failure.raised_by(PortCall.RECEIPTS_CLAIM.value),
            CrashTiming.BEFORE,
        )
    )


class TestPortErrorWhileClaiming:
    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_maps_the_error_to_its_outcome_and_registers_the_batch_mate(
        self, failure: Failure
    ) -> None:
        scene = claim_failing(failure)

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [failure.outcome, IngestOutcome.REGISTERED]
        assert outcomes[0].disposition is failure.disposition
        assert announced_keys(scene.lake) == {scene.mate.key.key}
        assert scene.claim_status(scene.mate) is ClaimStatus.FINALIZED

    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_leaves_no_receipt_and_stages_nothing_for_the_object(
        self, failure: Failure
    ) -> None:
        scene = claim_failing(failure)

        scene.notify(*scene.batch)

        assert scene.receipts.claimed == [scene.mate]
        assert scene.final_receipts(scene.target) == []
        assert receipt_count(scene.lake, TABLE_REF) == 0
        assert scene.staged_for_target() == []
        assert scene.published_for_target() == []
        assert scene.claim_status(scene.target) is ClaimStatus.ACQUIRED

    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_registers_the_object_under_the_same_announcement_on_redelivery(
        self, failure: Failure
    ) -> None:
        scene = claim_failing(failure)
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.REGISTERED, IngestOutcome.DUPLICATE]
        assert [envelope.id for envelope in scene.published_for_target()] == [
            announcement_id(scene.target_contract, scene.target)
        ]
        assert announced_keys(scene.lake) == {scene.target.key.key, scene.mate.key.key}
        assert scene.claim_status(scene.target) is ClaimStatus.FINALIZED


def reopen_failing(failure: Failure) -> Rewriting:
    return Rewriting(
        ETAG,
        failures=[
            FailurePoint(
                PortCall.RECEIPTS_REOPEN_REWRITTEN,
                CrashTiming.BEFORE,
                failure.raised_by(PortCall.RECEIPTS_REOPEN_REWRITTEN.value),
            )
        ],
    )


class TestPortErrorWhileReopeningARewrite:
    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_maps_the_error_to_its_outcome_and_keeps_the_finalized_receipt(
        self, failure: Failure
    ) -> None:
        scene = reopen_failing(failure)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        receipt = scene.stored_receipt(stored)
        rewrite = scene.write()

        outcome = scene.deliver(rewrite, REDELIVERY)

        assert outcome is failure.outcome
        assert outcome.disposition is failure.disposition
        assert scene.stored_receipt(stored) == receipt
        assert scene.probe(stored).status is ClaimStatus.FINALIZED
        assert scene.receipts.reopenings == []
        assert scene.receipts.intents == []
        assert announcement_ids(scene.lake) == []

    @pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: failure.label)
    def test_performs_the_rewrite_exactly_once_on_redelivery(
        self, failure: Failure
    ) -> None:
        scene = reopen_failing(failure)
        first = scene.write()
        stored = scene.seed(first, write_evidence(first))
        rewrite = scene.write()
        scene.deliver(rewrite, REDELIVERY)

        outcome = scene.deliver(rewrite, THIRD_DELIVERY)

        assert outcome is IngestOutcome.REGISTERED
        assert announcement_ids(scene.lake) == [
            announcement_of(scene.contract, stored, write_ordinal=1)
        ]
        assert [reopening.reopened for reopening in scene.receipts.reopenings] == [True]
        assert scene.receipts.acquired_ordinals() == [1]


@dataclass(frozen=True, slots=True)
class SinkMix:
    routes: Callable[[], tuple[SinkRoute, ...]]
    outcome: IngestOutcome


def raising(failure: Failure, name: str) -> SinkRoute:
    return SinkRoute(RaisingSink(name, failure.raised_by(PortCall.SINK_PUBLISH.value)))


def rejecting(name: str) -> SinkRoute:
    return SinkRoute(FailingSink.failing_all(name))


SINK_MIXES = pytest.mark.parametrize(
    "mix",
    [
        pytest.param(
            SinkMix(lambda: (raising(OPERATOR, "bus"),), IngestOutcome.POISONED),
            id="operator-beside-a-healthy-sink",
        ),
        pytest.param(
            SinkMix(lambda: (raising(TRANSIENT, "bus"),), IngestOutcome.RETRY),
            id="transient-beside-a-healthy-sink",
        ),
        pytest.param(
            SinkMix(
                lambda: (raising(TRANSIENT, "first"), raising(OPERATOR, "second")),
                IngestOutcome.POISONED,
            ),
            id="transient-then-operator",
        ),
        pytest.param(
            SinkMix(
                lambda: (raising(OPERATOR, "first"), raising(TRANSIENT, "second")),
                IngestOutcome.POISONED,
            ),
            id="operator-then-transient",
        ),
        pytest.param(
            SinkMix(
                lambda: (rejecting("first"), raising(OPERATOR, "second")),
                IngestOutcome.POISONED,
            ),
            id="rejecting-then-operator",
        ),
        pytest.param(
            SinkMix(
                lambda: (raising(OPERATOR, "first"), rejecting("second")),
                IngestOutcome.POISONED,
            ),
            id="operator-then-rejecting",
        ),
        pytest.param(
            SinkMix(
                lambda: (
                    SinkRoute(RaisingSink("first", RuntimeError("bus is down"))),
                    raising(OPERATOR, "second"),
                ),
                IngestOutcome.POISONED,
            ),
            id="unclassified-then-operator",
        ),
        pytest.param(
            SinkMix(
                lambda: (rejecting("first"), raising(TRANSIENT, "second")),
                IngestOutcome.RETRY,
            ),
            id="rejecting-beside-transient",
        ),
        pytest.param(
            SinkMix(lambda: (rejecting("bus"),), IngestOutcome.RETRY),
            id="rejecting-alone",
        ),
    ],
)


class TestSinkFailuresInOnePublish:
    @SINK_MIXES
    def test_gives_the_most_severe_outcome_of_the_sinks_that_failed_the_object(
        self, mix: SinkMix
    ) -> None:
        scene = Scene.create(ETAG, routes=mix.routes())

        outcomes = scene.notify(scene.target)

        assert outcomes == [mix.outcome]
        assert outcomes[0].disposition is mix.outcome.disposition

    @SINK_MIXES
    def test_releases_the_claim_and_keeps_the_staged_announcement(
        self, mix: SinkMix
    ) -> None:
        scene = Scene.create(ETAG, routes=mix.routes())

        scene.notify(scene.target)

        claim = probe_claim(scene.lake, scene.target)
        assert claim.status is ClaimStatus.ACQUIRED
        assert claim.has_pending
        assert scene.final_receipts(scene.target) == []

    @pytest.mark.parametrize(
        ("event_type_raised_on", "event_type_rejected_on", "expected"),
        [
            pytest.param(
                EventType.PARTITION_AVAILABLE,
                EventType.OBJECT_REJECTED,
                [IngestOutcome.POISONED, IngestOutcome.RETRY],
                id="operator-sink-takes-the-announcement",
            ),
            pytest.param(
                EventType.OBJECT_REJECTED,
                EventType.PARTITION_AVAILABLE,
                [IngestOutcome.RETRY, IngestOutcome.POISONED],
                id="operator-sink-takes-the-rejection",
            ),
        ],
    )
    def test_poisons_only_the_object_whose_events_reached_the_raising_sink(
        self,
        event_type_raised_on: EventType,
        event_type_rejected_on: EventType,
        expected: list[IngestOutcome],
    ) -> None:
        scene = Scene.create(
            ETAG,
            mate_data=NOT_PARQUET,
            routes=(
                SinkRoute(
                    RaisingSink("bus", OPERATOR.raised_by(PortCall.SINK_PUBLISH.value)),
                    SinkFilter(event_types=frozenset({event_type_raised_on})),
                ),
                SinkRoute(
                    FailingSink.failing_all("queue"),
                    SinkFilter(event_types=frozenset({event_type_rejected_on})),
                ),
            ),
        )

        outcomes = scene.notify(*scene.batch)

        assert outcomes == expected


@dataclass(frozen=True, slots=True)
class Closing:
    prepare: Callable[[Scene], None]
    outcome: IngestOutcome
    status: ReceiptStatus
    creations: int


def leave_registered(_scene: Scene) -> None:
    return None


def overwrite_in_the_store(scene: Scene) -> None:
    scene.objects.put(scene.target.key, OTHER_DATA)


def delete_from_the_store(scene: Scene) -> None:
    scene.objects.delete(scene.target.key)


REGISTERS = Closing(
    leave_registered, IngestOutcome.REGISTERED, ReceiptStatus.COMMITTED, 1
)
SUPERSEDES = Closing(
    overwrite_in_the_store, IngestOutcome.SUPERSEDED, ReceiptStatus.SUPERSEDED, 0
)
REMOVES = Closing(
    delete_from_the_store, IngestOutcome.OBJECT_REMOVED, ReceiptStatus.REMOVED, 0
)


TIMINGS = pytest.mark.parametrize(
    "timing", list(CrashTiming), ids=lambda timing: timing.value
)


COMPLETION_CASES = pytest.mark.parametrize(
    ("closing", "failure"),
    [
        pytest.param(closing, failure, id=f"{label}-{failure.label}")
        for label, closing in (
            ("registered", REGISTERS),
            ("superseded", SUPERSEDES),
            ("removed", REMOVES),
        )
        for failure in FAILURES
    ],
)


def completing_with(failure: Failure, timing: CrashTiming, closing: Closing) -> Scene:
    scene = Scene.create(
        ETAG,
        failing(
            PortCall.RECEIPTS_COMPLETE,
            lambda _target: failure.raised_by(PortCall.RECEIPTS_COMPLETE.value),
            timing,
        ),
    )
    closing.prepare(scene)

    return scene


class TestPortErrorWhileCompleting:
    @TIMINGS
    @COMPLETION_CASES
    def test_maps_the_error_to_its_outcome_and_registers_the_batch_mate(
        self, closing: Closing, failure: Failure, timing: CrashTiming
    ) -> None:
        scene = completing_with(failure, timing, closing)

        outcomes = scene.notify(*scene.batch)

        assert outcomes == [failure.outcome, IngestOutcome.REGISTERED]
        assert scene.claim_status(scene.mate) is ClaimStatus.FINALIZED

    @COMPLETION_CASES
    def test_replays_as_a_duplicate_once_the_receipt_landed(
        self, closing: Closing, failure: Failure
    ) -> None:
        scene = completing_with(failure, CrashTiming.AFTER, closing)
        scene.notify(*scene.batch)
        before = scene.footprint()

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [IngestOutcome.DUPLICATE, IngestOutcome.DUPLICATE]
        assert scene.footprint() == before
        assert scene.receipts.statuses[scene.target] == closing.status

    @COMPLETION_CASES
    def test_concludes_the_object_again_when_the_receipt_did_not_land(
        self, closing: Closing, failure: Failure
    ) -> None:
        scene = completing_with(failure, CrashTiming.BEFORE, closing)
        scene.notify(*scene.batch)

        outcomes = scene.notify(*scene.batch, correlation_id=REDELIVERY)

        assert outcomes == [closing.outcome, IngestOutcome.DUPLICATE]
        assert scene.receipts.statuses[scene.target] == closing.status
        assert len(scene.final_receipts(scene.target)) == 1
        assert len(scene.target_creations()) == closing.creations
        assert scene.claim_status(scene.target) is ClaimStatus.FINALIZED
