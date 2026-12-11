from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.faults.crash_plan import (
    CrashPlan,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.adapters.memory.event_sink import FailingSink
from crawlio.adapters.memory.receipt_store import _Lease
from crawlio.application.ingest_work import Disposition, IngestOutcome
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.domain.identity import ObjectKey
from crawlio.domain.object_events import ObjectEventKind
from crawlio.domain.state import ReceiptStatus

from ..application.application_fixtures import BUCKET, INVENTORY_SCHEMA, Lake
from ..application.ingest_fixtures import CONTRACT, VALUES
from .convergence import (
    Convergence,
    verify_fenced,
)
from .fault_matrix import (
    FLOWS,
    INVENTORY_FIRST,
    INVENTORY_OTHER_HOUR,
    INVENTORY_SECOND,
    KNOWN_EVENT_GAPS,
    SPLIT_PARTITION_INVARIANTS,
    STAGED_REPLAY_POINTS,
    WITH_QUANTITY,
    FlowEvent,
    IngestFlow,
    StoredObject,
    publishes_rewritten,
)
from .replay_harness import (
    CREATED,
    FLOW_BY_NAME,
    Arrangement,
    HookedPlan,
    IngestWorker,
    Scenario,
    Settlement,
    event_of,
    holds_claim,
    holds_unfinished_claim,
    is_terminal,
    merged_sink_view,
    positioned_points,
    resume_against_live_successor,
    scenario_of,
    sequenced_scenario,
    settle,
    settled_lake,
    take_over_mid_flight,
    verify_converged,
    versions_of,
)

REMOVED = ObjectEventKind.REMOVED
MISPLACED_KEY = ObjectKey(BUCKET, "lake/inventory/arrivalYear=2026/part-0.parquet")
CONFLICT_ATTEMPTS = (1, 2, 3)
REDELIVERY_CORRELATION_ID = "message-2"
TAKEOVER_GAP_INVARIANTS: dict[tuple[str, str], tuple[str, ...]] = dict.fromkeys(
    KNOWN_EVENT_GAPS, SPLIT_PARTITION_INVARIANTS
)


def gap_mark(boundary: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(
        strict=True, raises=AssertionError, reason=f"A9 gap: {boundary}"
    )


def gap_marks(
    gaps: Mapping[tuple[str, str], str], flow: IngestFlow, point: CrashPoint
) -> list[pytest.MarkDecorator]:
    boundary = gaps.get((flow.name, str(point)))

    return [] if boundary is None else [gap_mark(boundary)]


def local_flow(
    name: str,
    outcomes: tuple[IngestOutcome, ...],
    *events: FlowEvent,
    settled: tuple[StoredObject, ...] = (),
) -> IngestFlow:
    return IngestFlow(
        name=name,
        contract=CONTRACT,
        table=INVENTORY_SCHEMA,
        settled=settled,
        earlier=(),
        events=events,
        outcomes=outcomes,
        trace=(),
    )


def misplaced_object() -> Arrangement:
    lake = Lake.create()
    lake.create_table(CONTRACT, INVENTORY_SCHEMA)
    event = lake.created(lake.put(MISPLACED_KEY, INVENTORY_FIRST.data))

    return Arrangement(lake, CONTRACT, (event,), ())


CONFLICTED_SCENARIOS = (
    scenario_of(FLOW_BY_NAME["evolve-adds-column"]),
    scenario_of(
        local_flow(
            "evolve-then-narrower-object",
            (IngestOutcome.REGISTERED, IngestOutcome.REGISTERED),
            FlowEvent(CREATED, WITH_QUANTITY),
            FlowEvent(CREATED, INVENTORY_SECOND),
        ),
        regroups_announcements=True,
    ),
)
PARTITION_WRITE_CALLS = {
    PortCall.CATALOG_CREATE_PARTITIONS,
    PortCall.CATALOG_DELETE_PARTITIONS,
}
PARTITION_WRITE_SCENARIOS = tuple(
    scenario_of(flow) for flow in FLOWS if PARTITION_WRITE_CALLS & set(flow.trace)
)


class TestCatalogConflict:
    @pytest.mark.parametrize("scenario", CONFLICTED_SCENARIOS, ids=lambda s: s.name)
    def test_a_single_conflict_is_retried_within_the_batch(
        self, scenario: Scenario
    ) -> None:
        reference = scenario.reference()
        actual = scenario.build()
        plan = CrashPlan()
        actual.lake.catalog.fail_next_update_with_conflict()

        settlement = settle(
            actual.lake,
            actual.contract,
            actual.events,
            IngestWorker.over(actual.lake, actual.contract, plan),
        )

        assert plan.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == 2
        assert settlement.attempts == 1
        Convergence(reference.lake, actual.lake).verify(actual.inputs())

    @pytest.mark.parametrize("scenario", CONFLICTED_SCENARIOS, ids=lambda s: s.name)
    def test_exhausted_conflicts_are_replayed_to_the_fault_free_result(
        self, scenario: Scenario
    ) -> None:
        reference = scenario.reference()
        actual = scenario.build()
        plan = HookedPlan()
        for attempt in CONFLICT_ATTEMPTS:
            plan.at(
                CrashPoint(PortCall.CATALOG_UPDATE_SCHEMA, CrashTiming.BEFORE, attempt),
                actual.lake.catalog.fail_next_update_with_conflict,
            )

        settlement = settle(
            actual.lake,
            actual.contract,
            actual.events,
            IngestWorker.over(actual.lake, actual.contract, plan),
        )

        assert plan.calls_to(PortCall.CATALOG_UPDATE_SCHEMA) == len(CONFLICT_ATTEMPTS)
        assert not is_terminal(settlement.first)
        assert settlement.attempts == 2
        verify_converged(reference, actual, scenario.regroups_announcements)


class TestPartitionWriteFailure:
    @pytest.mark.parametrize(
        "scenario", PARTITION_WRITE_SCENARIOS, ids=lambda s: s.name
    )
    def test_the_replay_repairs_a_failed_partition_write(
        self, scenario: Scenario
    ) -> None:
        reference = scenario.reference()
        actual = scenario.build()
        actual.lake.catalog.fail_next_partition_write(VALUES)

        settlement = settle(actual.lake, actual.contract, actual.events)

        assert not is_terminal(settlement.first)
        assert settlement.attempts == 2
        Convergence(reference.lake, actual.lake).verify(actual.inputs())


AVAILABLE = EventType.PARTITION_AVAILABLE
CHANGED = EventType.SCHEMA_CHANGED
PROPOSED = EventType.SCHEMA_CHANGE_PROPOSED
QUARANTINED = EventType.SCHEMA_QUARANTINED
REJECTED = EventType.OBJECT_REJECTED
EMPTY_CANDIDATE = EventType.PARTITION_EMPTY_CANDIDATE
REMOVAL = EventType.PARTITION_REMOVED
VIOLATION = EventType.LAYOUT_VIOLATION
EMITTED_TYPES: dict[str, frozenset[EventType]] = {
    "register-new-partition": frozenset({AVAILABLE}),
    "register-existing-partition": frozenset({AVAILABLE}),
    "register-batch": frozenset({AVAILABLE}),
    "register-batch-same-partition": frozenset({AVAILABLE}),
    "bootstrap-first-object": frozenset({CHANGED, AVAILABLE}),
    "evolve-adds-column": frozenset({CHANGED, AVAILABLE}),
    "propose-change": frozenset({PROPOSED, AVAILABLE}),
    "quarantine-change": frozenset({QUARANTINED}),
    "quarantine-missing-table": frozenset({QUARANTINED}),
    "reject-corrupt-object": frozenset({REJECTED}),
    "remove-marks-partition-empty": frozenset({EMPTY_CANDIDATE}),
    "expire-removes-partition": frozenset({REMOVAL}),
    "expire-removes-empty-partition": frozenset({REMOVAL}),
    "layout-violation": frozenset({VIOLATION}),
}
SINK_SCENARIOS = (
    *(scenario_of(flow) for flow in FLOWS),
    Scenario("layout-violation", misplaced_object, (IngestOutcome.LAYOUT_VIOLATION,)),
)


@dataclass(frozen=True, slots=True)
class Rejection:
    scenario: Scenario
    types: frozenset[EventType] | None
    nth: int | None = None

    @property
    def label(self) -> str:
        if self.types is None:
            return f"{self.scenario.name}::all"
        (only,) = self.types
        suffix = "" if self.nth is None else f"#{self.nth}"

        return f"{self.scenario.name}::{only.value}{suffix}"

    def rejected_ids(self, reference: Arrangement) -> list[str]:
        assert self.types is not None
        matching = [
            envelope.id
            for envelope in reference.emitted()
            if envelope.type in self.types
        ]

        return matching if self.nth is None else [matching[self.nth]]

    def sink_over(self, reference: Arrangement) -> FailingSink:
        if self.types is None:
            return FailingSink.failing_all()

        return FailingSink.failing(self.rejected_ids(reference))


REGISTER_BATCH = scenario_of(FLOW_BY_NAME["register-batch"])
REJECTIONS = [
    *(
        Rejection(scenario, frozenset({emitted}))
        for scenario in SINK_SCENARIOS
        for emitted in sorted(EMITTED_TYPES[scenario.name])
    ),
    *(
        Rejection(scenario, None)
        for scenario in SINK_SCENARIOS
        if len(EMITTED_TYPES[scenario.name]) > 1
    ),
    *(Rejection(REGISTER_BATCH, frozenset({AVAILABLE}), nth) for nth in range(2)),
]


@dataclass(frozen=True, slots=True)
class RejectedRun:
    reference: Arrangement
    actual: Arrangement
    settlement: Settlement
    sink: FailingSink

    @property
    def convergence(self) -> Convergence:
        return Convergence(
            self.reference.lake, merged_sink_view(self.actual.lake, self.sink)
        )


def reject_then_recover(rejection: Rejection) -> RejectedRun:
    reference = rejection.scenario.reference()
    actual = rejection.scenario.build()
    sink = rejection.sink_over(reference)
    first = IngestWorker.over(actual.lake, actual.contract, sink=sink)
    settlement = settle(actual.lake, actual.contract, actual.events, first)

    return RejectedRun(reference, actual, settlement, sink)


class TestSinkRejection:
    @pytest.mark.parametrize("scenario", SINK_SCENARIOS, ids=lambda s: s.name)
    def test_the_pinned_event_types_are_what_the_scenario_publishes(
        self, scenario: Scenario
    ) -> None:
        published = {envelope.type for envelope in scenario.reference().emitted()}
        assert published == EMITTED_TYPES[scenario.name]

    @pytest.mark.parametrize("rejection", REJECTIONS, ids=lambda r: r.label)
    def test_a_rejected_publication_is_retried_and_converges_with_the_fault_free_run(
        self, rejection: Rejection
    ) -> None:
        run = reject_then_recover(rejection)

        assert not is_terminal(run.settlement.first)
        if rejection.types is not None:
            offered = {
                envelope.id
                for envelope in run.reference.emitted()
                if envelope.type in rejection.types
            }
            rejected = set(rejection.rejected_ids(run.reference))
            assert rejected
            accepted = {envelope.id for envelope in run.sink.published} & offered
            assert accepted == offered - rejected
        run.convergence.verify(run.actual.inputs())

    def test_a_staged_quarantine_keeps_its_id_when_the_table_appears_before_the_retry(
        self,
    ) -> None:
        scenario = scenario_of(FLOW_BY_NAME["quarantine-missing-table"])
        reference = scenario.reference()
        reference.lake.create_table(reference.contract, INVENTORY_SCHEMA)
        actual = scenario.build()
        sink = FailingSink.failing_all()
        first = IngestWorker.over(actual.lake, actual.contract, sink=sink)

        settlement = settle(
            actual.lake,
            actual.contract,
            actual.events,
            first,
            lambda: actual.lake.create_table(actual.contract, INVENTORY_SCHEMA),
        )

        assert not is_terminal(settlement.first)
        Convergence(reference.lake, actual.lake).verify(actual.inputs())


TAKEOVER_CASES = [
    (flow, point)
    for flow in FLOWS
    if PortCall.RECEIPTS_CLAIM in flow.trace
    for position, point in positioned_points(flow.trace)
    if holds_claim(flow.trace, position, point)
]
TAKEOVERS = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow, point in TAKEOVER_CASES
]
TAKEOVER_GAP_DIVERGENCES = [
    pytest.param(
        flow,
        point,
        invariant,
        id=f"{flow.name}::{point}::{invariant}",
        marks=gap_marks(KNOWN_EVENT_GAPS, flow, point),
    )
    for flow, point in TAKEOVER_CASES
    for invariant in TAKEOVER_GAP_INVARIANTS.get((flow.name, str(point)), ())
]


LIVE_LEASE_CASES = [
    pytest.param(flow, point, id=f"{flow.name}::{point}")
    for flow in FLOWS
    if PortCall.RECEIPTS_CLAIM in flow.trace
    for position, point in positioned_points(flow.trace)
    if holds_unfinished_claim(flow.trace, position, point)
]


class TestLiveLease:
    @pytest.mark.parametrize(("flow", "point"), LIVE_LEASE_CASES)
    def test_a_resumed_worker_finalizes_nothing_while_the_successor_holds_the_lease(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        live = resume_against_live_successor(flow, point)

        unfinished = {
            version
            for version in live.actual.versions
            if version not in live.finalized_on_takeover
        }
        assert unfinished
        assert {claim.version for claim in live.held} == unfinished
        for event, outcome in zip(live.actual.events, live.resumed, strict=True):
            if event.version in unfinished:
                assert outcome.disposition is Disposition.RETRY
        live.require_nothing_finalized()

    @pytest.mark.parametrize(("flow", "point"), LIVE_LEASE_CASES)
    def test_a_store_that_ignores_claim_tokens_lets_the_resumed_worker_finalize(
        self, flow: IngestFlow, point: CrashPoint, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            _Lease, "is_held_by", lambda lease, claim: lease.version == claim.version
        )
        live = resume_against_live_successor(flow, point)

        with pytest.raises(AssertionError, match="fencing failed"):
            live.require_nothing_finalized()


class TestLeaseExpiry:
    @pytest.mark.parametrize(("flow", "point"), TAKEOVERS)
    def test_everything_but_the_known_event_gaps_converges_once_the_first_worker_resumes(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        reference = scenario_of(flow).reference()
        takeover = take_over_mid_flight(flow, point)
        gapped = TAKEOVER_GAP_INVARIANTS.get((flow.name, str(point)), ())

        Convergence(reference.lake, takeover.actual.lake).verify_without(
            takeover.actual.inputs(), *gapped
        )

    @pytest.mark.parametrize(("flow", "point", "invariant"), TAKEOVER_GAP_DIVERGENCES)
    def test_the_known_gap_invariant_converges_once_the_first_worker_resumes(
        self, flow: IngestFlow, point: CrashPoint, invariant: str
    ) -> None:
        reference = scenario_of(flow).reference()
        takeover = take_over_mid_flight(flow, point)

        Convergence(reference.lake, takeover.actual.lake).verify_only(
            takeover.actual.inputs(), invariant
        )

    def test_every_known_gap_names_a_real_takeover_point(self) -> None:
        points = {(flow.name, str(point)) for flow, point in TAKEOVER_CASES}

        assert set(KNOWN_EVENT_GAPS) <= points
        assert set(TAKEOVER_GAP_INVARIANTS) == set(KNOWN_EVENT_GAPS)
        assert points >= STAGED_REPLAY_POINTS

    @pytest.mark.parametrize(("flow", "point"), TAKEOVERS)
    def test_the_second_worker_settles_and_the_resumed_workers_claims_stay_fenced(
        self, flow: IngestFlow, point: CrashPoint
    ) -> None:
        takeover = take_over_mid_flight(flow, point)

        assert is_terminal(takeover.second)
        verify_fenced(takeover.actual.lake.receipts, takeover.stale_claims)


R = IngestOutcome.REGISTERED
S = IngestOutcome.SUPERSEDED
X = IngestOutcome.OBJECT_REMOVED
D = IngestOutcome.DUPLICATE
N = IngestOutcome.IGNORED
COMMITTED = ReceiptStatus.COMMITTED
SAME_FILE = INVENTORY_FIRST.file_name
FIRST_NARROW = INVENTORY_FIRST
SECOND_NARROW = replace(INVENTORY_SECOND, file_name=SAME_FILE)
FIRST_WIDE = replace(WITH_QUANTITY, file_name=SAME_FILE)


def overwritten(first: StoredObject, second: StoredObject) -> Arrangement:
    lake, _ = settled_lake(CONTRACT, INVENTORY_SCHEMA)
    events = tuple(
        event_of(lake, CONTRACT, FlowEvent(CREATED, stored))
        for stored in (first, second)
    )

    return Arrangement(lake, CONTRACT, events, versions_of(events[1:]))


def vanished(
    settled: tuple[StoredObject, ...],
    gone: StoredObject,
    survivors: tuple[StoredObject, ...],
) -> Arrangement:
    lake, settled_events = settled_lake(CONTRACT, INVENTORY_SCHEMA, settled)
    stale = event_of(lake, CONTRACT, FlowEvent(CREATED, gone))
    live = tuple(
        event_of(lake, CONTRACT, FlowEvent(CREATED, stored)) for stored in survivors
    )
    removal = event_of(lake, CONTRACT, FlowEvent(REMOVED, gone))

    return Arrangement(
        lake,
        CONTRACT,
        (stale, *live, removal),
        versions_of((*settled_events, *live)),
    )


def redelivered(stored: Sequence[StoredObject]) -> Arrangement:
    lake, _ = settled_lake(CONTRACT, INVENTORY_SCHEMA)
    events = tuple(
        event_of(lake, CONTRACT, FlowEvent(CREATED, item)) for item in stored
    )
    copies = tuple(
        lake.created(version, REDELIVERY_CORRELATION_ID)
        for version in versions_of(events)
    )

    return Arrangement(lake, CONTRACT, (*events, *copies), versions_of(events))


Batches = tuple[tuple[int, ...], ...]
Outcomes = tuple[tuple[IngestOutcome, ...], ...]
Fates = tuple[tuple[int, ReceiptStatus | None], ...]


@dataclass(frozen=True, slots=True)
class Redelivery:
    name: str
    build: Callable[[], Arrangement]
    reference: Batches
    deliveries: tuple[tuple[Batches, Outcomes], ...]
    fates: Fates = ()
    regroups_announcements: bool = False


def batch_label(batches: Batches) -> str:
    return "|".join(",".join(map(str, batch)) for batch in batches)


def redelivery_params(cases: Sequence[Redelivery]) -> list[object]:
    return [
        pytest.param(case, batches, outcomes, id=f"{case.name}::{batch_label(batches)}")
        for case in cases
        for batches, outcomes in case.deliveries
    ]


OVERWRITE_DELIVERIES = (
    (((0,), (1,)), ((S,), (R,))),
    (((0, 1),), ((S, R),)),
    (((1,), (0,)), ((R,), (S,))),
    (((1, 0),), ((R, S),)),
)
VANISH_DELIVERIES = (
    (((0,), (1,)), ((X,), (N,))),
    (((0, 1),), ((X, N),)),
    (((1,), (0,)), ((N,), (X,))),
    (((1, 0),), ((N, X),)),
)
VANISH_BESIDE_LIVE_DELIVERIES = (
    (((0,), (1,), (2,)), ((X,), (R,), (N,))),
    (((0, 1, 2),), ((X, R, N),)),
    (((2,), (1,), (0,)), ((N,), (R,), (X,))),
    (((2, 1, 0),), ((N, R, X),)),
)
REBATCH_DELIVERIES = (
    (((0,), (1,), (2,)), ((R,), (R,), (R,))),
    (((2,), (1,), (0,)), ((R,), (R,), (R,))),
    (((2, 1, 0),), ((R, R, R),)),
    (((0, 1), (2,)), ((R, R), (R,))),
    (((0,), (1, 2)), ((R,), (R, R))),
    (((0, 0, 1, 2),), ((R, R, R, R),)),
    (((0, 3, 1, 2),), ((R, D, R, R),)),
    (((0, 1, 2), (3, 4, 5)), ((R, R, R), (D, D, D))),
    (((0,), (3,), (1, 2)), ((R,), (D,), (R, R))),
)
EVOLVE_ORDER_DELIVERIES = (
    (((1, 0),), ((R, R),)),
    (((0,), (1,)), ((R,), (R,))),
    (((1,), (0,)), ((R,), (R,))),
    (((0, 1), (2, 3)), ((R, R), (D, D))),
)


def overwrite_case(name: str, first: StoredObject, second: StoredObject) -> Redelivery:
    return Redelivery(
        name,
        lambda: overwritten(first, second),
        ((1,),),
        OVERWRITE_DELIVERIES,
        ((0, ReceiptStatus.SUPERSEDED), (1, COMMITTED)),
    )


OVERWRITE_CASES = [
    overwrite_case("overwritten-narrow", FIRST_NARROW, SECOND_NARROW),
    overwrite_case("overwritten-wider", FIRST_NARROW, FIRST_WIDE),
    overwrite_case("overwritten-narrower", FIRST_WIDE, SECOND_NARROW),
]
VANISH_CASES = [
    Redelivery(
        "vanished-beside-sibling",
        lambda: vanished((INVENTORY_FIRST,), INVENTORY_SECOND, ()),
        ((1,),),
        VANISH_DELIVERIES,
        ((0, ReceiptStatus.REMOVED),),
    ),
    Redelivery(
        "vanished-beside-live-sibling",
        lambda: vanished((), INVENTORY_FIRST, (INVENTORY_SECOND,)),
        ((1, 2),),
        VANISH_BESIDE_LIVE_DELIVERIES,
        ((0, ReceiptStatus.REMOVED), (1, COMMITTED)),
    ),
    Redelivery(
        "vanished-beside-other-partition",
        lambda: vanished((), INVENTORY_FIRST, (INVENTORY_OTHER_HOUR,)),
        ((1, 2),),
        VANISH_BESIDE_LIVE_DELIVERIES,
        ((0, ReceiptStatus.REMOVED), (1, COMMITTED)),
    ),
]
REBATCH_CASES = [
    Redelivery(
        "three-objects",
        lambda: redelivered((INVENTORY_FIRST, INVENTORY_SECOND, INVENTORY_OTHER_HOUR)),
        ((0, 1, 2),),
        REBATCH_DELIVERIES,
        regroups_announcements=True,
    ),
    Redelivery(
        "wide-and-narrow",
        lambda: redelivered((WITH_QUANTITY, INVENTORY_SECOND)),
        ((0, 1),),
        EVOLVE_ORDER_DELIVERIES,
        regroups_announcements=True,
    ),
]


SETTLED_SCENARIOS = [
    scenario_of(flow) for flow in FLOWS if PortCall.RECEIPTS_CLAIM in flow.trace
]
SEQUENCED_SCENARIOS = [sequenced_scenario(scenario) for scenario in SETTLED_SCENARIOS]


class TestRedelivery:
    @pytest.mark.parametrize(
        ("case", "batches", "outcomes"),
        redelivery_params([*OVERWRITE_CASES, *VANISH_CASES, *REBATCH_CASES]),
    )
    def test_the_same_events_in_any_delivery_converge_to_the_reference(
        self, case: Redelivery, batches: Batches, outcomes: Outcomes
    ) -> None:
        reference = case.build()
        reference.deliver(case.reference)
        reference.assert_every_version_final()
        actual = case.build()

        settlements = actual.deliver(batches)

        assert tuple(s.outcomes for s in settlements) == outcomes
        assert [s.attempts for s in settlements] == [1] * len(batches)
        actual.assert_every_version_final()
        assert {
            index: actual.final_status_of(index) for index, _ in case.fates
        } == dict(case.fates)
        verify_converged(
            reference,
            actual,
            case.regroups_announcements and actual.splits_a_partition(batches),
        )

    @pytest.mark.parametrize("scenario", SETTLED_SCENARIOS, ids=lambda s: s.name)
    def test_a_settled_batch_redelivered_without_sequencers_only_claims_and_heads(
        self, scenario: Scenario
    ) -> None:
        reference = scenario.reference()
        actual = scenario.reference()
        plan = HookedPlan()

        outcomes = IngestWorker.over(actual.lake, actual.contract, plan).handle(
            actual.events
        )

        assert set(outcomes) == {IngestOutcome.DUPLICATE}
        assert set(plan.trace) == {PortCall.RECEIPTS_CLAIM, PortCall.OBJECTS_HEAD}
        Convergence(reference.lake, actual.lake).verify(actual.inputs())

    @pytest.mark.parametrize("scenario", SEQUENCED_SCENARIOS, ids=lambda s: s.name)
    def test_a_settled_batch_redelivered_with_sequencers_only_claims(
        self, scenario: Scenario
    ) -> None:
        reference = scenario.reference()
        actual = scenario.reference()
        plan = HookedPlan()

        outcomes = IngestWorker.over(actual.lake, actual.contract, plan).handle(
            actual.events
        )

        assert set(outcomes) == {IngestOutcome.DUPLICATE}
        assert plan.trace == [PortCall.RECEIPTS_CLAIM] * len(actual.events)
        Convergence(reference.lake, actual.lake).verify(actual.inputs())


def reannounces_under_a_second_id(patch: pytest.MonkeyPatch) -> None:
    publishes_rewritten(
        patch,
        lambda envelopes: [
            *envelopes,
            *(
                replace(envelope, id=f"{envelope.id}-again")
                for envelope in envelopes
                if envelope.type is EventType.PARTITION_AVAILABLE
            ),
        ],
    )


class TestAnnouncementInvariantDetectsBreaks:
    def test_an_object_announced_under_a_second_id_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reannounces_under_a_second_id(monkeypatch)
        actual = scenario_of(FLOW_BY_NAME["register-new-partition"]).reference()

        with pytest.raises(AssertionError, match="announcements diverged"):
            Convergence(actual.lake, actual.lake).verify(actual.inputs())
        with pytest.raises(AssertionError, match="announcements diverged"):
            verify_converged(actual, actual, regrouped=True)


ANNOUNCEMENT_BREAKS: dict[str, Callable[[Envelope], Envelope]] = {
    "origin": lambda envelope: replace(envelope, origin=EventOrigin.RECONCILE),
    "database": lambda envelope: replace(envelope, database="elsewhere"),
    "location": lambda envelope: replace(
        envelope, detail={**envelope.detail, "location": "s3://elsewhere/"}
    ),
    "objects": lambda envelope: replace(
        envelope, detail={**envelope.detail, "objects": []}
    ),
    "id": lambda envelope: replace(envelope, id=f"{envelope.id}-renamed"),
}
THREE_OBJECTS = REBATCH_CASES[0]
SPLIT_THREE_OBJECTS: Batches = ((0,), (1,), (2,))


def delivered_with_announcements_rewritten(
    rewrite: Callable[[Sequence[Envelope]], list[Envelope]],
    patch: pytest.MonkeyPatch,
) -> tuple[Arrangement, Arrangement]:
    reference = THREE_OBJECTS.build()
    reference.deliver(THREE_OBJECTS.reference)
    publishes_rewritten(patch, rewrite)
    actual = THREE_OBJECTS.build()
    actual.deliver(SPLIT_THREE_OBJECTS)
    assert actual.splits_a_partition(SPLIT_THREE_OBJECTS)

    return reference, actual


class TestRegroupedAnnouncementsDetectBreaks:
    @pytest.mark.parametrize("name", sorted(ANNOUNCEMENT_BREAKS))
    def test_a_rewritten_announcement_is_reported(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rewrite = ANNOUNCEMENT_BREAKS[name]
        reference, actual = delivered_with_announcements_rewritten(
            lambda envelopes: [
                rewrite(envelope) if envelope.type is AVAILABLE else envelope
                for envelope in envelopes
            ],
            monkeypatch,
        )

        with pytest.raises(AssertionError, match="regrouped announcements diverged"):
            verify_converged(reference, actual, regrouped=True)

    def test_an_announcement_published_twice_under_its_own_id_is_tolerated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reference, actual = delivered_with_announcements_rewritten(
            lambda envelopes: [
                *envelopes,
                *(envelope for envelope in envelopes if envelope.type is AVAILABLE),
            ],
            monkeypatch,
        )

        verify_converged(reference, actual, regrouped=True)
