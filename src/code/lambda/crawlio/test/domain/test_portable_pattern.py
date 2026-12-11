import re
import string
import warnings
from operator import add
from time import perf_counter
from typing import Literal

import pytest
from crawlio.domain.portable_pattern import (
    MAX_GROUP_DEPTH,
    MAX_REPETITION_COUNT,
    PortablePatternGrammar,
    PortablePatternViolation,
)
from hypothesis import given, settings
from hypothesis import strategies as st

MAX_CAPTURING_GROUPS = 1000
R10_DEFERRED = pytest.mark.xfail(
    strict=True,
    reason="todo c-r10-impl: the grammar does not yet cap capturing groups at 1000",
)
R3_POSITION_DEFERRED = pytest.mark.xfail(
    strict=True,
    reason="todo c-r3-position: position when a backwards range ends in a doubled "
    "class operator is unsettled",
)

METACHARACTERS = "\\^$.|?*+()[]{}"
LISTED_ESCAPE_LETTERS = "dDwWsStnrbBxu"
FIRST_SURROGATE = 0xD800
LAST_SURROGATE = 0xDFFF
LINEAR_TIME_BUDGET_SECONDS = 2.0
DEEP_LEVELS = 100_000
ARBITRARY_ALPHABET = "ab01\\^$.|?*+()[]{}-&~:=!<>,dwsDWSxu\n"
CLASS_ESCAPES = (r"\d", r"\D", r"\w", r"\W", r"\s", r"\S")
CONTROL_ESCAPES = (r"\t", r"\n", r"\r")
UNLISTED_ESCAPE_LETTERS = tuple(
    character
    for character in string.ascii_letters + string.digits
    if character not in LISTED_ESCAPE_LETTERS
)
UNLISTED_ESCAPE_PUNCTUATION = tuple(
    character
    for character in string.punctuation + " "
    if character not in METACHARACTERS and character != "-"
)

ACCEPTED_BY_CONSTRUCT = {
    "literal": (
        "a",
        "Z",
        "0",
        " ",
        "-",
        "/",
        "#",
        "=",
        "<",
        "&",
        "~",
        "é",
        "日",
        "😀",
        "\x00",
        "\n",
        "\ud7ff",
        "\ue000",
        "\U0010ffff",
        "abc",
        "é日😀",
    ),
    "dot": (".", "..", "a.b"),
    "class-escape": (*CLASS_ESCAPES, r"\d\D\w\W\s\S"),
    "control-escape": (*CONTROL_ESCAPES, r"\t\n\r"),
    "hex-escape": (r"\x00", r"\x41", r"\xff", r"\xAB", r"\xaB", r"\x41\xab"),
    "unicode-escape": (
        r"\u0000",
        r"\u00e9",
        r"\u00E9",
        r"\uAbCd",
        r"\ud7ff",
        r"\ue000",
        r"\uffff",
        r"\u0041\u00e9",
    ),
    "metacharacter-escape": (
        *("\\" + character for character in METACHARACTERS),
        r"\\\^\$\.\|\?\*\+\(\)\[\]\{\}",
    ),
    "class": (
        "[a]",
        "[abc]",
        "[a-z]",
        "[a-a]",
        "[A-Za-z0-9_]",
        "[A-Za-z0-9_\\-]+",
        "[^/]+",
        "[^a]",
        "[^a-z\\d]",
        r"[\d\s]",
        r"[\d\w\s\D\W\S]",
        r"[a\d]",
        r"[\x41-\x5a]",
        r"[\u0041-\u005a]",
        r"[\t\n\r]",
        r"[\t-\r]",
        r"[a\^]",
        r"[\^]",
        r"[\-]",
        r"[\\]",
        r"[\]]",
        r"[\[]",
        r"[\]\[\^\-]",
        r"[\(-\)]",
        r"[\--a]",
        r"[\-a-c]",
        r"[a-c\-]",
        "[&|~]",
        "[&a&]",
        "[a&b]",
        r"[a\|\|b]",
        r"[\||]",
        r"[|\|]",
        "[|]",
        "[.]",
        "[$]",
        "[?]",
        "[*]",
        "[+]",
        "[(]",
        "[)]",
        "[{]",
        "[}]",
        "[é-ü]",
        "[😀-😿]",
        "[ -~]",
        r"[\x00-\xff]",
        r"[\ud7ff-\ue000]",
        "[^😀]",
    ),
    "quantifier": (
        "a*",
        "a+",
        "a?",
        "a{3}",
        "a{0}",
        "a{2,}",
        "a{0,}",
        "a{2,5}",
        "a{0,1000}",
        "a{1000,1000}",
        "a{1,1000}?",
        "a*?",
        "a+?",
        "a??",
        "a{3}?",
        "a{2,}?",
        "a{2,5}?",
        "a{0001}",
        "a{0000}",
        "a{0001,0002}",
        "a{1000}",
        "a{1000,}",
        r"\d{4}",
        "[a-z]+",
        "(?:ab)*",
        "(a|b)+?",
        ".*",
        ".+?",
        "é*",
        "😀{2}",
        "(?:)*",
        "(?:)+",
        "()*",
        "()+",
        "(?:){2}",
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
        "(a|)",
        "(|a)",
        "(?:|a)",
        "((a))",
        "(?:(a))",
        "(?=(?!a))",
        "(a)(b)",
        "(?:a)(?:b)",
        r"(?:19|20)\d{2}",
    ),
    "assertion": (
        "^",
        "$",
        r"\b",
        r"\B",
        "^$",
        "^a$",
        r"\ba\b",
        r"\bx\B",
        "a^b",
        "(?=a)b",
        "(?!a)b",
        "a(?=b)",
        r"^(?!tmp)[a-z]+$",
        r"(?=\d)\w{1,8}",
        "(?=a)(?!b)",
    ),
    "alternation": (
        "a|b",
        "a|",
        "|a",
        "|",
        "||",
        "a||b",
        "a|b|c",
        "us|eu",
        r"\d+|\w+",
        "^a|b$",
    ),
    "combination": (
        r"^(?:19|20)\d{2}$",
        r"[a-z]+(?:-[a-z]+)*",
        r"(?:[a-z]+|\d+)(?:_[a-z\d]+)*",
        r"(?:\d{1,3}\.){3}\d{1,3}",
        r"\bfoo\b|\bbar\b",
        r"foo\b.*",
        r"\d+/\d+",
        r"a\sb",
        "x*(?:y|)z?",
    ),
    "class-escape-endpoint": (
        r"[\x41-\u005a]",
        r"[\u0041-\x5a]",
        r"[\x41-Z]",
        r"[A-\x5a]",
        r"[\--\.]",
        r"[\--\-]",
        r"[\.-\?]",
        r"[\]-\^]",
        r"[\\-\]]",
        r"[\[-\]]",
        r"[\{-\}]",
        r"[\^-a]",
        r"[A-\^]",
        r"[\t-\x0d]",
        r"[\x41-\x5a\u0061-\u007a]",
        "[\\uffff-\U0001f600]",
        "[\\x41-\U0001f600]",
        "[\\x00-\U0010ffff]",
    ),
    "class-brace": (
        "[{}]",
        "[{2}]",
        "[{2}]+",
        "[a{2,3}]",
        r"[\{\}]",
        "[{-}]",
        "[{]{2}",
        "a[{}]b",
    ),
    "class-caret": (r"[^\^]", r"[^\^a]", r"[^\]]"),
    "set-operator-lookalike": (
        "&&",
        "~~",
        "--",
        "a&&b",
        "a~~b",
        "a--b",
        "[a]&&[b]",
        "[a&][&b]",
        "[&-~]",
        "[|-~]",
        "[!-&]",
        "[&-&]",
        "[~-~]",
        "[|-|]",
        "[a&-&b]",
        r"[&-\-]",
        r"[\x26&]",
        r"[&\x26]",
        r"[\x26\x26]",
        r"[\x7c|]",
        r"[~\x7e]",
        r"[\x7e\x7e]",
    ),
    "lookahead-content": (
        "(?=a*)",
        "(?=a*)b",
        "(?!a{2,3}?)",
        "(?=a)b*",
        "(?=a)|b",
        "a|(?=b)",
        "(?=|)",
        "(?!|a)",
        "(?=a|)",
        r"(?=\b)",
        r"\b(?=\B)",
        "((|))",
        "(?:(?:|)|)",
    ),
    "quantified-zero-width-group": (
        "(?:(?=a))*",
        "(?:(?=(?!a)))+",
        "(?:(?=a)|b){2}",
        "(?:(?!a))?",
        "(a(?=b))*",
        "(?:^)*",
        "(^)*",
        "(?:$)*",
        r"(?:\b)+",
    ),
    "R10-capturing-group-limit": (
        "()" * 1000,
        "(a)" * 1000,
        "()*" * 1000,
        "(a|b)" * 1000,
        "(?:())" * 1000,
        "(?=())" * 1000,
        "(?!())" * 1000,
        "()" * 1000 + "(?:)" * 1000,
        "()" * 1000 + "(?=a)" * 500 + "(?!a)" * 500,
        "(?:a)()" * 1000,
        "(?:)" * 2000,
        "(?=a)" * 2000,
        "(?!a)" * 2000,
        "(?:)" * 1000 + "()" * 1000,
    ),
    "R10-capturing-group-lookalike": (
        r"\(" * 1001,
        r"\(\)" * 1001,
        "[(]" * 1001,
        "[()]" * 1001,
        "()" * 1000 + r"\(" + "[(]",
    ),
}
ACCEPTED_CASES = [
    pytest.param(pattern, id=f"{construct}-{index}")
    for construct, patterns in ACCEPTED_BY_CONSTRUCT.items()
    for index, pattern in enumerate(patterns)
]

