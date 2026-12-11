from dataclasses import dataclass

from crawlio.domain.identity import ObjectKey

from ..runtime_fixtures import (
    BOOTSTRAP_EVOLUTION,
    INVENTORY,
    config_document,
    optional_integrity,
    table_entry,
)
from .e2e_notifications import S3Write
from .e2e_world import CrawlioWorld

ETAG_PREFIX = "e:"
SHA256_PREFIX = "s:sha256:"
VERSION_PREFIX = "v:"


@dataclass(frozen=True, slots=True)
class Flavour:
    label: str
    generation_prefix: str
    integrity: str | None = None
    versioned: bool = False

    def __str__(self) -> str:
        return self.label

    @property
    def is_checksummed(self) -> bool:
        return self.integrity is not None

    def world(self) -> CrawlioWorld:
        entry = table_entry(INVENTORY, **optional_integrity(self.integrity))
        document = config_document(tables=[entry], evolution=BOOTSTRAP_EVOLUTION)

        return CrawlioWorld.memory(document, versioned=self.versioned)

    def put(self, world: CrawlioWorld, key: ObjectKey, body: bytes) -> S3Write:
        return world.put(key, body, checksum_sha256=self.is_checksummed)


ETAG = Flavour("etag", ETAG_PREFIX)
SHA256 = Flavour("sha256", SHA256_PREFIX, integrity="sha256")
VERSIONED = Flavour("versioned", VERSION_PREFIX, versioned=True)
REPEATABLE_FLAVOURS = (ETAG, SHA256)
