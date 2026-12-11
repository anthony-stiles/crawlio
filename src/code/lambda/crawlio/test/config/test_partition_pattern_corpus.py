import json
import os
import re
import warnings
from pathlib import Path

import pytest
from crawlio.config.errors import ConfigError
from crawlio.config.loader import ConfigLoader

from .partition_pattern_corpus import CorpusEntry, PartitionPatternCorpus

FIXTURES_DIRECTORY_NAME = "shared-fixtures"
WRITE_ENVIRONMENT_VARIABLE = "CRAWLIO_WRITE_PATTERN_CORPUS"
PATTERN_PATH = "defaults.partitionKeys[0].pattern"
ORIGIN = re.compile(r"(grammar|mutation):[a-z]+(-[a-z]+)*")
HIGH_THEN_LOW_SURROGATE = re.compile("[\ud800-\udbff][\udc00-\udfff]")
MINIMUM_ENTRIES = 300
MAXIMUM_ENTRIES = 800
MINIMUM_ACCEPTED = 120
MINIMUM_REJECTED = 150
MAXIMUM_GROUP_DEPTH = 32
REQUIRED_GRAMMAR_KINDS = (
    "literal",
    "dot",
    "escape-class",
    "escape-control",
    "escape-hex",
    "escape-unicode",
    "escape-metacharacter",
    "class-literal",
    "class-negated",
    "class-range",
    "class-escape",
    "quantifier",
    "quantifier-bound",
    "group",
    "alternation",
    "assertion",
    "sequence",
    "nesting",
)
REQUIRED_MUTATION_KINDS = (
    "quantified-assertion",
    "dangling-quantifier",
    "possessive-quantifier",
    "double-quantifier",
    "lone-brace",
    "lone-bracket",
    "repetition-bound",
    "unterminated-class",
    "unterminated-group",
    "unbalanced-close",
    "empty-class",
    "range-order",
    "class-hyphen",
    "class-caret",
    "class-bracket",
    "class-set-operator",
    "class-escape",
    "escaped-hyphen-outside-class",
    "unsupported-escape",
    "malformed-hex-escape",
    "surrogate-escape",
    "lone-surrogate-literal",
    "group-opener",
    "backreference",
    "property-escape",
    "input-anchor-escape",
    "group-nesting",
)


def find_repository_root() -> Path:
    for directory in Path(__file__).resolve().parents:
        if (directory / FIXTURES_DIRECTORY_NAME).is_dir():
            return directory

    raise FileNotFoundError(f"no {FIXTURES_DIRECTORY_NAME} directory above {__file__}")


CORPUS_PATH = (
    find_repository_root() / FIXTURES_DIRECTORY_NAME / "partition-patterns/corpus.json"
)
ENTRIES = PartitionPatternCorpus().entries()
ACCEPTED_ENTRIES = tuple(entry for entry in ENTRIES if entry.accepted)
REJECTED_ENTRIES = tuple(entry for entry in ENTRIES if not entry.accepted)


def entry_cases(entries: tuple[CorpusEntry, ...]) -> list[object]:
    return [
        pytest.param(entry, id=f"{index:03d}-{entry.origin}")
        for index, entry in enumerate(entries)
    ]


def kinds_of(prefix: str) -> set[str]:
    return {
        entry.origin.removeprefix(prefix)
        for entry in ENTRIES
        if entry.origin.startswith(prefix)
    }


def document_with(pattern: str) -> str:
    return json.dumps(
        {
            "version": 1,
            "deployment": "example-dev",
            "defaults": {
                "database": "example_lake",
                "partitionKeys": [
                    {"name": "dt", "segment": "dt={value}", "pattern": pattern}
                ],
            },
            "tables": [
                {
                    "name": "inventory",
                    "location": "s3://example-lake/lake/inventory/",
                    "format": {"type": "parquet"},
                }
            ],
        }
    )


@pytest.fixture(scope="module", autouse=True)
def regenerated_corpus() -> None:
    if os.environ.get(WRITE_ENVIRONMENT_VARIABLE) == "1":
        CORPUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        CORPUS_PATH.write_text(
            PartitionPatternCorpus().render(), encoding="utf-8", newline="\n"
        )


class TestCommittedCorpus:
    def test_file_equals_the_generator_output_byte_for_byte(self) -> None:
        assert CORPUS_PATH.read_bytes() == PartitionPatternCorpus().render().encode(
            "ascii"
        )

    def test_file_lists_every_generated_entry_in_order(self) -> None:
        document = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))

        assert document["version"] == 1
        assert [
            (listed["pattern"], listed["accepted"], listed["origin"])
            for listed in document["patterns"]
        ] == [(entry.pattern, entry.accepted, entry.origin) for entry in ENTRIES]

    def test_file_is_plain_ascii_ending_in_one_newline(self) -> None:
        content = CORPUS_PATH.read_bytes()

        assert content.isascii()
        assert content.endswith(b"}\n")

    def test_generator_is_deterministic(self) -> None:
        assert PartitionPatternCorpus().entries() == PartitionPatternCorpus().entries()


