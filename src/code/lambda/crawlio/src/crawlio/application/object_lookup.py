from crawlio.config.registry import LocatedObject
from crawlio.domain.identity import ObjectKey, ObjectVersion
from crawlio.domain.layout import S3Location
from crawlio.ports.object_store import ObjectStore


class ObjectLookup:
    def __init__(self, objects: ObjectStore) -> None:
        self._objects = objects

    def find(self, key: ObjectKey, located: LocatedObject) -> ObjectVersion | None:
        directory = S3Location(
            key.bucket, located.contract.location.key_for(located.partition.directory)
        )

        return next(
            (
                found
                for found in self._objects.list_objects(directory)
                if found.key == key
            ),
            None,
        )