REJECTED_BY_RULE = {
    "R1-quantified-assertion": (
        "^*",
        "$+",
        r"\b?",
        r"\B*",
        "(?=a)*",
        "(?!a){2}",
        "(?=a)*a",
        "^{1,2}",
        "(?=)?",
        r"\b*?",
    ),
    "R1-quantified-lookahead-with-suffix": (
        "(?=a)??",
        "(?!a)*?",
        "(?=a)+?",
        "(?!a){2}?",
        "(?=a){2,}?",
        "(?=a){2,3}?",
        "((?=a)*)",
        "(?:(?!a){1,2})",
        "(?=a*)*",
        "(?=a){",
        "(?=a){x}",
        "(?=a){2",
    ),
    "R1-dangling-quantifier": (
        "|?",
        "|+",
        "a|{2}",
        "a|{",
        "(+a)",
        "(?:?)",
        "(?!{2,3})",
        "(|*)",
        "*",
        "+",
        "?",
        "{2}",
        "a|*",
        "(*)",
        "(?:+)",
        "(?=?)",
        "|*",
        "(a|?)",
    ),
    "R1-possessive-or-doubled-quantifier": (
        "a*+",
        "a++",
        "a?+",
        "a{2}+",
        "a???",
        "a{2}{3}",
        "a**",
        "a*?+",
        "a{2,}+",
        "(?:a)*+",
        "[a]++",
        r"\d++",
        "a?*",
        "a+*",
        "a*{2}",
    ),
    "R2-class-hyphen": (
        "[a-]",
        "[-a]",
        "[-]",
        r"[\w-]",
        r"[a-\d]",
        r"[\d-z]",
        "[a-b-c]",
        "[^-a]",
        r"[\d-\w]",
        r"[\x41-\d]",
        r"[\u0041-\w]",
        r"[\--\d]",
        r"[\d-\x41]",
        r"[a-\S]",
        "[a-]]",
    ),
    "R2-class-caret": (
        "[a^]",
        "[^^]",
        "[a^b]",
        "[a-z^]",
        r"[\^^]",
        "[^a^]",
        "[a-^]",
        "[+-^]",
        "[^^-a]",
    ),
    "R2-class-bracket": ("[[]", "[a[]", "[[a]]", "[[:alpha:]]", "[a-[]", "[[-a]"),
    "R2-class-backspace-escape": (
        r"[\b]",
        r"[\B]",
        r"[a\b]",
        r"[a\B]",
        r"[^\b]",
        r"[\b-a]",
        r"[a-\b]",
        r"[\B-\b]",
    ),
    "R3-class-set-operator": (
        "[a&&b]",
        "[a||b]",
        "[a~~b]",
        "[&&]",
        "[^||a]",
        "[&&&]",
        "[!-&&]",
        "[&&-z]",
        "[a&&]",
        "[~~-z]",
        "[a-&&]",
        "[a-||]",
        "[a-~~]",
        "[&-&&b]",
        "[+-&&-z]",
        "[^&&]",
        r"[\d&&]",
        r"[\w&&\d]",
        "[~~~]",
        "[|||]",
        "[a&&&b]",
    ),
    "R4-unsupported-class-escape": (
        r"[\&&]",
        r"[\&]",
        r"[\A]",
        r"[\0]",
        r"[\/]",
        r"[\p{L}]",
        r"[a\Z]",
    ),
    "R4-escaped-hyphen-outside-class": (r"\-", r"a\-b", r"(\-)", r"[a]\-"),
    "R4-unsupported-escape": (
        r"\A",
        r"\Z",
        r"\z",
        r"\0",
        r"\1",
        r"\9",
        r"\a",
        r"\e",
        r"\f",
        r"\v",
        r"\k<y>",
        r"\p{L}",
        r"\P{L}",
        r"\Qa.b\E",
        r"\N{LATIN SMALL LETTER A}",
        r"\g<1>",
        r"\cA",
        r"\/",
        r"\u{1F600}",
        r"\x{41}",
        r"(a)\1",
        r"\Aa",
        r"a\Z",
    ),
    "R4-malformed-hex-escape": (
        r"\x",
        r"\x4",
        r"\x4g",
        r"\xg1",
        r"\u",
        r"\u004",
        r"\u004g",
        r"\uzzzz",
        r"[\x4]",
        r"\x+1",
        r"\x-1",
        r"\x_1",
        r"\x 1",
        r"\x0x",
        r"\u0x41",
        r"\ub_ef",
        r"\u+123",
        r"\u1_23",
        "\\x\uff14\uff11",
        "\\u\uff10\uff10\uff14\uff11",
        "[\\x\uff14\uff11]",
    ),
    "R4-escaped-astral-or-surrogate": (
        "\\\U0001f600",
        "[\\\U0001f600]",
        "\U0001f600\\\U0001f600",
        "\\\ud800",
        "[\\\ud800]",
        "a\\\udc00",
    ),
    "R4-trailing-backslash": ("\\", "a\\", "(a\\"),
    "R5-group-opener": (
        "(?i)a",
        "(?u)sku",
        "(?iu)sku",
        "(?L)sku",
        r"(?a:\d)",
        "(?x: a )",
        r"(?P<y>\d+)",
        r"(?<y>\d+)",
        "(?P=y)",
        "(?<=a|bc)d",
        "(?<!a)b",
        "(?>a|b)",
        "(?#c)a",
        "(?(1)a|b)",
        "x(?i)",
        "(?i:a)",
        "(?",
        "(?)",
        "(??",
        "(?*",
        "(?{2})",
        "(?<",
        "(?P",
        "a(?",
        "(?:(?",
    ),
    "R6-lone-brace": (
        "{",
        "a{",
        "a{x}",
        "a{,3}",
        "a{1,2",
        "{3}",
        "a{1001}",
        "a{2,1}",
        "a{}",
        "a{ 1}",
        "a{1,2,3}",
        "a{-1}",
        "}",
        "a}",
        "a{1}}",
        "a{{1}}",
        "a{\u0663}",
        "a{1 }",
        "a{+1}",
        "a{1_0}",
        "a{0x1}",
        "a{\uff11}",
        "a{1,\u0662}",
        "[a{]}",
        "[{]{",
    ),
    "R6-lone-bracket": ("]", "a]", "[a]]", "a|]", r"\d]"),
    "R7-group-nesting": (
        "(" * 33 + "a" + ")" * 33,
        "(?:" * 33 + "a" + ")" * 33,
        "(?=" * 33 + "a" + ")" * 33,
        "(?!" * 33 + "a" + ")" * 33,
        "(" * 32 + "(a)" + ")" * 32,
    ),
    "R7-unbalanced-groups": (
        "(",
        "(a",
        "((a)",
        "(?:a",
        "(?=a",
        "(?!a",
        ")",
        "a)",
        "(a))",
        "a|)",
        ")(",
    ),
    "R7-unterminated-class": ("[", "[a", "[a-", "[^", "([a)", "[a-z"),
    "R8-surrogate-escape": (
        r"\ud800",
        r"\uD800",
        r"\udbff",
        r"\udc00",
        r"\udfff",
        r"\uDFFF",
        r"\ud83d\ude00",
        r"[\ud800]",
        r"[\uD83D\uDE00-\uD83D\uDE4F]",
        r"a\ud800",
    ),
    "R8-lone-surrogate-literal": (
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
        "\ude00\ud83d",
        "\U0001f600\ud800",
        "[\U0001f600\ud800]",
        "[\ud800-a]",
        "(\ud800)",
        "a{2}\ud800",
    ),
    "R10-capturing-group-count": (
        "()" * (MAX_CAPTURING_GROUPS + 1),
        "(a)" * (MAX_CAPTURING_GROUPS + 1),
        "()*" * (MAX_CAPTURING_GROUPS + 1),
        "(a|b)" * (MAX_CAPTURING_GROUPS + 1),
        "(?:())" * (MAX_CAPTURING_GROUPS + 1),
        "(?=())" * (MAX_CAPTURING_GROUPS + 1),
        "(?!())" * (MAX_CAPTURING_GROUPS + 1),
        "()" * (MAX_CAPTURING_GROUPS + 2),
        "()" * 5_000,
        "()" * MAX_CAPTURING_GROUPS + "(",
        "()" * MAX_CAPTURING_GROUPS + "(?:())",
        "()" * MAX_CAPTURING_GROUPS + "(?:)" * 1000 + "()",
        "(?:)" * 1000 + "()" * (MAX_CAPTURING_GROUPS + 1),
        "(a)" * 500 + "(?:(b))" * 501,
        "()" * MAX_CAPTURING_GROUPS + "(" * 33,
    ),
    "empty-class": ("[]", "[^]", "[]a", "a[]", "[]a]", "[^]a]"),
    "range-out-of-order": (
        "[z-a]",
        "[9-0]",
        "[^z-a]",
        r"[\x7a-\x61]",
        "[ü-é]",
        "[😿-😀]",
        "[a-zz-a]",
        r"[\.-\-]",
        r"[\u005a-\x41]",
        r"[\x7a-A]",
        r"[a-\x41]",
        r"[\}-\{]",
        r"[\]-\[]",
        r"[\n-\t]",
        r"[\r-\n]",
        "[\U0001f600-\\uffff]",
    ),
    "repetition-count": (
        "a{1001}",
        "a{1001,}",
        "a{0,1001}",
        "a{2000}",
        "a{10000}",
        "a{01000}",
        "a{00001}",
        "a{0,01000}",
        "a{99999999999}",
        "a{4294967295}",
        "a{1000,999}",
        "a{1,0}",
        r"\d{1001}",
        "(?:a){1001}",
        "a{1001}?",
    ),
}
REJECTED_CASES = [
    pytest.param(
        pattern,
        id=f"{rule}-{index}",
        marks=R10_DEFERRED
        if rule == "R10-capturing-group-count" and not pattern.endswith("(")
        else (),
    )
    for rule, patterns in REJECTED_BY_RULE.items()
    for index, pattern in enumerate(patterns)
]