class TestCorpusShape:
    def test_size_is_within_bounds(self) -> None:
        assert MINIMUM_ENTRIES <= len(ENTRIES) <= MAXIMUM_ENTRIES

    def test_enough_patterns_are_accepted(self) -> None:
        assert len(ACCEPTED_ENTRIES) >= MINIMUM_ACCEPTED

    def test_enough_patterns_are_rejected(self) -> None:
        assert len(REJECTED_ENTRIES) >= MINIMUM_REJECTED

    def test_no_pattern_is_listed_twice(self) -> None:
        patterns = [entry.pattern for entry in ENTRIES]

        assert len(patterns) == len(set(patterns))

    @pytest.mark.parametrize("entry", entry_cases(ENTRIES))
    def test_origin_names_a_kind(self, entry: CorpusEntry) -> None:
        assert ORIGIN.fullmatch(entry.origin)

    @pytest.mark.parametrize("entry", entry_cases(ENTRIES))
    def test_verdict_follows_the_origin(self, entry: CorpusEntry) -> None:
        assert entry.accepted == entry.origin.startswith("grammar:")

    @pytest.mark.parametrize("entry", entry_cases(ENTRIES))
    def test_pattern_survives_a_json_round_trip(self, entry: CorpusEntry) -> None:
        assert json.loads(json.dumps(entry.pattern)) == entry.pattern
        assert not HIGH_THEN_LOW_SURROGATE.search(entry.pattern)

    @pytest.mark.parametrize("kind", REQUIRED_GRAMMAR_KINDS)
    def test_every_required_grammar_kind_is_used(self, kind: str) -> None:
        assert kind in kinds_of("grammar:")

    @pytest.mark.parametrize("kind", REQUIRED_MUTATION_KINDS)
    def test_every_required_mutation_kind_is_used(self, kind: str) -> None:
        assert kind in kinds_of("mutation:")

    def test_nesting_is_pinned_on_both_sides_of_the_limit(self) -> None:
        accepted = {entry.pattern for entry in ACCEPTED_ENTRIES}
        rejected = {entry.pattern for entry in REJECTED_ENTRIES}
        limit = MAXIMUM_GROUP_DEPTH

        assert "(" * limit + "a" + ")" * limit in accepted
        assert "(" * (limit + 1) + "a" + ")" * (limit + 1) in rejected

    @pytest.mark.parametrize(
        "pattern",
        [
            "a*+",
            "a{,3}",
            "(?<y>a)",
            "[]",
            "[a&&b]",
            "]",
            "^*",
            "abc\ud800",
            r"\A",
            "[!-&&]",
            "[&&-z]",
            r"[\&&]",
            "[a^]",
        ],
    )
    def test_representative_violations_are_listed_as_rejected(
        self, pattern: str
    ) -> None:
        assert pattern in {entry.pattern for entry in REJECTED_ENTRIES}

    @pytest.mark.parametrize(
        "pattern", [r"[\||]", r"[|\|]", r"[a\^]", "()*", "(?:)+", "[&|~]"]
    )
    def test_representative_acceptances_are_listed_as_accepted(
        self, pattern: str
    ) -> None:
        assert pattern in {entry.pattern for entry in ACCEPTED_ENTRIES}

    def test_no_pattern_is_empty(self) -> None:
        assert all(entry.pattern for entry in ENTRIES)


class TestCorpusVerdictsThroughTheConfigLoader:
    @pytest.mark.parametrize("entry", entry_cases(ACCEPTED_ENTRIES))
    def test_accepted_pattern_is_parsed(self, entry: CorpusEntry) -> None:
        config = ConfigLoader().parse(document_with(entry.pattern))

        partition_keys = config.defaults.partition_keys
        assert partition_keys is not None
        assert partition_keys[0].pattern == entry.pattern

    @pytest.mark.parametrize("entry", entry_cases(REJECTED_ENTRIES))
    def test_rejected_pattern_is_reported_once_at_the_pattern(
        self, entry: CorpusEntry
    ) -> None:
        with pytest.raises(ConfigError) as raised:
            ConfigLoader().parse(document_with(entry.pattern))

        assert [problem.path for problem in raised.value.problems] == [PATTERN_PATH]


class TestAcceptedCorpusPatternsCompileNatively:
    @pytest.mark.parametrize("entry", entry_cases(ACCEPTED_ENTRIES))
    def test_pattern_compiles_without_an_error_or_a_warning(
        self, entry: CorpusEntry
    ) -> None:
        re.purge()
        with warnings.catch_warnings():
            warnings.simplefilter("error")

            compiled = re.compile(entry.pattern, re.ASCII)

        assert compiled.pattern == entry.pattern
