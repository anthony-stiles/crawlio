from enum import Enum
from typing import NoReturn

MAX_GROUP_DEPTH = 32
MAX_REPETITION_COUNT = 1000
MAX_REPETITION_DIGITS = len(str(MAX_REPETITION_COUNT))
SURROGATE_CODE_POINTS = range(0xD800, 0xE000)
ESCAPABLE_CHARACTERS = frozenset("\\^$.|?*+()[]{}")
ESCAPABLE_CLASS_CHARACTERS = ESCAPABLE_CHARACTERS | {"-"}
CLASS_SHORTHANDS = frozenset("dDwWsS")
CONTROL_ESCAPES = {"t": 0x09, "n": 0x0A, "r": 0x0D}
HEX_ESCAPE_LENGTHS = {"x": 2, "u": 4}
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
DECIMAL_DIGITS = frozenset("0123456789")
QUANTIFIER_STARTS = frozenset("*+?{")
ZERO_WIDTH_CHARACTERS = frozenset("|^$")
WORD_BOUNDARY_LETTERS = frozenset("bB")
UNESCAPED_CLOSERS = frozenset("]}")
UNESCAPED_CLASS_CHARACTERS = frozenset("[^-")
SET_OPERATOR_CHARACTERS = frozenset("&|~")


class PortablePatternViolation(ValueError):
    def __init__(self, reason: str, position: int) -> None:
        super().__init__(reason, position)
        self.reason = reason
        self.position = position

    def __str__(self) -> str:
        return f"{self.reason} at position {self.position}"


class GroupKind(Enum):
    CAPTURING = "("
    NON_CAPTURING = "(?:"
    POSITIVE_LOOKAHEAD = "(?="
    NEGATIVE_LOOKAHEAD = "(?!"

    @property
    def is_lookahead(self) -> bool:
        return self in (GroupKind.POSITIVE_LOOKAHEAD, GroupKind.NEGATIVE_LOOKAHEAD)


GROUP_KINDS_BY_OPENER = {kind.value: kind for kind in GroupKind}


def printable(character: str) -> str:
    return ascii(character)[1:-1]


class PatternCursor:
    def __init__(self, text: str) -> None:
        self.text = text
        self.index = 0

    @property
    def is_at_end(self) -> bool:
        return self.index >= len(self.text)

    def peek(self, offset: int = 0) -> str:
        start = self.index + offset

        return self.text[start : start + 1]

    def peek_text(self, length: int) -> str:
        return self.text[self.index : self.index + length]

    def character_at(self, position: int) -> str:
        return self.text[position]

    def advance(self, count: int = 1) -> None:
        self.index += count

    def take(self, expected: str) -> bool:
        if self.peek() != expected:
            return False
        self.advance()

        return True

    def take_digits(self) -> str:
        start = self.index
        while self.peek() in DECIMAL_DIGITS:
            self.advance()

        return self.text[start : self.index]

    def take_literal(self) -> int:
        code_point = ord(self.peek())
        if code_point in SURROGATE_CODE_POINTS:
            raise PortablePatternViolation("lone surrogate", self.index)
        self.advance()

        return code_point

    def unterminated(self, closer: str) -> PortablePatternViolation:
        return PortablePatternViolation(f"missing {closer}", len(self.text))


class EscapeReader:
    def __init__(self, cursor: PatternCursor, escapable: frozenset[str]) -> None:
        self.cursor = cursor
        self.escapable = escapable

    def is_at_class_shorthand(self) -> bool:
        return self.cursor.peek() == "\\" and self.cursor.peek(1) in CLASS_SHORTHANDS

    def read(self) -> int:
        start = self.cursor.index
        self.cursor.advance()
        designator = self.cursor.peek()
        if not designator:
            raise PortablePatternViolation("trailing backslash", start)
        self.cursor.advance()
        if designator in CONTROL_ESCAPES:
            return CONTROL_ESCAPES[designator]
        if designator in HEX_ESCAPE_LENGTHS:
            return self.read_hex_escape(designator, start)
        if designator in self.escapable:
            return ord(designator)
        raise PortablePatternViolation(
            f"unsupported escape \\{printable(designator)}", start
        )

    def read_hex_escape(self, designator: str, start: int) -> int:
        length = HEX_ESCAPE_LENGTHS[designator]
        digits = self.cursor.peek_text(length)
        if len(digits) != length or not HEX_DIGITS.issuperset(digits):
            raise PortablePatternViolation(f"incomplete escape \\{designator}", start)
        self.cursor.advance(length)
        code_point = int(digits, 16)
        if code_point in SURROGATE_CODE_POINTS:
            raise PortablePatternViolation(
                f"surrogate escape \\{designator}{digits}", start
            )

        return code_point


class QuantifierReader:
    def __init__(self, cursor: PatternCursor) -> None:
        self.cursor = cursor

    def read_after_atom(self) -> None:
        if self.cursor.peek() not in QUANTIFIER_STARTS:
            return
        self.read_quantifier()
        self.cursor.take("?")
        self.reject_stacked_quantifier()

    def reject_without_atom(self) -> NoReturn:
        start = self.cursor.index
        self.read_quantifier()
        raise PortablePatternViolation("quantifier without an atom", start)

    def reject_stacked_quantifier(self) -> None:
        character = self.cursor.peek()
        if character == "+":
            raise PortablePatternViolation("possessive quantifier", self.cursor.index)
        if character in QUANTIFIER_STARTS:
            raise PortablePatternViolation("repeated quantifier", self.cursor.index)

    def read_quantifier(self) -> None:
        if self.cursor.peek() == "{":
            self.read_counted()
        else:
            self.cursor.advance()

    def read_counted(self) -> None:
        start = self.cursor.index
        self.cursor.advance()
        minimum = self.read_count(start)
        maximum: int | None = minimum
        if self.cursor.take(","):
            maximum = None if self.cursor.peek() == "}" else self.read_count(start)
        if not self.cursor.take("}"):
            raise PortablePatternViolation("unescaped {", start)
        if maximum is not None and maximum < minimum:
            raise PortablePatternViolation("repetition range out of order", start)

    def read_count(self, start: int) -> int:
        digits = self.cursor.take_digits()
        if not digits:
            raise PortablePatternViolation("unescaped {", start)
        if len(digits) > MAX_REPETITION_DIGITS:
            raise PortablePatternViolation(
                f"repetition count longer than {MAX_REPETITION_DIGITS} digits", start
            )
        count = int(digits)
        if count > MAX_REPETITION_COUNT:
            raise PortablePatternViolation(
                f"repetition count above {MAX_REPETITION_COUNT}", start
            )

        return count


