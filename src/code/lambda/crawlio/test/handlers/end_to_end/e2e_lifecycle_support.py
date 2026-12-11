from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cache

from crawlio.adapters.faults.crash_plan import (
    WRITE_CALLS,
    CrashPoint,
    CrashTiming,
    PortCall,
)
from crawlio.domain.events import Envelope, EventType
from crawlio.domain.identity import ObjectKey
from crawlio.domain.state import ChangeRecord
from crawlio.handlers.ingest import BatchResponse

from ...application.application_fixtures import csv_bytes, json_lines_bytes
from ..runtime_fixtures import (
    BOOTSTRAP_EVOLUTION,
    BUCKET,
    CUSTOMERS,
    DATABASE,
    INVENTORY,
    INVENTORY_REF,
    RATES,
    config_document,
    inventory_key,
    inventory_parquet,
    inventory_with_quantity_parquet,
    table_entry,
)
from ..sqs_fixtures import s3_test_event_notification
from .e2e_notifications import S3Write, SqsMessage, Wrap
from .e2e_snapshots import CatalogSnapshot
from .e2e_world import DEFAULT_REDELIVERY_DELAY, CrawlioWorld

INVENTORY_NAME = f"{INVENTORY_REF.database}.{INVENTORY}"
US_KEY = inventory_key("part-0.parquet", "us")
EU_KEY = inventory_key("part-0.parquet", "eu")
QUANTITY_KEY = inventory_key("quantity-1.parquet", "eu")
NUMERIC_NAME_KEY = inventory_key("numeric-1.parquet", "de")
AP_KEY = inventory_key("part-0.parquet", "ap")
TEST_EVENT_MESSAGE = SqsMessage("message-s3-test-event", s3_test_event_notification())
MALFORMED_MESSAGE = SqsMessage("message-malformed", "this is not a notification")
EXPORT_URI = f"s3://{BUCKET}/exports/"
ADDITIONAL_REGIONS = ("eu", "ap", "de", "jp", "br")
KEPT_TABLE_VERSIONS = 2
SEEDED_TABLE_VERSIONS = 4
STRICT_BOOTSTRAP_EVOLUTION: Mapping[str, object] = {
    "preset": "strict",
    "bootstrap": True,
}
NO_FAILURES = BatchResponse(batchItemFailures=[])
ONE_MINUTE = timedelta(minutes=1)
SWEPT_CALL_FAMILIES = ("receipts.", "catalog.", "state.", "sink.")


def inventory_world(
    evolution: Mapping[str, object] = BOOTSTRAP_EVOLUTION,
) -> CrawlioWorld:
    return CrawlioWorld.memory(config_document(evolution=evolution))


def bootstrapped_world(
    evolution: Mapping[str, object] = BOOTSTRAP_EVOLUTION,
) -> CrawlioWorld:
    world = inventory_world(evolution)
    ingest(world, US_KEY, inventory_parquet())

    return world


def quarantined_world() -> CrawlioWorld:
    world = bootstrapped_world(STRICT_BOOTSTRAP_EVOLUTION)
    ingest(world, QUANTITY_KEY, inventory_with_quantity_parquet())

    return world


def refresh_command(
    world: CrawlioWorld, source: ObjectKey, *options: str
) -> tuple[str, ...]:
    return (
        "schema",
        "refresh",
        world.config_uri,
        "--table",
        INVENTORY_NAME,
        "--from",
        source.uri,
        *options,
    )


def removal_grace_of(world: CrawlioWorld) -> timedelta:
    [contract] = world.runtime().registry.contracts

    return contract.removal_grace


def ingest(world: CrawlioWorld, key: ObjectKey, body: bytes) -> BatchResponse:
    response = world.deliver(world.put(key, body))
    world.advance(ONE_MINUTE)

    return response


def published_types(world: CrawlioWorld) -> list[EventType]:
    return [envelope.type for envelope in world.published()]


def published_ids(world: CrawlioWorld) -> frozenset[str]:
    return frozenset(envelope.id for envelope in world.published())


def published_of_type(world: CrawlioWorld, event_type: EventType) -> list[Envelope]:
    return [item for item in world.published() if item.type is event_type]


def failed_message_ids(response: BatchResponse) -> list[str]:
    return [item["itemIdentifier"] for item in response["batchItemFailures"]]


def evolution_change_of(world: CrawlioWorld) -> ChangeRecord:
    [evolution] = [
        record
        for record in world.change_records(INVENTORY_REF)
        if record.previous_snapshot is not None
    ]

    return evolution


