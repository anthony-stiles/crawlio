from datetime import datetime
from typing import Protocol


class InvalidByteRange(ValueError):
    pass


class ObjectGenerationChanged(Exception):
    def __init__(self, key: str, expected_generation: str) -> None:
        super().__init__(f"object {key} no longer has generation {expected_generation}")
        self.key = key
        self.expected_generation = expected_generation


class ObjectRemoved(Exception):
    def __init__(self, key: str, expected_generation: str) -> None:
        super().__init__(f"object {key} generation {expected_generation} was removed")
        self.key = key
        self.expected_generation = expected_generation


class ByteSource(Protocol):
    @property
    def key(self) -> str: ...

    @property
    def size(self) -> int: ...

    @property
    def etag(self) -> str: ...

    @property
    def last_modified(self) -> datetime | None: ...

    def read_range(self, offset: int, length: int) -> bytes: ...
