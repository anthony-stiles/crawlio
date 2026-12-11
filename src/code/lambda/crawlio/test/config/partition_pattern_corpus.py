import json
from dataclasses import dataclass

CORPUS_VERSION = 1
MAXIMUM_GROUP_DEPTH = 32
METACHARACTERS = "\\^$.|?*+()[]{}"
GROUP_OPENERS = ("(", "(?:", "(?=", "(?!")
QUANTIFIERS = (
    "*",
    "+",
    "?",
    "{3}",
    "{0}",
    "{1000}",
    "{0001}",
    "{2,}",
    "{0,}",
    "{2,5}",
    "{0,1000}",
    "{1000,1000}",
)
QUANTIFIER_FORMS = QUANTIFIERS + tuple(f"{quantifier}?" for quantifier in QUANTIFIERS)
ASSERTIONS = ("^", "$", r"\b", r"\B", "(?=a)", "(?!a)", "(?=)")
UNSUPPORTED_ESCAPE_LETTERS = "acefghijklmopqvyz" + "ACEFGHIJKLMNOPQRTUVXYZ"
UNSUPPORTED_ESCAPE_PUNCTUATION = ("/", "!", "#", "é", "😀")
BASES_OF_MUTATION = (
    "é",
    r"\d{4}",
    "[a-z]+",
    "^a$",
)
BASES_ENDING_IN_QUANTIFIER = (
    r"\d{4}",
    r"\w+",
    "[^/]+",
    r"(?:19|20)\d{2}",
    r"\s*",
)


@dataclass(frozen=True, slots=True)
class CorpusEntry:
    pattern: str
    accepted: bool
    origin: str

    def as_json(self) -> dict[str, str | bool]:
        return {
            "pattern": self.pattern,
            "accepted": self.accepted,
            "origin": self.origin,
        }


