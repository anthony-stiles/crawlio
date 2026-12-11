from collections.abc import Callable
from itertools import accumulate, pairwise

import pytest
from crawlio.application.partition_repair import RepairOutcome
from crawlio.domain.events import EventType, PartitionAvailable, RegisteredObject
from crawlio.domain.reconcile_plan import ReconcileAction

from .application_fixtures import CORRELATION_ID
from .partition_repair_fixtures import (
    ADDITIVE_CONTRACT,
    CONTRACT,
    LATER,
    RUN_ID,
    BatchSink,
    Scene,
    counted,
    envelope_ids,
    inventory_file,
    quantity_file,
    uncounted,
)

NEWEST_ROWS = 3
CHUNKINGS = [
    pytest.param(
        PartitionAvailable.MAX_OBJECTS,
        (PartitionAvailable.MAX_OBJECTS,),
        id="exactly-the-limit",
    ),
    pytest.param(
        PartitionAvailable.MAX_OBJECTS + 1,
        (PartitionAvailable.MAX_OBJECTS, 1),
        id="one-over-the-limit",
    ),
    pytest.param(
        120,
        (
            PartitionAvailable.MAX_OBJECTS,
            PartitionAvailable.MAX_OBJECTS,
            120 - 2 * PartitionAvailable.MAX_OBJECTS,
        ),
        id="many-over-the-limit",
    ),
]


def put_numbered_objects(
    scene: Scene, count: int, make_file: Callable[[int], bytes] = inventory_file
) -> list[RegisteredObject]:
    versions = [
        scene.put_data(f"part-{index:04d}.parquet", make_file(1))
        for index in range(count - 1)
    ]
    newest = scene.put_data(f"part-{count - 1:04d}.parquet", make_file(NEWEST_ROWS))

    return [*(uncounted(version) for version in versions), counted(newest, NEWEST_ROWS)]


def announcements_of(
    scene: Scene, objects: list[RegisteredObject], sizes: tuple[int, ...]
) -> list[PartitionAvailable]:
    bounds = pairwise(accumulate(sizes, initial=0))

    return [scene.available(*objects[start:stop]) for start, stop in bounds]


class TestAnnouncingALargePartition:
    @pytest.mark.parametrize(("count", "sizes"), CHUNKINGS)
    def test_publishes_one_partition_available_per_chunk_in_key_order_in_one_batch(
        self, count: int, sizes: tuple[int, ...]
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        objects = put_numbered_objects(scene, count)
        sink = BatchSink()

        outcome = scene.repair_publishing_to(sink).apply(
            scene.item(ReconcileAction.REGISTER), RUN_ID
        )

        announced = announcements_of(scene, objects, sizes)
        assert outcome is RepairOutcome.REGISTERED
        assert sink.batches == [
            tuple(scene.envelope(event, RUN_ID) for event in announced)
        ]
        assert len(set(envelope_ids(sink.batches[0]))) == len(sizes)

    def test_publishes_the_schema_change_before_every_chunk_in_the_same_batch(
        self,
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        before = scene.create_table()
        objects = put_numbered_objects(
            scene, PartitionAvailable.MAX_OBJECTS + 1, quantity_file
        )
        sink = BatchSink()

        outcome = scene.repair_publishing_to(sink).apply(
            scene.item(ReconcileAction.REGISTER), RUN_ID
        )

        announced = announcements_of(
            scene, objects, (PartitionAvailable.MAX_OBJECTS, 1)
        )
        assert outcome is RepairOutcome.REGISTERED
        assert sink.batches == [
            (
                scene.envelope(scene.quantity_added(before), RUN_ID),
                *(scene.envelope(event, RUN_ID) for event in announced),
            )
        ]

    def test_publishes_the_same_chunk_ids_when_the_partition_is_registered_again(
        self,
    ) -> None:
        scene = Scene(CONTRACT)
        scene.create_table()
        put_numbered_objects(scene, PartitionAvailable.MAX_OBJECTS + 1)
        item = scene.item(ReconcileAction.REGISTER)
        sink = BatchSink()
        repair = scene.repair_publishing_to(sink)

        repair.apply(item, CORRELATION_ID)
        scene.lake.clock.advance(LATER)
        repair.apply(item, CORRELATION_ID)

        first, second = sink.batches
        assert [envelope.type for envelope in first] == [
            EventType.PARTITION_AVAILABLE,
            EventType.PARTITION_AVAILABLE,
        ]
        assert envelope_ids(second) == envelope_ids(first)