POSITIONS_THE_SPECIFICATION_PINS = [
    pytest.param(r"\A", 0, id="start-of-input-escape"),
    pytest.param(r"a\Z", 1, id="end-of-input-escape"),
    pytest.param("a*+", 2, id="possessive-quantifier"),
    pytest.param("a{,3}", 1, id="open-lower-bound"),
    pytest.param("a{1001}", 1, id="count-above-limit"),
    pytest.param("(?<y>a)", 0, id="named-group"),
    pytest.param("x(?i)", 1, id="inline-flag-after-literal"),
    pytest.param("[]", 0, id="empty-class"),
    pytest.param("[a&&b]", 3, id="second-ampersand"),
    pytest.param("[z-a]", 1, id="range-start"),
    pytest.param("]", 0, id="lone-closing-bracket"),
    pytest.param("(a", 2, id="missing-closing-parenthesis"),
    pytest.param("[a", 2, id="missing-closing-bracket"),
    pytest.param("a)", 1, id="unbalanced-closing-parenthesis"),
    pytest.param("(" * 33 + "a" + ")" * 33, 32, id="thirty-third-group"),
    pytest.param("^*", 1, id="quantified-anchor"),
    pytest.param("abc\ud800", 3, id="lone-surrogate-literal"),
    pytest.param(
        "()" * (MAX_CAPTURING_GROUPS + 1),
        2 * MAX_CAPTURING_GROUPS,
        id="thousand-and-first-capture",
        marks=R10_DEFERRED,
    ),
]
POSITIONS_FROM_THE_FIRST_OFFENDING_CHARACTER = [
    pytest.param("a**", 2, id="doubled-star"),
    pytest.param("a++", 2, id="doubled-plus"),
    pytest.param("a?+", 2, id="possessive-optional"),
    pytest.param("a{2}+", 4, id="possessive-counted"),
    pytest.param("a???", 3, id="lazy-then-optional"),
    pytest.param("a{2}{3}", 4, id="counted-twice"),
    pytest.param("a*?+", 3, id="possessive-after-lazy"),
    pytest.param("(?:a)*+", 6, id="possessive-after-group"),
    pytest.param("$+", 1, id="quantified-end-anchor"),
    pytest.param("(?=a)*", 5, id="quantified-lookahead"),
    pytest.param("(?!a){2}", 5, id="counted-negative-lookahead"),
    pytest.param(r"\b?", 2, id="quantified-word-boundary"),
    pytest.param("*", 0, id="quantifier-at-start"),
    pytest.param("+a", 0, id="plus-at-start"),
    pytest.param("{3}", 0, id="count-at-start"),
    pytest.param("a|*", 2, id="quantifier-after-bar"),
    pytest.param("(*)", 1, id="quantifier-after-group-opener"),
    pytest.param("(?:*)", 3, id="quantifier-after-non-capturing-opener"),
    pytest.param("(?=+)", 3, id="quantifier-after-lookahead-opener"),
    pytest.param("{", 0, id="lone-opening-brace"),
    pytest.param("a{", 1, id="opening-brace-after-literal"),
    pytest.param("a{x}", 1, id="non-numeric-count"),
    pytest.param("a{1,2", 1, id="unterminated-count"),
    pytest.param("a{2,1}", 1, id="count-out-of-order"),
    pytest.param("a{01000}", 1, id="five-digit-count"),
    pytest.param("a{99999999999}", 1, id="overflowing-count"),
    pytest.param("}", 0, id="lone-closing-brace"),
    pytest.param("a}", 1, id="closing-brace-after-literal"),
    pytest.param("a{1}}", 4, id="closing-brace-after-count"),
    pytest.param("a]", 1, id="closing-bracket-after-literal"),
    pytest.param("[a]]", 3, id="closing-bracket-after-class"),
    pytest.param("(?i)a", 0, id="leading-inline-flag"),
    pytest.param("(?P<y>a)", 0, id="python-named-group"),
    pytest.param("(?<=a)b", 0, id="lookbehind"),
    pytest.param("(?>a)", 0, id="atomic-group"),
    pytest.param("(?#c)a", 0, id="comment-group"),
    pytest.param("a(?#c)", 1, id="comment-group-after-literal"),
    pytest.param("(?(1)a|b)", 0, id="conditional-group"),
    pytest.param("(", 1, id="lone-opening-parenthesis"),
    pytest.param("((a)", 4, id="one-group-left-open"),
    pytest.param("(?:a", 4, id="non-capturing-group-left-open"),
    pytest.param("a|(b", 4, id="group-left-open-after-bar"),
    pytest.param(")", 0, id="lone-closing-parenthesis"),
    pytest.param("(a))", 3, id="surplus-closing-parenthesis"),
    pytest.param("a|)", 2, id="closing-parenthesis-after-bar"),
    pytest.param("[", 1, id="lone-opening-bracket"),
    pytest.param("[a-", 3, id="class-left-open-after-hyphen"),
    pytest.param("[^", 2, id="negated-class-left-open"),
    pytest.param("([a)", 4, id="class-left-open-inside-group"),
    pytest.param("[^]", 0, id="empty-negated-class"),
    pytest.param("a[]", 1, id="empty-class-after-literal"),
    pytest.param("[]a]", 0, id="empty-class-before-literal-bracket"),
    pytest.param("[[]", 1, id="bracket-inside-class"),
    pytest.param("[a[]", 2, id="bracket-after-class-literal"),
    pytest.param("[a^]", 2, id="caret-after-class-literal"),
    pytest.param("[^^]", 2, id="caret-after-negation"),
    pytest.param("[a||b]", 3, id="second-bar"),
    pytest.param("[a~~b]", 3, id="second-tilde"),
    pytest.param("[!-&&]", 4, id="second-ampersand-closing-a-range"),
    pytest.param("[&&-z]", 2, id="second-ampersand-opening-a-range"),
    pytest.param("[a&&]", 3, id="second-ampersand-before-the-closing-bracket"),
    pytest.param("[~~-z]", 2, id="second-tilde-opening-a-range"),
    pytest.param(r"[\&&]", 1, id="escaped-ampersand-is-not-an-escape"),
    pytest.param(r"[\x4]", 1, id="short-hex-escape-in-class"),
    pytest.param(r"[a\u12]", 2, id="short-unicode-escape-in-class"),
    pytest.param(r"\u12", 0, id="short-unicode-escape"),
    pytest.param("[\\", 1, id="trailing-backslash-in-class"),
    pytest.param("[a\\", 2, id="trailing-backslash-after-class-member"),
    pytest.param("a{1,1001}", 1, id="upper-count-above-limit"),
    pytest.param("a{0,01000}", 1, id="five-digit-upper-count"),
    pytest.param("a{1,}x{2,1}", 6, id="second-count-out-of-order"),
    pytest.param("a{1,2,3}", 1, id="three-counts"),
    pytest.param("[a-b", 4, id="range-left-open"),
    pytest.param(r"[\d", 3, id="escape-left-open"),
    pytest.param("[&&]", 2, id="second-ampersand-in-empty-prefix"),
    pytest.param("[&&&]", 2, id="triple-ampersand"),
    pytest.param("[9-0]", 1, id="digit-range-out-of-order"),
    pytest.param("[^z-a]", 2, id="negated-range-out-of-order"),
    pytest.param("[a-zz-a]", 4, id="second-range-out-of-order"),
    pytest.param(r"[\x7a-\x61]", 1, id="escaped-range-out-of-order"),
    pytest.param("[a-]", 2, id="hyphen-before-closing-bracket"),
    pytest.param("[-a]", 1, id="hyphen-after-opening-bracket"),
    pytest.param("[-]", 1, id="lone-hyphen"),
    pytest.param(r"[\w-]", 3, id="hyphen-after-class-escape"),
    pytest.param("[^-a]", 2, id="hyphen-after-negation"),
    pytest.param("[a-b-c]", 4, id="hyphen-after-range"),
    pytest.param(r"[\b]", 1, id="word-boundary-in-class"),
    pytest.param(r"[a\A]", 2, id="unsupported-escape-in-class"),
    pytest.param(r"\-", 0, id="escaped-hyphen-outside-class"),
    pytest.param(r"a\-b", 1, id="escaped-hyphen-after-literal"),
    pytest.param(r"a\Zb", 1, id="end-of-input-escape-before-literal"),
    pytest.param(r"\0", 0, id="null-escape"),
    pytest.param(r"(a)\1", 3, id="numbered-backreference"),
    pytest.param(r"\k<y>", 0, id="named-backreference"),
    pytest.param(r"\p{L}", 0, id="property-escape"),
    pytest.param(r"\u{1F600}", 0, id="braced-unicode-escape"),
    pytest.param(r"\x4", 0, id="short-hex-escape"),
    pytest.param(r"\x", 0, id="bare-hex-escape"),
    pytest.param(r"\uzzzz", 0, id="non-hex-unicode-escape"),
    pytest.param("\\", 0, id="lone-backslash"),
    pytest.param("a\\", 1, id="trailing-backslash"),
    pytest.param("ab\\\u00e9", 2, id="escaped-non-ascii-letter"),
    pytest.param(r"\ud800", 0, id="high-surrogate-escape"),
    pytest.param(r"a\uDFFF", 1, id="low-surrogate-escape"),
    pytest.param(r"[\ud800]", 1, id="surrogate-escape-in-class"),
    pytest.param(
        r"[\uD83D\uDE00-\uD83D\uDE4F]", 1, id="surrogate-escape-range-in-class"
    ),
    pytest.param("a\udc00b", 1, id="low-surrogate-literal"),
    pytest.param("[\ud800]", 1, id="surrogate-literal-in-class"),
    pytest.param("a|\udfff", 2, id="surrogate-literal-after-bar"),
    pytest.param("\U0001f600*+", 2, id="position-counts-code-points-not-utf-16"),
    pytest.param("\U0001f600" * 3 + "*+", 4, id="position-after-several-astral"),
    pytest.param("\u00e9\U0001f600[", 3, id="missing-bracket-after-astral"),
    pytest.param("(?", 0, id="group-opener-cut-short"),
    pytest.param("(?)", 0, id="question-mark-closed-group"),
    pytest.param("(??", 0, id="lazy-marker-after-group-opener"),
    pytest.param("(?*", 0, id="star-after-group-opener-mark"),
    pytest.param("(?{2})", 0, id="count-after-group-opener-mark"),
    pytest.param("(?<", 0, id="lookbehind-cut-short"),
    pytest.param("a(?", 1, id="group-opener-cut-short-after-literal"),
    pytest.param("(?:(?", 3, id="nested-group-opener-cut-short"),
    pytest.param("(?:", 3, id="non-capturing-opener-at-the-end"),
    pytest.param("(?=", 3, id="positive-lookahead-opener-at-the-end"),
    pytest.param("(?!", 3, id="negative-lookahead-opener-at-the-end"),
    pytest.param("x(", 2, id="capturing-opener-at-the-end-after-literal"),
    pytest.param("((?:", 4, id="two-openers-at-the-end"),
    pytest.param(r"[\B]", 1, id="non-word-boundary-in-class"),
    pytest.param(r"[a\B]", 2, id="non-word-boundary-after-class-member"),
    pytest.param(r"[^\b]", 2, id="word-boundary-in-negated-class"),
    pytest.param(r"[\b-a]", 1, id="word-boundary-as-range-start"),
    pytest.param(r"[a-\b]", 3, id="word-boundary-as-range-end"),
    pytest.param(r"[\B-\b]", 1, id="word-boundaries-as-both-range-ends"),
    pytest.param(r"[a-\d]", 2, id="class-escape-as-range-end"),
    pytest.param(r"[a-\S]", 2, id="negated-class-escape-as-range-end"),
    pytest.param(r"[\x41-\d]", 5, id="class-escape-after-hex-range-start"),
    pytest.param(r"[\u0041-\w]", 7, id="class-escape-after-unicode-range-start"),
    pytest.param(r"[\--\d]", 3, id="class-escape-after-escaped-hyphen-range-start"),
    pytest.param(r"[\d-\x41]", 3, id="class-escape-as-range-start"),
    pytest.param("[a-]]", 2, id="hyphen-before-bracket"),
    pytest.param(r"[\.-\-]", 1, id="escaped-punctuation-range-backwards"),
    pytest.param(r"[\u005a-\x41]", 1, id="unicode-to-hex-range-backwards"),
    pytest.param(r"[\x7a-A]", 1, id="hex-to-literal-range-backwards"),
    pytest.param(r"[a-\x41]", 1, id="literal-to-hex-range-backwards"),
    pytest.param(r"[\]-\[]", 1, id="escaped-brackets-range-backwards"),
    pytest.param(r"[\n-\t]", 1, id="control-escapes-range-backwards"),
    pytest.param("[\U0001f600-\\uffff]", 1, id="astral-to-unicode-range-backwards"),
    pytest.param(
        "[a-&&]",
        4,
        id="second-ampersand-after-range-hyphen",
        marks=R3_POSITION_DEFERRED,
    ),
    pytest.param("[a-||]", 4, id="second-bar-after-range-hyphen"),
    pytest.param("[a-~~]", 4, id="second-tilde-after-range-hyphen"),
    pytest.param("[&-&&b]", 4, id="doubled-ampersand-after-operator-range"),
    pytest.param(
        "[+-&&-z]",
        4,
        id="doubled-ampersand-straddling-two-ranges",
        marks=R3_POSITION_DEFERRED,
    ),
    pytest.param("[^&&]", 3, id="second-ampersand-in-negated-class"),
    pytest.param(r"[\d&&]", 4, id="second-ampersand-after-class-escape"),
    pytest.param(r"[\w&&\d]", 4, id="second-ampersand-between-class-escapes"),
    pytest.param("[~~~]", 2, id="triple-tilde"),
    pytest.param("[|||]", 2, id="triple-bar"),
    pytest.param("[a&&&b]", 3, id="triple-ampersand-after-member"),
    pytest.param(r"[\^^]", 3, id="caret-after-escaped-caret"),
    pytest.param("[^a^]", 3, id="caret-after-negated-member"),
    pytest.param("[^^-a]", 2, id="caret-opening-a-range-after-negation"),
    pytest.param("[a-^]", 3, id="caret-as-range-end"),
    pytest.param("[+-^]", 3, id="caret-as-range-end-after-symbol"),
    pytest.param("[a-[]", 3, id="bracket-as-range-end"),
    pytest.param("[[-a]", 1, id="bracket-as-range-start"),
    pytest.param("[a{]}", 4, id="closing-brace-after-class-with-brace"),
    pytest.param("[{]{", 3, id="opening-brace-after-class-with-brace"),
    pytest.param("a{1_0}", 1, id="underscore-in-count"),
    pytest.param("a{+1}", 1, id="sign-in-count"),
    pytest.param("a{1 }", 1, id="space-in-count"),
    pytest.param("a{0x1}", 1, id="hex-prefix-in-count"),
    pytest.param("a{\uff11}", 1, id="fullwidth-digit-in-count"),
    pytest.param("a{1,\u0662}", 1, id="arabic-digit-in-upper-count"),
    pytest.param("\\x\uff14\uff11", 0, id="fullwidth-digits-in-hex-escape"),
    pytest.param(r"\u0x41", 0, id="hex-prefix-in-unicode-escape"),
    pytest.param(r"\ub_ef", 0, id="underscore-in-unicode-escape"),
    pytest.param(r"\x+1", 0, id="sign-in-hex-escape"),
    pytest.param(r"\x_1", 0, id="underscore-in-hex-escape"),
    pytest.param("\\\U0001f600", 0, id="escaped-astral-character"),
    pytest.param("[\\\U0001f600]", 1, id="escaped-astral-character-in-class"),
    pytest.param("\U0001f600\\\U0001f600", 1, id="escaped-astral-after-astral"),
    pytest.param("\\\ud800", 0, id="escaped-lone-surrogate"),
    pytest.param("[\\\ud800]", 1, id="escaped-lone-surrogate-in-class"),
    pytest.param("\U0001f600\ud800", 1, id="lone-surrogate-after-astral"),
    pytest.param("[\U0001f600\ud800]", 2, id="lone-surrogate-after-astral-in-class"),
    pytest.param("[a-\ud800]", 3, id="lone-surrogate-as-range-end"),
    pytest.param("[\ud800-a]", 1, id="lone-surrogate-as-range-start"),
    pytest.param("[\U0001f600-a]", 1, id="astral-range-backwards"),
    pytest.param("[\U0001f600\U0001f600&&]", 4, id="doubled-ampersand-after-astral"),
    pytest.param("[\U0001f600\\A]", 2, id="unsupported-escape-after-astral"),
    pytest.param("[\U0001f600a", 3, id="class-left-open-after-astral"),
    pytest.param("\U0001f600(", 2, id="group-left-open-after-astral"),
    pytest.param(
        "(a)" * (MAX_CAPTURING_GROUPS + 1),
        3 * MAX_CAPTURING_GROUPS,
        id="thousand-and-first-capture-with-content",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()*" * (MAX_CAPTURING_GROUPS + 1),
        3 * MAX_CAPTURING_GROUPS,
        id="thousand-and-first-quantified-capture",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "(?:())" * (MAX_CAPTURING_GROUPS + 1),
        6 * MAX_CAPTURING_GROUPS + 3,
        id="thousand-and-first-capture-inside-non-capturing-group",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "(?=())" * (MAX_CAPTURING_GROUPS + 1),
        6 * MAX_CAPTURING_GROUPS + 3,
        id="thousand-and-first-capture-inside-lookahead",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "(?!())" * (MAX_CAPTURING_GROUPS + 1),
        6 * MAX_CAPTURING_GROUPS + 3,
        id="thousand-and-first-capture-inside-negative-lookahead",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(",
        2 * MAX_CAPTURING_GROUPS,
        id="thousand-and-first-capture-left-open",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(?:)" * 5 + "()",
        2 * MAX_CAPTURING_GROUPS + 20,
        id="thousand-and-first-capture-after-non-capturing-groups",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "(?:)" * 1000 + "()" * (MAX_CAPTURING_GROUPS + 1),
        6 * MAX_CAPTURING_GROUPS,
        id="non-capturing-groups-are-not-counted-before-the-captures",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "(a)" * 500 + "(?:(b))" * 501,
        5003,
        id="captures-are-counted-across-group-kinds",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(?:",
        2 * MAX_CAPTURING_GROUPS + 3,
        id="non-capturing-opener-is-not-a-capture",
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(?=",
        2 * MAX_CAPTURING_GROUPS + 3,
        id="lookahead-opener-is-not-a-capture",
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(?!",
        2 * MAX_CAPTURING_GROUPS + 3,
        id="negative-lookahead-opener-is-not-a-capture",
    ),
]
FIRST_OF_SEVERAL_VIOLATIONS = [
    pytest.param("a*+)", 2, id="possessive-before-unbalanced"),
    pytest.param(")(", 0, id="unbalanced-before-unterminated"),
    pytest.param("[a&&b](", 3, id="set-operator-before-unterminated"),
    pytest.param("a{1001}*+", 1, id="count-before-possessive"),
    pytest.param("(a*+", 3, id="possessive-before-missing-parenthesis"),
    pytest.param("a)(?i)", 1, id="unbalanced-before-inline-flag"),
    pytest.param("]\\A", 0, id="bracket-before-escape"),
    pytest.param("\\A(", 0, id="escape-before-unterminated-group"),
    pytest.param(
        "()" * (MAX_CAPTURING_GROUPS + 1) + "a*+",
        2 * MAX_CAPTURING_GROUPS,
        id="capture-count-before-possessive",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "a*+" + "()" * (MAX_CAPTURING_GROUPS + 1),
        2,
        id="possessive-before-capture-count",
    ),
    pytest.param(
        "()" * (MAX_CAPTURING_GROUPS + 1) + ")",
        2 * MAX_CAPTURING_GROUPS,
        id="capture-count-before-unbalanced",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()" * MAX_CAPTURING_GROUPS + "(" * (MAX_GROUP_DEPTH + 1),
        2 * MAX_CAPTURING_GROUPS,
        id="capture-count-before-nesting-depth",
        marks=R10_DEFERRED,
    ),
]
REASON_KEYWORDS = [
    pytest.param("a*+", "possessive", id="possessive-quantifier"),
    pytest.param(r"\A", r"\A", id="unsupported-escape"),
    pytest.param("(?<y>a)", "(?<", id="unsupported-group"),
    pytest.param("[]", "empty", id="empty-class"),
    pytest.param("[z-a]", "range", id="range-out-of-order"),
    pytest.param("\ud800", "surrogate", id="lone-surrogate"),
    pytest.param("(" * 33 + "a" + ")" * 33, "nest", id="group-nesting"),
    pytest.param(
        "()" * (MAX_CAPTURING_GROUPS + 1),
        "capturing",
        id="capturing-group-count",
        marks=R10_DEFERRED,
    ),
    pytest.param(
        "()" * (MAX_CAPTURING_GROUPS + 1),
        "1000",
        id="capturing-group-limit",
        marks=R10_DEFERRED,
    ),
]
FLAT_PATTERNS = [
    pytest.param("(?:a)" * 50_000, id="non-capturing-groups"),
    pytest.param("a" * 200_000, id="literals"),
    pytest.param("a|" * 100_000, id="alternatives"),
    pytest.param("[a-z]" * 40_000, id="classes"),
    pytest.param("a{2,3}?" * 30_000, id="lazy-counts"),
    pytest.param("(?=a)" * 60_000, id="lookahead-groups"),
    pytest.param(r"\d" * 100_000, id="escapes"),
    pytest.param("^" * 100_000, id="anchors"),
    pytest.param("(" * 32 + "a" * 100_000 + ")" * 32, id="deep-and-long"),
]
LONG_REJECTIONS = [
    pytest.param("a" * 200_000 + "*+", 200_001, id="possessive-after-long-prefix"),
    pytest.param("a" * 200_000 + ")", 200_000, id="unbalanced-after-long-prefix"),
    pytest.param("[" + "a" * 200_000, 200_001, id="class-left-open-after-long-body"),
    pytest.param("(?:a)" * 50_000 + ")", 250_000, id="unbalanced-after-many-groups"),
    pytest.param(
        "()" * 100_000,
        2 * MAX_CAPTURING_GROUPS,
        id="capturing-group-flood",
        marks=R10_DEFERRED,
    ),
    pytest.param("(" * DEEP_LEVELS, 32, id="deep-groups-left-open"),
]


def check(pattern: str) -> None:
    PortablePatternGrammar().check(pattern)


def violation_of(pattern: str) -> PortablePatternViolation:
    with pytest.raises(PortablePatternViolation) as raised:
        PortablePatternGrammar().check(pattern)

    return raised.value


def compiled_natively(pattern: str) -> re.Pattern[str]:
    re.purge()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        compiled = re.compile(pattern, re.ASCII)

    return compiled


def nested(opener: str, depth: int, body: str = "a") -> str:
    return opener * depth + body + ")" * depth


def seconds_to_check(pattern: str) -> float:
    started = perf_counter()
    check(pattern)

    return perf_counter() - started


def seconds_to_reject(pattern: str) -> float:
    started = perf_counter()
    violation_of(pattern)

    return perf_counter() - started


def unicode_digits_of(code: int, uppercase: bool) -> str:
    return f"{code:04X}" if uppercase else f"{code:04x}"


def range_between(ends: tuple[str, str]) -> str:
    low, high = sorted(ends)

    return f"{low}-{high}"


def class_around(negated: bool, items: list[str]) -> str:
    return "[" + ("^" if negated else "") + "".join(items) + "]"


def alternation_of(
    terms: st.SearchStrategy[str],
) -> st.SearchStrategy[str]:
    sequences = st.lists(terms, max_size=3).map("".join)

    return st.lists(sequences, min_size=1, max_size=3).map("|".join)


def groups_around(terms: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    patterns = alternation_of(terms)
    quantifiable = st.builds(
        lambda opener, inner: f"{opener}{inner})",
        st.sampled_from(("(", "(?:")),
        patterns,
    )
    lookaheads = st.builds(
        lambda opener, inner: f"{opener}{inner})",
        st.sampled_from(("(?=", "(?!")),
        patterns,
    )
    quantified = st.builds(add, quantifiable, st.one_of(st.just(""), QUANTIFIERS))

    return st.one_of(quantified, lookaheads)


@st.composite
def counted_quantifiers(draw: st.DrawFn) -> str:
    low = draw(st.integers(0, MAX_REPETITION_COUNT))
    high = draw(st.integers(low, MAX_REPETITION_COUNT))
    low_text = str(low).zfill(draw(st.integers(1, 4)))
    high_text = str(high).zfill(draw(st.integers(1, 4)))
    shape = draw(st.sampled_from(("exact", "open", "closed")))
    if shape == "exact":
        return "{" + low_text + "}"
    if shape == "open":
        return "{" + low_text + ",}"

    return "{" + low_text + "," + high_text + "}"


QUANTIFIERS = st.builds(
    add,
    st.one_of(st.sampled_from(("*", "+", "?")), counted_quantifiers()),
    st.sampled_from(("", "?")),
)
SURROGATE_CATEGORY: tuple[Literal["Cs"]] = ("Cs",)
LITERALS = st.characters(
    exclude_characters=METACHARACTERS, exclude_categories=SURROGATE_CATEGORY
)
CLASS_LITERALS = st.characters(
    exclude_characters="\\^-[]&|~", exclude_categories=SURROGATE_CATEGORY
)
HEX_PAIRS = st.text(alphabet="0123456789abcdefABCDEF", min_size=2, max_size=2)
NON_SURROGATE_CODES = st.integers(0, 0xFFFF).filter(
    lambda code: not FIRST_SURROGATE <= code <= LAST_SURROGATE
)
UNICODE_DIGITS = st.builds(unicode_digits_of, NON_SURROGATE_CODES, st.booleans())
SURROGATE_DIGITS = st.builds(
    unicode_digits_of, st.integers(FIRST_SURROGATE, LAST_SURROGATE), st.booleans()
)
ESCAPES = st.one_of(
    st.sampled_from(CLASS_ESCAPES + CONTROL_ESCAPES),
    HEX_PAIRS.map(lambda digits: "\\x" + digits),
    UNICODE_DIGITS.map(lambda digits: "\\u" + digits),
    st.sampled_from(METACHARACTERS).map(lambda character: "\\" + character),
)
CLASS_ITEMS = st.one_of(
    CLASS_LITERALS,
    st.sampled_from(CLASS_ESCAPES + CONTROL_ESCAPES),
    st.sampled_from(METACHARACTERS + "-").map(lambda character: "\\" + character),
    HEX_PAIRS.map(lambda digits: "\\x" + digits),
    UNICODE_DIGITS.map(lambda digits: "\\u" + digits),
    st.tuples(CLASS_LITERALS, CLASS_LITERALS).map(range_between),
)
CLASSES = st.builds(
    class_around, st.booleans(), st.lists(CLASS_ITEMS, min_size=1, max_size=6)
)
ATOMS = st.one_of(LITERALS, st.just("."), ESCAPES, CLASSES)
ASSERTIONS = st.sampled_from(("^", "$", r"\b", r"\B"))
QUANTIFIED_ATOMS = st.builds(add, ATOMS, st.one_of(st.just(""), QUANTIFIERS))
TERMS = st.recursive(
    st.one_of(QUANTIFIED_ATOMS, ASSERTIONS), groups_around, max_leaves=10
)
PATTERNS = alternation_of(TERMS)
ARBITRARY_TEXTS = st.text(alphabet=ARBITRARY_ALPHABET, max_size=24)
SURROGATE_CHARACTERS = st.integers(FIRST_SURROGATE, LAST_SURROGATE).map(chr)


class TestPortablePatternViolation:
    def test_is_a_value_error(self) -> None:
        assert issubclass(PortablePatternViolation, ValueError)

    def test_keeps_the_reason_and_the_position(self) -> None:
        violation = PortablePatternViolation("possessive quantifier", 7)

        assert violation.reason == "possessive quantifier"
        assert violation.position == 7

    def test_message_joins_the_reason_and_the_position(self) -> None:
        violation = PortablePatternViolation("possessive quantifier", 7)

        assert str(violation) == "possessive quantifier at position 7"

    def test_raised_violation_carries_the_message_format(self) -> None:
        violation = violation_of("a*+")

        assert str(violation) == f"{violation.reason} at position {violation.position}"

    @pytest.mark.parametrize(("pattern", "keyword"), REASON_KEYWORDS)
    def test_reason_names_the_offending_construct(
        self, pattern: str, keyword: str
    ) -> None:
        assert keyword.lower() in violation_of(pattern).reason.lower()

    @pytest.mark.parametrize("pattern", REJECTED_CASES)
    def test_every_rejection_has_a_reason_and_a_position_inside_the_pattern(
        self, pattern: str
    ) -> None:
        violation = violation_of(pattern)

        assert violation.reason
        assert 0 <= violation.position <= len(pattern)


class TestPortablePatternGrammarAcceptance:
    @pytest.mark.parametrize("pattern", ACCEPTED_CASES)
    def test_accepts_every_allowed_construct(self, pattern: str) -> None:
        PortablePatternGrammar().check(pattern)

    @pytest.mark.parametrize("pattern", ACCEPTED_CASES)
    def test_every_accepted_pattern_compiles_natively_without_a_warning(
        self, pattern: str
    ) -> None:
        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    def test_accepts_the_empty_pattern(self) -> None:
        PortablePatternGrammar().check("")

    @pytest.mark.parametrize("character", string.ascii_letters + string.digits + " _-")
    def test_accepts_a_plain_character_as_a_literal(self, character: str) -> None:
        PortablePatternGrammar().check(character)

    @pytest.mark.parametrize("opener", ["(", "(?:", "(?=", "(?!"])
    def test_accepts_every_group_opener_around_an_empty_group(
        self, opener: str
    ) -> None:
        PortablePatternGrammar().check(f"{opener})")


class TestPortablePatternGrammarRejection:
    @pytest.mark.parametrize("pattern", REJECTED_CASES)
    def test_rejects_every_construct_outside_the_grammar(self, pattern: str) -> None:
        with pytest.raises(PortablePatternViolation):
            check(pattern)

    @pytest.mark.parametrize("letter", UNLISTED_ESCAPE_LETTERS)
    def test_rejects_every_unlisted_escaped_letter_or_digit(self, letter: str) -> None:
        assert violation_of("\\" + letter).position == 0

    @pytest.mark.parametrize("character", UNLISTED_ESCAPE_PUNCTUATION)
    def test_rejects_every_unlisted_escaped_punctuation_character(
        self, character: str
    ) -> None:
        assert violation_of("a\\" + character).position == 1

    @pytest.mark.parametrize("letter", UNLISTED_ESCAPE_LETTERS)
    def test_rejects_every_unlisted_escaped_letter_or_digit_inside_a_class(
        self, letter: str
    ) -> None:
        assert violation_of("[\\" + letter + "]").position == 1

    @pytest.mark.parametrize("character", METACHARACTERS + "-")
    def test_accepts_every_escaped_metacharacter_and_hyphen_inside_a_class(
        self, character: str
    ) -> None:
        PortablePatternGrammar().check("[\\" + character + "]")

    @pytest.mark.parametrize("character", "?*+)]}{\\")
    def test_rejects_a_metacharacter_standing_alone(self, character: str) -> None:
        assert violation_of(character).position == 0

    @pytest.mark.parametrize("opener", ["(?:", "(?=", "(?!"])
    def test_rejects_a_quantifier_straight_after_any_group_opener(
        self, opener: str
    ) -> None:
        assert violation_of(opener + "*)").position == len(opener)

    @pytest.mark.parametrize("quantifier", ["*", "+", "?", "{2}", "{2,}", "{2,3}"])
    def test_rejects_a_possessive_quantifier_after_every_quantifier_form(
        self, quantifier: str
    ) -> None:
        assert violation_of("a" + quantifier + "+").position == 1 + len(quantifier)

    @pytest.mark.parametrize("quantifier", ["*", "+", "?", "{2}", "{2,}", "{2,3}"])
    def test_rejects_a_second_lazy_marker_after_every_quantifier_form(
        self, quantifier: str
    ) -> None:
        assert violation_of("a" + quantifier + "??").position == 2 + len(quantifier)

    @pytest.mark.parametrize("assertion", ["^", "$", r"\b", r"\B", "(?=a)", "(?!a)"])
    @pytest.mark.parametrize("quantifier", ["*", "+", "?", "{2}", "{2,}", "{2,3}"])
    def test_rejects_every_quantified_assertion(
        self, assertion: str, quantifier: str
    ) -> None:
        assert violation_of(assertion + quantifier).position == len(assertion)


class TestPortablePatternGrammarPositions:
    @pytest.mark.parametrize(("pattern", "position"), POSITIONS_THE_SPECIFICATION_PINS)
    def test_reports_the_position_the_specification_pins(
        self, pattern: str, position: int
    ) -> None:
        assert violation_of(pattern).position == position

    @pytest.mark.parametrize(
        ("pattern", "position"), POSITIONS_FROM_THE_FIRST_OFFENDING_CHARACTER
    )
    def test_reports_the_first_character_of_the_offending_construct(
        self, pattern: str, position: int
    ) -> None:
        assert violation_of(pattern).position == position

    @pytest.mark.parametrize(("pattern", "position"), FIRST_OF_SEVERAL_VIOLATIONS)
    def test_reports_the_leftmost_violation(self, pattern: str, position: int) -> None:
        assert violation_of(pattern).position == position


class TestPortablePatternGrammarStatelessness:
    def test_one_instance_is_reusable_after_a_violation(self) -> None:
        grammar = PortablePatternGrammar()
        with pytest.raises(PortablePatternViolation):
            grammar.check("a*+")

        grammar.check(r"\d{4}")

    def test_one_instance_reports_the_same_violation_every_time(self) -> None:
        grammar = PortablePatternGrammar()
        reported = []
        for _ in range(3):
            with pytest.raises(PortablePatternViolation) as raised:
                grammar.check("(?:a)*+")
            reported.append((raised.value.reason, raised.value.position))

        assert len(set(reported)) == 1

    def test_separate_instances_agree(self) -> None:
        first = violation_of("[a&&b]")
        second = violation_of("[a&&b]")

        assert (first.reason, first.position) == (second.reason, second.position)

    def test_depth_is_forgotten_between_checks(self) -> None:
        grammar = PortablePatternGrammar()
        with pytest.raises(PortablePatternViolation):
            grammar.check(nested("(", 40))

        grammar.check(nested("(", 32))

    @R10_DEFERRED
    def test_capturing_groups_are_forgotten_after_a_violation(self) -> None:
        grammar = PortablePatternGrammar()
        with pytest.raises(PortablePatternViolation):
            grammar.check("()" * 1001)

        grammar.check("()" * 1000)

    def test_capturing_groups_are_not_accumulated_between_checks(self) -> None:
        grammar = PortablePatternGrammar()
        for _ in range(3):
            grammar.check("()" * 600)

        grammar.check("()" * 600)


class TestPortablePatternGrammarNesting:
    @pytest.mark.parametrize("opener", ["(", "(?:", "(?=", "(?!"])
    def test_accepts_thirty_two_levels_of_every_group_kind(self, opener: str) -> None:
        PortablePatternGrammar().check(nested(opener, 32))

    @pytest.mark.parametrize("opener", ["(", "(?:", "(?=", "(?!"])
    def test_rejects_thirty_three_levels_of_every_group_kind(self, opener: str) -> None:
        assert violation_of(nested(opener, 33)).position == 32 * len(opener)

    def test_counts_every_group_kind_together(self) -> None:
        openers = ("(", "(?:", "(?=", "(?!")
        mixed = "".join(openers[level % 4] for level in range(32))
        accepted = mixed + "a" + ")" * 32
        rejected = mixed + "(" + "a" + ")" * 33

        PortablePatternGrammar().check(accepted)
        assert violation_of(rejected).position == len(mixed)

    def test_accepts_thirty_two_levels_with_content_at_every_depth(self) -> None:
        pattern = "(?:a" * 32 + ")" * 32

        PortablePatternGrammar().check(pattern)

    def test_siblings_do_not_accumulate_depth(self) -> None:
        PortablePatternGrammar().check("(a)" * 1000)

    def test_nesting_is_released_when_a_group_closes(self) -> None:
        pattern = nested("(", 32) + nested("(", 32, "b")

        PortablePatternGrammar().check(pattern)

    def test_a_group_beside_a_full_stack_exceeds_the_limit(self) -> None:
        pattern = nested("(", 32, "(a)(b)")

        assert violation_of(pattern).position == 32

    def test_accepts_thirty_two_levels_of_quantified_groups(self) -> None:
        pattern = "(?:" * 32 + "a" + ")*" * 32

        PortablePatternGrammar().check(pattern)

    @pytest.mark.parametrize("opener", ["(", "(?:", "(?=", "(?!"])
    def test_rejects_a_hundred_thousand_levels_without_recursing(
        self, opener: str
    ) -> None:
        pattern = nested(opener, DEEP_LEVELS)

        assert violation_of(pattern).position == 32 * len(opener)

    def test_rejects_a_hundred_thousand_unclosed_levels_at_the_limit(self) -> None:
        assert violation_of("(" * DEEP_LEVELS).position == 32

    @settings(max_examples=60, deadline=None)
    @given(depth=st.integers(MAX_GROUP_DEPTH + 1, 400))
    def test_rejects_every_depth_above_the_limit_at_the_thirty_third_opener(
        self, depth: int
    ) -> None:
        assert violation_of(nested("(", depth)).position == MAX_GROUP_DEPTH

    @settings(max_examples=60, deadline=None)
    @given(depth=st.integers(0, MAX_GROUP_DEPTH))
    def test_accepts_every_depth_up_to_the_limit(self, depth: int) -> None:
        PortablePatternGrammar().check(nested("(?:", depth))


class TestPortablePatternGrammarRepetitionLimit:
    @pytest.mark.parametrize(
        "pattern",
        [
            "a{1000}",
            "a{0,1000}",
            "a{1000,}",
            "a{1000,1000}",
            "a{1,1000}?",
            "a{0001}",
            "a{0000}",
            "a{0001,0002}",
            "a{0,0}",
            "a{0}",
        ],
    )
    def test_accepts_counts_up_to_the_limit_with_up_to_four_digits(
        self, pattern: str
    ) -> None:
        PortablePatternGrammar().check(pattern)

    @pytest.mark.parametrize(
        "pattern",
        [
            "a{1001}",
            "a{1001,}",
            "a{0,1001}",
            "a{1000,999}",
            "a{01000}",
            "a{00001}",
            "a{0,01000}",
            "a{10000}",
            "a{99999999999}",
            "a{4294967295}",
        ],
    )
    def test_rejects_counts_above_the_limit_or_with_five_digits(
        self, pattern: str
    ) -> None:
        assert violation_of(pattern).position == 1

    @settings(max_examples=80, deadline=None)
    @given(count=st.integers(MAX_REPETITION_COUNT + 1, 99_999))
    def test_rejects_every_count_above_the_limit(self, count: int) -> None:
        assert violation_of(f"a{{{count}}}").position == 1

    @settings(max_examples=80, deadline=None)
    @given(count=st.integers(0, MAX_REPETITION_COUNT))
    def test_accepts_every_count_up_to_the_limit(self, count: int) -> None:
        pattern = f"a{{{count}}}"

        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    @settings(max_examples=80, deadline=None)
    @given(
        low=st.integers(1, MAX_REPETITION_COUNT),
        gap=st.integers(1, MAX_REPETITION_COUNT),
    )
    def test_rejects_every_range_whose_lower_bound_exceeds_the_upper(
        self, low: int, gap: int
    ) -> None:
        high = max(low - gap, 0)

        assert violation_of(f"a{{{low},{high}}}").position == 1


class TestPortablePatternGrammarCapturingGroupLimit:
    @settings(max_examples=40, deadline=None)
    @given(count=st.integers(0, MAX_CAPTURING_GROUPS))
    def test_accepts_every_capture_count_up_to_the_limit(self, count: int) -> None:
        pattern = "()" * count

        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    @R10_DEFERRED
    @settings(max_examples=40, deadline=None)
    @given(count=st.integers(MAX_CAPTURING_GROUPS + 1, 3_000))
    def test_rejects_every_capture_count_above_the_limit_at_the_next_opener(
        self, count: int
    ) -> None:
        assert violation_of("()" * count).position == 2 * MAX_CAPTURING_GROUPS

    @settings(max_examples=40, deadline=None)
    @given(
        openers=st.lists(st.sampled_from(("(?:", "(?=", "(?!")), max_size=300),
        captures_first=st.booleans(),
    )
    def test_does_not_count_non_capturing_or_lookahead_groups(
        self, openers: list[str], captures_first: bool
    ) -> None:
        captures = "()" * MAX_CAPTURING_GROUPS
        others = "".join(opener + ")" for opener in openers)
        pattern = captures + others if captures_first else others + captures

        PortablePatternGrammar().check(pattern)


class TestPortablePatternGrammarScale:
    @pytest.mark.parametrize("pattern", FLAT_PATTERNS)
    def test_accepts_a_very_long_flat_pattern_in_linear_time(
        self, pattern: str
    ) -> None:
        assert seconds_to_check(pattern) < LINEAR_TIME_BUDGET_SECONDS

    @pytest.mark.parametrize(("pattern", "position"), LONG_REJECTIONS)
    def test_rejects_a_very_long_pattern_at_the_right_place_in_linear_time(
        self, pattern: str, position: int
    ) -> None:
        assert violation_of(pattern).position == position
        assert seconds_to_reject(pattern) < LINEAR_TIME_BUDGET_SECONDS


class TestPortablePatternGrammarProperties:
    @settings(max_examples=300, deadline=None)
    @given(pattern=PATTERNS)
    def test_accepts_every_generated_pattern_and_compiles_it_natively(
        self, pattern: str
    ) -> None:
        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    @settings(max_examples=200, deadline=None)
    @given(pattern=PATTERNS)
    def test_rejects_a_surplus_closing_parenthesis_after_any_valid_pattern(
        self, pattern: str
    ) -> None:
        assert violation_of(pattern + ")").position == len(pattern)

    @settings(max_examples=200, deadline=None)
    @given(pattern=PATTERNS)
    def test_rejects_a_group_left_open_before_any_valid_pattern(
        self, pattern: str
    ) -> None:
        assert violation_of("(" + pattern).position == len(pattern) + 1

    @settings(max_examples=200, deadline=None)
    @given(pattern=PATTERNS)
    def test_rejects_a_quantifier_before_any_valid_pattern(self, pattern: str) -> None:
        assert violation_of("*" + pattern).position == 0

    @settings(max_examples=200, deadline=None)
    @given(pattern=PATTERNS, tail=st.sampled_from(["]", "}", "{", "\\"]))
    def test_rejects_a_stray_character_after_any_valid_pattern(
        self, pattern: str, tail: str
    ) -> None:
        assert violation_of(pattern + tail).position == len(pattern)

    @settings(max_examples=200, deadline=None)
    @given(pattern=PATTERNS, tail=st.sampled_from(["(?i)", "(?<y>a)", "(?P<y>a)"]))
    def test_rejects_an_unsupported_group_after_any_valid_pattern(
        self, pattern: str, tail: str
    ) -> None:
        assert violation_of(pattern + tail).position == len(pattern)

    @settings(max_examples=200, deadline=None)
    @given(atom=ATOMS, quantifier=QUANTIFIERS)
    def test_rejects_a_possessive_marker_after_any_quantified_atom(
        self, atom: str, quantifier: str
    ) -> None:
        assert violation_of(atom + quantifier + "+").position == len(atom + quantifier)

    @settings(max_examples=200, deadline=None)
    @given(
        assertion=st.one_of(
            ASSERTIONS,
            st.builds(
                lambda opener, inner: f"{opener}{inner})",
                st.sampled_from(("(?=", "(?!")),
                PATTERNS,
            ),
        ),
        quantifier=QUANTIFIERS,
    )
    def test_rejects_a_quantifier_after_any_assertion(
        self, assertion: str, quantifier: str
    ) -> None:
        assert violation_of(assertion + quantifier).position == len(assertion)

    @settings(max_examples=200, deadline=None)
    @given(
        ends=st.tuples(CLASS_LITERALS, CLASS_LITERALS).filter(
            lambda ends: ends[0] > ends[1]
        )
    )
    def test_rejects_a_class_range_written_backwards(
        self, ends: tuple[str, str]
    ) -> None:
        assert violation_of(f"[{ends[0]}-{ends[1]}]").position == 1

    @settings(max_examples=100, deadline=None)
    @given(digits=HEX_PAIRS)
    def test_accepts_a_hex_escape_in_either_case(self, digits: str) -> None:
        pattern = "\\x" + digits

        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    @settings(max_examples=100, deadline=None)
    @given(digits=UNICODE_DIGITS)
    def test_accepts_a_unicode_escape_outside_the_surrogate_range(
        self, digits: str
    ) -> None:
        pattern = "\\u" + digits

        check(pattern)

        assert compiled_natively(pattern).pattern == pattern

    @settings(max_examples=100, deadline=None)
    @given(digits=SURROGATE_DIGITS)
    def test_rejects_a_unicode_escape_inside_the_surrogate_range(
        self, digits: str
    ) -> None:
        assert violation_of("ab\\u" + digits).position == 2

    @settings(max_examples=100, deadline=None)
    @given(surrogate=SURROGATE_CHARACTERS, prefix_length=st.integers(0, 20))
    def test_rejects_a_literal_surrogate_where_it_stands(
        self, surrogate: str, prefix_length: int
    ) -> None:
        pattern = "a" * prefix_length + surrogate + "b"

        assert violation_of(pattern).position == prefix_length

    @settings(max_examples=100, deadline=None)
    @given(surrogate=SURROGATE_CHARACTERS)
    def test_rejects_a_literal_surrogate_inside_a_class(self, surrogate: str) -> None:
        assert violation_of("[" + surrogate + "]").position == 1

    @settings(max_examples=100, deadline=None)
    @given(character=LITERALS)
    def test_accepts_any_non_metacharacter_as_a_literal(self, character: str) -> None:
        check(character)

        assert compiled_natively(character).pattern == character

    @settings(max_examples=600, deadline=None)
    @given(text=ARBITRARY_TEXTS)
    def test_either_rejects_cleanly_or_accepts_something_python_compiles(
        self, text: str
    ) -> None:
        try:
            check(text)
        except PortablePatternViolation as violation:
            assert 0 <= violation.position <= len(text)
        else:
            compiled_natively(text)

    @settings(max_examples=300, deadline=None)
    @given(text=st.text(max_size=12))
    def test_never_raises_anything_but_a_violation_for_arbitrary_text(
        self, text: str
    ) -> None:
        try:
            check(text)
        except PortablePatternViolation as violation:
            assert 0 <= violation.position <= len(text)