@dataclass(frozen=True, slots=True)
class LakeObservation:
    catalog: CatalogSnapshot
    changes: tuple[ChangeRecord, ...]
    published: tuple[Envelope, ...]
    table_versions: tuple[str, ...]


def observe(world: CrawlioWorld) -> LakeObservation:
    versions = world.stores.table_versions.list_versions(INVENTORY_REF)

    return LakeObservation(
        world.catalog_snapshot(),
        world.change_records(INVENTORY_REF),
        world.published(),
        tuple(sorted(version.version_id for version in versions)),
    )


def seed_table_versions(world: CrawlioWorld, count: int) -> None:
    table = world.stores.catalog.get_table(INVENTORY_REF)
    assert table is not None
    for number in range(count):
        world.stores.table_versions.add(INVENTORY_REF, f"{table.snapshot} #{number}")
        world.advance(ONE_MINUTE)


@dataclass(frozen=True, slots=True)
class TextFormatCase:
    table: str
    extension: str
    entry: Mapping[str, object]
    body: bytes
    columns: tuple[str, ...]

    @property
    def key(self) -> ObjectKey:
        return ObjectKey(BUCKET, f"lake/{self.table}/region=us/part-0.{self.extension}")

    def world(self) -> CrawlioWorld:
        document = config_document(tables=[self.entry], evolution=BOOTSTRAP_EVOLUTION)

        return CrawlioWorld.memory(document)


RATES_COLUMNS = [
    {"name": "comp_cd", "type": "string"},
    {"name": "rate", "type": "double"},
]
CSV_CASE = TextFormatCase(
    RATES,
    "csv",
    table_entry(
        RATES,
        format={"type": "csv", "delimiter": ",", "headerLines": 1},
        columns=RATES_COLUMNS,
    ),
    csv_bytes([["A1", "1.5"], ["B2", "2.25"]], header=["comp_cd", "rate"]),
    ("comp_cd", "rate"),
)
JSON_CASE = TextFormatCase(
    CUSTOMERS,
    "json",
    table_entry(CUSTOMERS, format={"type": "json", "compression": "none"}),
    json_lines_bytes(
        [{"item_id": 1, "source": "web"}, {"item_id": 2, "source": "phone"}]
    ),
    ("item_id", "source"),
)


def mixed_batch(world: CrawlioWorld) -> tuple[SqsMessage, ...]:
    direct = world.message(world.put(US_KEY, inventory_parquet()), Wrap.DIRECT)
    through_sns = world.message(world.put(EU_KEY, inventory_parquet()), Wrap.SNS)
    through_bus = world.message(
        world.put(AP_KEY, inventory_parquet()), Wrap.EVENTBRIDGE
    )

    return direct, TEST_EVENT_MESSAGE, through_sns, MALFORMED_MESSAGE, through_bus


def evolved_world() -> CrawlioWorld:
    world = bootstrapped_world()
    ingest(world, EU_KEY, inventory_with_quantity_parquet())

    return world


def seeded_world() -> CrawlioWorld:
    world = evolved_world()
    seed_table_versions(world, SEEDED_TABLE_VERSIONS)

    return world


def rollback_command(
    world: CrawlioWorld, change: ChangeRecord, *options: str
) -> tuple[str, ...]:
    return (
        "rollback",
        world.config_uri,
        "--table",
        INVENTORY_NAME,
        "--change",
        change.id,
        *options,
    )


def exported_version_uri(version_id: str) -> str:
    return f"{EXPORT_URI}versions/{DATABASE}/{INVENTORY}/{version_id}.json"


def prune_command(*options: str) -> tuple[str, ...]:
    return (
        "versions",
        "prune",
        "--database",
        DATABASE,
        "--table",
        INVENTORY,
        "--keep",
        str(KEPT_TABLE_VERSIONS),
        "--export",
        EXPORT_URI,
        *options,
    )


@dataclass(frozen=True, slots=True)
class CliScenario:
    name: str
    build: Callable[[], CrawlioWorld]
    command: Callable[[CrawlioWorld, tuple[str, ...]], tuple[str, ...]]


def readmitting_refresh(
    world: CrawlioWorld, options: tuple[str, ...]
) -> tuple[str, ...]:
    return refresh_command(world, QUANTITY_KEY, "--readmit", *options)


def rolling_back(world: CrawlioWorld, options: tuple[str, ...]) -> tuple[str, ...]:
    return rollback_command(world, evolution_change_of(world), *options)


