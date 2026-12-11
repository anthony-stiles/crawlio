from typing import Protocol


class ArchivedObjectNotFound(Exception):
    def __init__(self, uri: str) -> None:
        super().__init__(f"nothing is archived at {uri}")
        self.uri = uri


class ArchiveUnavailable(Exception):
    def __init__(self, uri: str) -> None:
        super().__init__(f"the archive holding {uri} does not exist")
        self.uri = uri


class Archive(Protocol):
    def put(self, name: str, payload: bytes) -> str: ...

    def get(self, uri: str) -> bytes: ...
