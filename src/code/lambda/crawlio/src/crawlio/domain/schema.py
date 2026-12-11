from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from crawlio.domain.hive_types import HiveType, HiveTypeParser

TYPE_PARSER = HiveTypeParser()


class SchemaError(ValueError):
    pass


def is_blank(text: str) -> bool:
    return not text.strip()


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    type: HiveType
    comment: str | None = None

    def __post_init__(self) -> None:
        if is_blank(self.name):
            raise SchemaError("column name must not be blank")
        if self.name != self.name.lower():
            object.__setattr__(self, "name", self.name.lower())

    @classmethod
    def of(cls, name: str, type_text: str, comment: str | None = None) -> Column:
        return cls(name.strip(), TYPE_PARSER.parse(type_text), comment)


@dataclass(frozen=True, slots=True)
class Schema:
    columns: tuple[Column, ...]

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for column in self.columns:
            if column.name in seen:
                raise SchemaError(f"duplicate column {column.name!r}")
            seen.add(column.name)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)

    def column(self, name: str) -> Column | None:
        lowered = name.lower()

        return next((column for column in self.columns if column.name == lowered), None)

    def with_columns(self, additions: Iterable[Column]) -> Schema:
        return Schema(self.columns + tuple(additions))

    def typed(self) -> Schema:
        return Schema(tuple(self.typed_columns()))

    def typed_columns(self) -> Iterator[Column]:
        for column in self.columns:
            projected = column.type.typed()
            if projected is not None:
                yield replace(column, type=projected)

    def canonical(self) -> str:
        return json.dumps(
            [[column.name, column.type.render()] for column in self.columns],
            separators=(",", ":"),
        )

    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical().encode()).hexdigest()
