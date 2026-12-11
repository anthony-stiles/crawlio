from collections.abc import Iterator
from typing import Protocol

from crawlio.domain.identity import ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.ports.byte_source import ByteSource


class ObjectStore(Protocol):
    def open(self, version: ObjectVersion) -> ByteSource: ...

    def head(
        self, version: ObjectVersion, with_checksum: bool = False
    ) -> ObjectVersion: ...

    def list_prefixes(self, location: S3Location) -> Iterator[S3Location]: ...

    def list_objects(self, location: S3Location) -> Iterator[ObjectVersion]: ...