def pruning(_world: CrawlioWorld, options: tuple[str, ...]) -> tuple[str, ...]:
    return prune_command(*options)


CLI_SCENARIOS = (
    CliScenario("schema-refresh-readmit", quarantined_world, readmitting_refresh),
    CliScenario("rollback", evolved_world, rolling_back),
    CliScenario("versions-prune", seeded_world, pruning),
)


@dataclass(frozen=True, slots=True)
class PendingIngest:
    world: CrawlioWorld
    write: S3Write


@dataclass(frozen=True, slots=True)
class IngestScenario:
    name: str
    build: Callable[[], PendingIngest]


def first_object_ingest() -> PendingIngest:
    world = inventory_world()

    return PendingIngest(world, world.put(US_KEY, inventory_parquet()))


def evolving_object_ingest() -> PendingIngest:
    world = bootstrapped_world()

    return PendingIngest(world, world.put(EU_KEY, inventory_with_quantity_parquet()))


INGEST_SCENARIOS = (
    IngestScenario("bootstrap", first_object_ingest),
    IngestScenario("evolution", evolving_object_ingest),
)


def is_swept(call: PortCall) -> bool:
    return call in WRITE_CALLS and call.value.startswith(SWEPT_CALL_FAMILIES)


def write_points_of(trace: Sequence[PortCall]) -> tuple[CrashPoint, ...]:
    occurrences: Counter[PortCall] = Counter()
    points: list[CrashPoint] = []
    for call in trace:
        occurrences[call] += 1
        if is_swept(call):
            points += [
                CrashPoint(call, timing, occurrences[call]) for timing in CrashTiming
            ]

    return tuple(points)


def write_points_of_one_ingest(scenario: IngestScenario) -> tuple[CrashPoint, ...]:
    pending = scenario.build()
    pending.world.reset_counters()
    pending.world.deliver(pending.write)

    return write_points_of(pending.world.calls())


def schema_race() -> PendingIngest:
    world = bootstrapped_world()
    first = world.put(EU_KEY, inventory_with_quantity_parquet())
    rival = world.message(world.put(AP_KEY, inventory_with_quantity_parquet()))

    def rival_delivers() -> None:
        world.deliver(rival)

    world.when(PortCall.CATALOG_UPDATE_SCHEMA, rival_delivers)

    return PendingIngest(world, first)


def lease_takeover() -> tuple[CrawlioWorld, SqsMessage]:
    world = bootstrapped_world()
    message = world.message(world.put(EU_KEY, inventory_parquet()))

    def successor_takes_over() -> None:
        world.advance(DEFAULT_REDELIVERY_DELAY)
        world.deliver(message.redelivered)

    world.when(PortCall.RECEIPTS_STAGE, successor_takes_over)

    return world, message


SWEEP_CASES = tuple(
    (scenario, point)
    for scenario in INGEST_SCENARIOS
    for point in write_points_of_one_ingest(scenario)
)
SWEEP_IDS = tuple(
    f"{scenario.name}-{point.timing}-{point.call}-{point.occurrence}"
    for scenario, point in SWEEP_CASES
)


@dataclass(frozen=True, slots=True)
class SettledIngest:
    crashes: int
    fired: tuple[CrashPoint, ...]
    published_ids: frozenset[str]
    announcement_ids: tuple[str, ...]
    catalog: CatalogSnapshot
    final_receipts: int
    in_flight_receipts: int
    change_ids: tuple[str, ...]


@cache
def settled_ingest(
    scenario: IngestScenario, point: CrashPoint | None = None
) -> SettledIngest:
    pending = scenario.build()
    crashing = pending.world if point is None else pending.world.with_crashes(point)
    settlement = crashing.deliver_until_settled(pending.write)
    receipts = pending.world.receipts_for(pending.write.key)
    fired = () if crashing.crash_plan is None else crashing.crash_plan.fired

    return SettledIngest(
        crashes=settlement.crashes,
        fired=tuple(item for item in fired if isinstance(item, CrashPoint)),
        published_ids=published_ids(pending.world),
        announcement_ids=pending.world.partition_available_ids_for(pending.write.key),
        catalog=pending.world.catalog_snapshot(),
        final_receipts=len(receipts.final),
        in_flight_receipts=len(receipts.in_flight),
        change_ids=tuple(
            record.id for record in pending.world.change_records(INVENTORY_REF)
        ),
    )
