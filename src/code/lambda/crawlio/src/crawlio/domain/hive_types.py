from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

PRIMITIVE_NAMES = frozenset(
    {
        "boolean",
        "tinyint",
        "smallint",
        "int",
        "bigint",
        "float",
        "double",
        "string",
        "binary",
        "date",
        "timestamp",
    }
)
PRIMITIVE_ALIASES = {
    "integer": "int",
    "long": "bigint",
    "short": "smallint",
    "byte": "tinyint",
    "real": "float",
}
MAX_DECIMAL_PRECISION = 38
MAX_TYPE_NESTING = 100


class HiveTypeError(ValueError):
    pass


class HiveType(ABC):
    __slots__ = ()

    @abstractmethod
    def render(self) -> str: ...

    @abstractmethod
    def typed(self) -> HiveType | None: ...

    @property
    @abstractmethod
    def contains_bottom(self) -> bool: ...


class ScalarType(HiveType):
    __slots__ = ()

    def typed(self) -> HiveType | None:
        return self

    @property
    def contains_bottom(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class NullType(HiveType):
    def render(self) -> str:
        return "void"

    def typed(self) -> HiveType | None:
        return None

    @property
    def contains_bottom(self) -> bool:
        return True


NULL_TYPE = NullType()


@dataclass(frozen=True, slots=True)
class PrimitiveType(ScalarType):
    name: str

    def __post_init__(self) -> None:
        if self.name not in PRIMITIVE_NAMES:
            raise HiveTypeError(f"unknown primitive type {self.name!r}")

    def render(self) -> str:
        return self.name


@dataclass(frozen=True, slots=True)
class DecimalType(ScalarType):
    precision: int
    scale: int

    def __post_init__(self) -> None:
        if (
            not 1 <= self.precision <= MAX_DECIMAL_PRECISION
            or not 0 <= self.scale <= self.precision
        ):
            raise HiveTypeError(f"invalid decimal({self.precision},{self.scale})")

    def render(self) -> str:
        return f"decimal({self.precision},{self.scale})"


@dataclass(frozen=True, slots=True)
class CharType(ScalarType):
    kind: Literal["char", "varchar"]
    length: int

    def __post_init__(self) -> None:
        if self.length < 1:
            raise HiveTypeError(f"invalid {self.kind}({self.length})")

    def render(self) -> str:
        return f"{self.kind}({self.length})"


@dataclass(frozen=True, slots=True)
class ArrayType(HiveType):
    element: HiveType

    def render(self) -> str:
        return f"array<{self.element.render()}>"

    def typed(self) -> HiveType | None:
        element = self.element.typed()
        if element is None:
            return None

        return ArrayType(element)

    @property
    def contains_bottom(self) -> bool:
        return self.element.contains_bottom


@dataclass(frozen=True, slots=True)
class MapType(HiveType):
    key: HiveType
    value: HiveType

    def render(self) -> str:
        return f"map<{self.key.render()},{self.value.render()}>"

    def typed(self) -> HiveType | None:
        key = self.key.typed()
        value = self.value.typed()
        if key is None or value is None:
            return None

        return MapType(key, value)

    @property
    def contains_bottom(self) -> bool:
        return self.key.contains_bottom or self.value.contains_bottom


@dataclass(frozen=True, slots=True)
class StructField:
    name: str
    type: HiveType

    def typed(self) -> StructField | None:
        projected = self.type.typed()
        if projected is None:
            return None

        return StructField(self.name, projected)


def colliding_lowered_names(fields: tuple[StructField, ...]) -> list[str]:
    occurrences = Counter(field.name.lower() for field in fields)

    return sorted(name for name, count in occurrences.items() if count > 1)


@dataclass(frozen=True, slots=True)
class StructType(HiveType):
    fields: tuple[StructField, ...]

    def __post_init__(self) -> None:
        if not self.fields:
            raise HiveTypeError("struct must have at least one field")
        duplicates = colliding_lowered_names(self.fields)
        if duplicates:
            raise HiveTypeError(f"duplicate struct fields ignoring case: {duplicates}")

    def render(self) -> str:
        return (
            "struct<"
            + ",".join(f"{field.name}:{field.type.render()}" for field in self.fields)
            + ">"
        )

    def typed(self) -> HiveType | None:
        projected = tuple(
            typed_field
            for typed_field in (field.typed() for field in self.fields)
            if typed_field is not None
        )
        if not projected:
            return None

        return StructType(projected)

    @property
    def contains_bottom(self) -> bool:
        return any(field.type.contains_bottom for field in self.fields)

    def field(self, name: str) -> StructField | None:
        lowered = name.lower()

        return next(
            (field for field in self.fields if field.name.lower() == lowered), None
        )


ASCII_WHITESPACE = " \t\n\r\f\v"
TOKEN_PATTERN = re.compile(
    rf"[{ASCII_WHITESPACE}]*(?:([A-Za-z_][A-Za-z0-9_$]*)|([0-9]+)|([<>(),:]))"
)


@dataclass(frozen=True, slots=True)
class Token:
    text: str
    kind: Literal["word", "number", "symbol"]


class TokenStream:
    def __init__(self, text: str) -> None:
        self.tokens = self.tokenize(text)
        self.upcoming = next(self.tokens, None)

    @staticmethod
    def tokenize(text: str) -> Iterator[Token]:
        position = 0
        stripped_end = len(text.rstrip(ASCII_WHITESPACE))
        while position < stripped_end:
            match = TOKEN_PATTERN.match(text, position)
            if match is None or match.end() == position:
                raise HiveTypeError(f"unexpected character at {position} in {text!r}")
            word, number, symbol = match.groups()
            if word is not None:
                yield Token(word, "word")
            elif number is not None:
                yield Token(number, "number")
            else:
                yield Token(symbol, "symbol")
            position = match.end()

    def peek(self) -> Token | None:
        return self.upcoming

    def next(self) -> Token:
        token = self.upcoming
        if token is None:
            raise HiveTypeError("unexpected end of type")
        self.upcoming = next(self.tokens, None)

        return token

    def expect_symbol(self, symbol: str) -> None:
        token = self.next()
        if token.text != symbol:
            raise HiveTypeError(f"expected {symbol!r} but found {token.text!r}")

    def accept_symbol(self, symbol: str) -> bool:
        token = self.peek()
        if token is not None and token.text == symbol:
            self.next()

            return True

        return False

    def expect_number(self) -> int:
        token = self.next()
        if token.kind != "number":
            raise HiveTypeError(f"expected a number but found {token.text!r}")
        try:
            return int(token.text)
        except ValueError as error:
            raise HiveTypeError(
                f"number is too long: {len(token.text)} digits"
            ) from error

    def exhausted(self) -> bool:
        return self.upcoming is None


class HiveTypeParser:
    def parse(self, text: str) -> HiveType:
        stream = TokenStream(text)
        parsed = self.parse_type(stream, 0)
        if not stream.exhausted():
            raise HiveTypeError(f"trailing input in {text!r}")

        return parsed

    def parse_evidence(self, text: str) -> HiveType:
        return _EvidenceTypeParser().parse(text)

    @staticmethod
    def deepen(nesting: int) -> int:
        if nesting >= MAX_TYPE_NESTING:
            raise HiveTypeError(f"type nesting exceeds {MAX_TYPE_NESTING} levels")

        return nesting + 1

    def parse_type(self, stream: TokenStream, nesting: int) -> HiveType:
        token = stream.next()
        if token.kind != "word":
            raise HiveTypeError(f"expected a type name but found {token.text!r}")
        name = token.text.lower()
        name = PRIMITIVE_ALIASES.get(name, name)
        if name in PRIMITIVE_NAMES:
            return PrimitiveType(name)
        if name == "decimal":
            return self.parse_decimal(stream)
        if name in ("char", "varchar"):
            return self.parse_char(stream, "char" if name == "char" else "varchar")
        if name == "array":
            return self.parse_array(stream, self.deepen(nesting))
        if name == "map":
            return self.parse_map(stream, self.deepen(nesting))
        if name == "struct":
            return self.parse_struct(stream, self.deepen(nesting))
        if name == "void":
            return self.parse_bottom(token)
        raise HiveTypeError(f"unknown type {token.text!r}")

    def parse_bottom(self, token: Token) -> HiveType:
        raise HiveTypeError(f"unknown type {token.text!r}")

    def parse_decimal(self, stream: TokenStream) -> HiveType:
        if not stream.accept_symbol("("):
            return DecimalType(10, 0)
        precision = stream.expect_number()
        scale = stream.expect_number() if stream.accept_symbol(",") else 0
        stream.expect_symbol(")")

        return DecimalType(precision, scale)

    def parse_char(
        self, stream: TokenStream, kind: Literal["char", "varchar"]
    ) -> HiveType:
        stream.expect_symbol("(")
        length = stream.expect_number()
        stream.expect_symbol(")")

        return CharType(kind, length)

    def parse_array(self, stream: TokenStream, nesting: int) -> HiveType:
        stream.expect_symbol("<")
        element = self.parse_type(stream, nesting)
        stream.expect_symbol(">")

        return ArrayType(element)

    def parse_map(self, stream: TokenStream, nesting: int) -> HiveType:
        stream.expect_symbol("<")
        key = self.parse_type(stream, nesting)
        stream.expect_symbol(",")
        value = self.parse_type(stream, nesting)
        stream.expect_symbol(">")

        return MapType(key, value)

    def parse_struct(self, stream: TokenStream, nesting: int) -> HiveType:
        stream.expect_symbol("<")
        fields: list[StructField] = []
        while True:
            name = stream.next()
            if name.kind == "symbol":
                raise HiveTypeError(f"expected a field name but found {name.text!r}")
            stream.expect_symbol(":")
            fields.append(StructField(name.text, self.parse_type(stream, nesting)))
            if stream.accept_symbol(">"):
                return StructType(tuple(fields))
            stream.expect_symbol(",")


class _EvidenceTypeParser(HiveTypeParser):
    def parse_bottom(self, token: Token) -> HiveType:
        return NULL_TYPE