class CharacterClassReader:
    def __init__(self, cursor: PatternCursor) -> None:
        self.cursor = cursor
        self.escapes = EscapeReader(cursor, ESCAPABLE_CLASS_CHARACTERS)

    def read(self) -> None:
        start = self.cursor.index
        self.cursor.advance()
        self.cursor.take("^")
        if self.cursor.peek() == "]":
            raise PortablePatternViolation("empty character class", start)
        while self.cursor.peek() != "]":
            self.read_item()
        self.cursor.advance()

    def read_item(self) -> None:
        if self.escapes.is_at_class_shorthand():
            self.cursor.advance(2)
            return
        start = self.cursor.index
        low = self.read_character()
        self.reject_doubled_set_operator(start)
        if self.cursor.peek() == "-":
            self.read_range(start, low)

    def read_range(self, start: int, low: int) -> None:
        hyphen = self.cursor.index
        self.cursor.advance()
        if self.cursor.peek() == "]" or self.escapes.is_at_class_shorthand():
            raise PortablePatternViolation("unescaped - in class", hyphen)
        high_start = self.cursor.index
        if self.read_character() < low:
            raise PortablePatternViolation("range out of order", start)
        self.reject_doubled_set_operator(high_start)

    def read_character(self) -> int:
        character = self.cursor.peek()
        if not character:
            raise self.cursor.unterminated("]")
        if character == "\\":
            return self.escapes.read()
        if character in UNESCAPED_CLASS_CHARACTERS:
            raise PortablePatternViolation(
                f"unescaped {character} in class", self.cursor.index
            )

        return self.cursor.take_literal()

    def reject_doubled_set_operator(self, character_start: int) -> None:
        character = self.cursor.character_at(character_start)
        if character in SET_OPERATOR_CHARACTERS and self.cursor.peek() == character:
            raise PortablePatternViolation(
                f"set operator {character}{character} in class", self.cursor.index
            )


class PatternScanner:
    def __init__(self, pattern: str) -> None:
        self.cursor = PatternCursor(pattern)
        self.escapes = EscapeReader(self.cursor, ESCAPABLE_CHARACTERS)
        self.quantifiers = QuantifierReader(self.cursor)
        self.classes = CharacterClassReader(self.cursor)
        self.open_groups: list[GroupKind] = []

    def scan(self) -> None:
        while not self.cursor.is_at_end:
            self.scan_term()
        if self.open_groups:
            raise self.cursor.unterminated(")")

    def scan_term(self) -> None:
        character = self.cursor.peek()
        if character == "(":
            self.open_group()
        elif character == ")":
            self.close_group()
        elif character in ZERO_WIDTH_CHARACTERS:
            self.cursor.advance()
        elif self.is_at_word_boundary():
            self.cursor.advance(2)
        elif character in QUANTIFIER_STARTS:
            self.quantifiers.reject_without_atom()
        else:
            self.scan_atom()

    def scan_atom(self) -> None:
        character = self.cursor.peek()
        if character == "[":
            self.classes.read()
        elif character == "\\":
            self.scan_escape()
        elif character in UNESCAPED_CLOSERS:
            raise PortablePatternViolation(f"unescaped {character}", self.cursor.index)
        elif character == ".":
            self.cursor.advance()
        else:
            self.cursor.take_literal()
        self.quantifiers.read_after_atom()

    def scan_escape(self) -> None:
        if self.escapes.is_at_class_shorthand():
            self.cursor.advance(2)
        else:
            self.escapes.read()

    def is_at_word_boundary(self) -> bool:
        return (
            self.cursor.peek() == "\\" and self.cursor.peek(1) in WORD_BOUNDARY_LETTERS
        )

    def open_group(self) -> None:
        kind = self.group_kind_here()
        if len(self.open_groups) == MAX_GROUP_DEPTH:
            raise PortablePatternViolation(
                f"group nesting deeper than {MAX_GROUP_DEPTH}", self.cursor.index
            )
        self.open_groups.append(kind)
        self.cursor.advance(len(kind.value))

    def group_kind_here(self) -> GroupKind:
        if self.cursor.peek(1) != "?":
            return GroupKind.CAPTURING
        kind = GROUP_KINDS_BY_OPENER.get(self.cursor.peek_text(3))
        if kind is None:
            raise PortablePatternViolation(
                f"unsupported group (?{printable(self.cursor.peek(2))}",
                self.cursor.index,
            )

        return kind

    def close_group(self) -> None:
        if not self.open_groups:
            raise PortablePatternViolation("unbalanced )", self.cursor.index)
        kind = self.open_groups.pop()
        self.cursor.advance()
        if not kind.is_lookahead:
            self.quantifiers.read_after_atom()


class PortablePatternGrammar:
    def check(self, pattern: str) -> None:
        PatternScanner(pattern).scan()
