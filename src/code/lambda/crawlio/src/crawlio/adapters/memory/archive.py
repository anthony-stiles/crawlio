from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.ports.archive import ArchivedObjectNotFound


class InMemoryArchive:
    def __init__(self, location: S3Location) -> None:
        self._location = location
        self._payloads: dict[str, bytes] = {}

    def put(self, name: str, payload: bytes) -> str:
        uri = self._uri_of(name)
        self._payloads[uri] = payload

        return uri

    def get(self, uri: str) -> bytes:
        payload = self._payloads.get(uri)
        if payload is None:
            raise ArchivedObjectNotFound(uri)

        return payload

    def _uri_of(self, name: str) -> str:
        return ObjectKey(self._location.bucket, self._location.key_for(name)).uri
