from dataclasses import replace

from crawlio.domain.identity import ObjectKey
from crawlio.domain.state import Receipt

from .e2e_world import CrawlioWorld


def without_completion_time(receipt: Receipt) -> Receipt:
    return replace(receipt, completed_at=None)


def only_receipt(world: CrawlioWorld, key: ObjectKey) -> Receipt:
    receipts = world.receipts_for(key).final
    assert len(receipts) == 1, (
        f"expected one final receipt for {key.uri}, got {len(receipts)}"
    )

    return receipts[0]


def receipt_of_generation(
    world: CrawlioWorld, key: ObjectKey, generation: str
) -> Receipt:
    matching = [
        receipt
        for receipt in world.receipts_for(key).final
        if receipt.version.generation == generation
    ]
    assert len(matching) == 1, (
        f"expected one final receipt for {key.uri} {generation}, got {len(matching)}"
    )

    return matching[0]