class PartitionPatternCorpus:
    def entries(self) -> tuple[CorpusEntry, ...]:
        accepted = tuple(
            CorpusEntry(pattern, True, f"grammar:{kind}")
            for kind, patterns in self._grammar_kinds().items()
            for pattern in patterns
        )
        rejected = tuple(
            CorpusEntry(pattern, False, f"mutation:{kind}")
            for kind, patterns in self._mutation_kinds().items()
            for pattern in patterns
        )

        return accepted + rejected

    def render(self) -> str:
        document = {
            "version": CORPUS_VERSION,
            "patterns": [entry.as_json() for entry in self.entries()],
        }

        return json.dumps(document, indent=2, ensure_ascii=True) + "\n"

    @staticmethod
    def _nested(opener: str, depth: int, body: str = "a") -> str:
        return opener * depth + body + ")" * depth

    @staticmethod
    def _mixed_nesting(depth: int, body: str = "a") -> str:
        openers = "".join(
            GROUP_OPENERS[level % len(GROUP_OPENERS)] for level in range(depth)
        )

        return openers + body + ")" * depth

    def _grammar_kinds(self) -> dict[str, tuple[str, ...]]:
        return {
            "literal": (
                "a",
                "Z",
                "_",
                " ",
                "-",
                "~",
                "é",
                "日",
                "\u00a0",
                "\u2028",
                "\ufeff",
                "😀",
                "\U0001f4a9",
                "\U00010000",
                "\U0010ffff",
                "\ud7ff",
                "\ue000",
                "\uffff",
                "\x00",
                "\x1f",
                "\x7f",
                "\t",
                "\n",
                "\r",
            ),
            "literal-sequence": (
                "abc",
                "2024",
                "a-b",
                "é日😀",
                "a=b",
            ),
            "dot": (".", "..", "a.b", ".a."),
            "escape-class": (r"\d", r"\D", r"\w", r"\W", r"\s", r"\S"),
            "escape-control": (r"\t", r"\n", r"\r"),
            "escape-hex": (
                r"\x00",
                r"\x41",
                r"\xff",
                r"\xAB",
                r"\xaB",
            ),
            "escape-unicode": (
                r"\u0000",
                r"\u0041",
                r"\u00E9",
                r"\ud7ff",
                r"\ue000",
                r"\uffff",
                r"\uAbCd",
            ),
            "escape-metacharacter": tuple(
                "\\" + metacharacter for metacharacter in METACHARACTERS
            ),
            "escape-sequence": (
                r"\d\D\w\W\s\S",
                r"\t\n\r",
                r"\x41\u00e9",
                r"\\\^\$\.\|\?\*\+\(\)\[\]\{\}",
                r"\\d",
            ),
            "class-literal": (
                "[a]",
                "[abc123]",
                "[é]",
                "[😀]",
                "[&]",
                "[|]",
                "[~]",
                "[.]",
                "[$]",
                "[?]",
                "[(]",
                "[{]",
                "[}]",
                "[ ]",
                "[a&b]",
                "[a|b]",
                "[a~b]",
                "[&|~]",
                "[&a&]",
            ),
            "class-negated": (
                "[^a]",
                "[^ab]",
                "[^/]",
                "[^😀]",
                "[^.]",
                "[^&]",
                "[^{]",
            ),
            "class-range": (
                "[a-z]",
                "[A-Z]",
                "[0-9]",
                "[a-a]",
                "[a-zA-Z0-9_]",
                "[é-ü]",
                "[😀-😿]",
                r"[\x41-\x5a]",
                r"[\u0000-\uffff]",
                r"[\ud7ff-\ue000]",
                r"[A-Za-z0-9_\-]",
            ),
            "class-escape": (
                r"[\d]",
                r"[\D]",
                r"[\w]",
                r"[\W]",
                r"[\s]",
                r"[\S]",
                r"[\d\w\s\D\W\S]",
                r"[a\d]",
                r"[\da]",
                r"[^a-z\d]",
                r"[\d\-a]",
            ),
            "class-control-escape": (
                r"[\t]",
                r"[\n]",
                r"[\t\n\r]",
                r"[\x41]",
                r"[a\x41\u00e9]",
                r"[\t-\r]",
                r"[^\x00-\x1f]",
            ),
            "class-escaped-metacharacter": (
                *("[\\" + metacharacter + "]" for metacharacter in METACHARACTERS),
                r"[\-]",
            ),
            "class-escaped-range-endpoint": (
                r"[\(-\)]",
                r"[\^-a]",
                r"[\]-a]",
                r"[\[-\]]",
                r"[\\-a]",
                r"[\--a]",
                r"[\{-\}]",
            ),
            "class-mixed": (
                r"[a\^]",
                r"[\]\[\^\-]",
                r"[^\]]",
                r"[a\\]",
                r"[^a\-z]",
                r"[a-z\d_]",
                r"[a-c\-x-z]",
                r"[\-a-c]",
                r"[a-c\-]",
                r"[a\|\|b]",
                r"[\||]",
                r"[|\|]",
            ),
            "quantifier": tuple("a" + form for form in QUANTIFIER_FORMS)
            + tuple("(?:ab)" + quantifier for quantifier in QUANTIFIERS),
            "quantifier-bound": (
                "a{0000}",
                "a{0,0}",
                "a{1,1}",
                "a{0003,0005}",
                "a{1000,}",
                "a{1000,}?",
                "a{0000,1000}",
                "a{0,0001}",
            ),
            "quantifier-atom": tuple(
                atom + "*"
                for atom in (
                    "é",
                    "😀",
                    r"\x41",
                    r"\u00e9",
                    r"\.",
                    "(a)",
                    "()",
                    "[^a]",
                )
            ),
            "quantifier-sequence": (
                "a*b+c?",
                r"\d+\.\d+",
                "a{2}b{3,}c{1,4}?",
                "(a|b)*c",
                "(?:a*)*",
                "(?:)*",
                "(?:)+",
                "()+?",
                "(a|)*",
            ),
            "group": (
                "(a)",
                "(?:a)",
                "(?=a)",
                "(?!a)",
                "()",
                "(?:)",
                "(?=)",
                "(?!)",
                "(a|b)",
                "(?:a|b)",
                "(a|)",
                "(|a)",
                "(?:|a)",
                "(?:(a))",
                "(?=(?!a))",
                "(a)(b)",
                r"(?:19|20)\d{2}",
            ),
            "alternation": (
                "a|b",
                "a|",
                "|a",
                "|",
                "||",
                "a||b",
                "a|b|c",
                "ab|cd",
                "us|eu",
                r"\d+|\w+",
                "^a|b$",
                "é|日|😀",
            ),
            "assertion": (
                "^",
                "$",
                r"\b",
                r"\B",
                "^$",
                "^a$",
                r"\ba\b",
                "^^",
                r"\b\B",
                "(?=a)b",
                "(?!a)b",
                "a(?=b)",
                r"^(?!tmp)[a-z]+$",
                r"(?=\d)\w{1,8}",
                r"\bx\B",
                "(?=a)(?!b)",
            ),
            "sequence": (
                r"\d{4}-\d{2}-\d{2}",
                "[a-z]+[0-9]*",
                r"^[A-Za-z0-9_\-]+$",
                r"\d+/\d+",
                r"foo\b.*",
                r"a\sb",
                r"\d{1,2}",
                r"\d{8}",
                "[^/]+",
                r"(?:[a-z]+-)*[a-z]+",
                r"v\d+(?:\.\d+)*",
            ),
            "nesting": (
                *(
                    self._nested(opener, depth)
                    for opener in GROUP_OPENERS
                    for depth in (8, MAXIMUM_GROUP_DEPTH)
                ),
                self._mixed_nesting(5),
                self._mixed_nesting(31),
                self._mixed_nesting(MAXIMUM_GROUP_DEPTH),
                "(a)" * 40,
                "(?:a)" * 100,
                self._nested("(", 31, "(a)(b)"),
                self._nested("(?:", 31, "(?=a)(?!b)"),
                self._nested("(", 16) + self._nested("(", 16, "b"),
                self._nested("(", MAXIMUM_GROUP_DEPTH, "a|b"),
                self._nested("(?:", MAXIMUM_GROUP_DEPTH, ""),
                "(?:" * MAXIMUM_GROUP_DEPTH + "a" + ")*" * MAXIMUM_GROUP_DEPTH,
            ),
            "combination": (
                r"^(?:19|20)\d{2}$",
                r"[a-z]+(?:-[a-z]+)*",
                r"(?:[a-z]+|\d+)(?:_[a-z\d]+)*",
                r"^(?:(?:a|b)(?:c|d))+$",
                r"(?!tmp)[^/]+",
                r"(?:\d{1,3}\.){3}\d{1,3}",
                r"\bfoo\b|\bbar\b",
                "x*(?:y|)z?",
            ),
        }

    def _mutation_kinds(self) -> dict[str, tuple[str, ...]]:
        return {
            "quantified-assertion": (
                *(
                    assertion + quantifier
                    for assertion in ASSERTIONS
                    for quantifier in ("*", "?", "{2}")
                ),
                "(?=a)*a",
                "^*a",
            ),
            "dangling-quantifier": tuple(
                context.format(quantifier)
                for context in (
                    "{}",
                    "a|{}",
                    "({})",
                    "(?:{})",
                    "(?={})",
                    "(?!{})",
                )
                for quantifier in ("*", "+", "{2}")
            ),
            "possessive-quantifier": tuple(f"a{form}+" for form in QUANTIFIER_FORMS)
            + tuple(
                f"{atom}{quantifier}+"
                for atom in (r"\d", "(?:ab)")
                for quantifier in ("*", "?")
            ),
            "double-quantifier": tuple(
                f"a{first}{second}"
                for first in ("*", "+", "?", "{2}")
                for second in ("*", "{2}")
            )
            + tuple(
                f"a{first}?{second}"
                for first in ("*", "+", "?", "{2}")
                for second in ("?", "{2}")
            ),
            "lone-brace": (
                "{",
                "a{",
                "a{x}",
                "a{1,2",
                "{3}",
                "a{,3}",
                "a{1,2,3}",
                "a{ 1}",
                "a{1.5}",
                "a{\u0663}",
                "}",
                "}a",
                "a}",
                "a{1}}",
                "a{{1}}",
            ),
            "lone-bracket": (
                "]",
                "a]",
                "]a",
                "a]]",
                "(])",
                "[a]]",
                "a|]",
                r"\d]",
            ),
            "repetition-bound": (
                "a{1001}",
                "a{1001,}",
                "a{0,1001}",
                "a{2000}",
                "a{10000}",
                "a{99999999999}",
                "a{01000}",
                "a{00001}",
                "a{2,1}",
                "a{1000,999}",
                "a{1,0}",
                "a{0001,0000}",
                "a{1,99999999999}",
                r"\d{1001}",
                "(?:a){1001}",
                "a{1001}?",
            ),
            "unterminated-class": (
                "[",
                "[a",
                "[a-",
                "[^",
                "[a-z",
                r"[\d",
                r"[a\]",
                "[\\",
                "([a)",
            ),
            "unterminated-group": (
                "(",
                "(a",
                "(?:a",
                "(?=a",
                "(?!a",
                "((a)",
                "(a|b",
                "(?:",
                "(?=",
                "(?!",
            ),
            "unbalanced-close": (
                ")",
                "a)",
                "(a))",
                ")a",
                "a)b",
                "(a)|b)",
                "())",
                "(?:a))",
                "(?=a))",
                ")(",
            ),
            "empty-class": (
                "[]",
                "[^]",
                "[]a",
                "a[]",
                "[]*",
                "[^]+",
                "([])",
                "[]|a",
                "[]a]",
                "[^]a]",
            ),
            "range-order": (
                "[z-a]",
                "[9-0]",
                "[Z-A]",
                r"[\x7a-\x61]",
                r"[\u0078-\u0061]",
                "[ü-é]",
                "[😿-😀]",
                "[^z-a]",
                "[a-zz-a]",
                r"[\uffff-\u0000]",
                r"[\--\+]",
                r"[\]-\[]",
            ),
            "class-hyphen": (
                "[a-]",
                "[-a]",
                "[-]",
                r"[\w-]",
                r"[\d-]",
                "[a-b-c]",
                "[a--b]",
                "[--a]",
                "[a-z-]",
                "[^-a]",
                "[^a-]",
                "[+--]",
                r"[-\x41]",
                "[a-z-9]",
            ),
            "class-caret": (
                "[a^]",
                "[^^]",
                "[a^b]",
                "[^a^]",
                r"[\d^]",
                "[a-z^]",
                "[a^-z]",
                "[+-^]",
                r"[\^^]",
                "[é^]",
            ),
            "class-bracket": (
                "[[]",
                "[a[]",
                "[[a]]",
                "[[:alpha:]]",
                "[^[]",
                r"[\d[]",
                "[[a-z]",
                "[a-[]",
                "[a-z&&[^aeiou]]",
            ),
            "class-set-operator": (
                "[a&&b]",
                "[a||b]",
                "[a~~b]",
                "[&&]",
                "[||]",
                "[~~]",
                "[a&&]",
                "[^&&a]",
                "[&&&]",
                r"[\d&&\w]",
                "[!-&&]",
                "[&&-z]",
            ),
            "class-escape": (
                r"[\d-z]",
                r"[a-\d]",
                r"[\w-\w]",
                r"[\s-a]",
                r"[\D-\W]",
                r"[\x41-\d]",
                r"[^\d-z]",
                r"[\b]",
                r"[\B]",
                r"[a\b]",
            ),
            "escaped-hyphen-outside-class": (
                r"a\-b",
                r"\-",
                r"\-\-",
                r"(\-)",
                r"[a]\-",
                r"a|\-",
                r"a\-*",
            ),
            "unsupported-escape": tuple(
                "\\" + letter for letter in UNSUPPORTED_ESCAPE_LETTERS
            )
            + tuple("\\" + digit for digit in "0123456789")
            + tuple("\\" + other for other in UNSUPPORTED_ESCAPE_PUNCTUATION)
            + ("\\", "a\\"),
            "unsupported-class-escape": (
                *(
                    "[\\" + escaped + "]"
                    for escaped in ("A", "Z", "0", "p", "/", "é", "&")
                ),
                r"[\&&]",
            ),
            "malformed-hex-escape": (
                r"\x",
                r"\x4",
                r"\x4g",
                r"\xg1",
                r"\x{41}",
                r"\u",
                r"\u0",
                r"\u004g",
                r"\u{41}",
                r"\u{1F600}",
                r"\uzzzz",
                r"[\x4]",
                r"[\u00]",
            ),
            "surrogate-escape": (
                r"\ud800",
                r"\udbff",
                r"\udc00",
                r"\uDFFF",
                r"\ud83d\ude00",
                r"[\ud800]",
                r"[\uD83D\uDE00-\uD83D\uDE4F]",
                r"[\ud800-\udfff]",
                r"a\ud800",
            ),
            "lone-surrogate-literal": (
                "\ud800",
                "\udbff",
                "\udc00",
                "\udfff",
                "a\ud800",
                "\ud800a",
                "abc\ud800",
                "\udc00\ud800",
                "[\ud800]",
                "[a-\udfff]",
            ),
            "group-opener": (
                "(?i)a",
                "(?i)",
                "(?u)sku",
                "(?iu)sku",
                "(?L)sku",
                "(?i-s:a)",
                "(?i:a)",
                r"(?a:\d)",
                "(?x: a )",
                "(?P<y>a)",
                r"(?P<y>\d+)",
                "(?<y>a)",
                r"(?<y>\d+)",
                "(?P=y)",
                "(?<=a)b",
                "(?<!a)b",
                "(?<=a|bc)d",
                "(?>a)",
                "(?>a|b)",
                "(?#c)a",
                "(?#)",
                "(?(1)a|b)",
                "(?|a|b)",
                "(?",
                "(??a)",
                "x(?i)",
                "a(?i)b",
                "(?<y",
            ),
            "backreference": (
                r"(a)\1",
                r"(a)\2",
                r"(a)\10",
                r"\k<y>",
                r"(?P<y>a)(?P=y)",
                r"\g<1>",
                r"\k{y}",
                r"(\w)\1+",
            ),
            "property-escape": (
                r"\p{L}",
                r"\P{L}",
                r"\pL",
                r"\p{Script=Greek}",
                r"\N{LATIN SMALL LETTER A}",
                r"\Qa.b\E",
                r"\cA",
                r"[\p{L}]",
            ),
            "input-anchor-escape": (
                r"\Aa",
                r"a\Z",
                r"a\z",
                r"^\Aa",
                r"\Aa\Z",
                r"(\A)",
            ),
            "group-nesting": (
                *(
                    self._nested(opener, MAXIMUM_GROUP_DEPTH + 1)
                    for opener in GROUP_OPENERS
                ),
                self._mixed_nesting(MAXIMUM_GROUP_DEPTH + 1),
                self._mixed_nesting(MAXIMUM_GROUP_DEPTH + 2),
                self._nested("(", 64),
                self._nested("(", MAXIMUM_GROUP_DEPTH, "(a)(b)"),
                self._nested("(", MAXIMUM_GROUP_DEPTH - 1, "(a(b))"),
                self._nested("(?=", MAXIMUM_GROUP_DEPTH + 1, "a|b"),
            ),
            "append-close-parenthesis": tuple(base + ")" for base in BASES_OF_MUTATION),
            "prepend-open-parenthesis": tuple("(" + base for base in BASES_OF_MUTATION),
            "prepend-quantifier": tuple("*" + base for base in BASES_OF_MUTATION),
            "append-close-bracket": tuple(base + "]" for base in BASES_OF_MUTATION),
            "append-open-brace": tuple(base + "{" for base in BASES_OF_MUTATION),
            "append-close-brace": tuple(base + "}" for base in BASES_OF_MUTATION),
            "append-backslash": tuple(base + "\\" for base in BASES_OF_MUTATION),
            "append-group-flag": tuple(base + "(?i)" for base in BASES_OF_MUTATION),
            "append-lone-surrogate": tuple(
                base + "\ud800" for base in BASES_OF_MUTATION
            ),
            "append-possessive-quantifier": tuple(
                base + "+" for base in BASES_ENDING_IN_QUANTIFIER
            ),
        }
