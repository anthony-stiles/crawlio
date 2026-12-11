from dataclasses import dataclass
from typing import Protocol, Self

from crawlio.domain.counts import RecordCount
from crawlio.domain.hive_types import HiveType, HiveTypeError, HiveTypeParser
from crawlio.domain.schema import Schema
from crawlio.ports.byte_source import ByteSource

TYPE_PARSER = HiveTypeParser()


class InspectionError(Exception):
    pass


def require_hive_representable(column_name: str, hive_type: HiveType) -> None:
    if not parses_back_to_itself(hive_type):
        raise InspectionError(
            f"column {column_name!r} has a type Hive cannot represent: "
            f"{hive_type.render()}"
        )


def parses_back_to_itself(hive_type: HiveType) -> bool:
    try:
        return TYPE_PARSER.parse_evidence(hive_type.render()) == hive_type
    except HiveTypeError:
        return False


@dataclass(frozen=True, slots=True)
class InspectionResult:
    schema: Schema
    record_count: RecordCount

    @classmethod
    def empty(cls, record_count: RecordCount) -> Self:
        return cls(Schema(()), record_count)

    @property
    def is_empty(self) -> bool:
        return not self.schema.typed().columns


class FileInspector(Protocol):
    def inspect(self, source: ByteSource) -> InspectionResult: ...
