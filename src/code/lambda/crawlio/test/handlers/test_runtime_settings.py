import logging
import os
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import FrozenInstanceError
from operator import attrgetter
from pathlib import Path
from types import MappingProxyType

import pytest
from crawlio.domain.identity import ObjectKey
from crawlio.domain.layout import S3Location
from crawlio.handlers.settings import (
    ARCHIVE_URI_VARIABLE,
    CONFIG_URI_VARIABLE,
    DRY_RUN_VARIABLE,
    LOG_LEVEL_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    STATE_TABLE_VARIABLE,
    LogLevel,
    RuntimeSettings,
    RuntimeSettingsError,
)
from hypothesis import example, given
from hypothesis import strategies as st

BUCKET = "example-lake"
CONFIG_KEY = "config/crawlio.config.json"
ARCHIVE_PREFIX = "crawlio-archive/"
COMPLETE_ENVIRONMENT: Mapping[str, str] = MappingProxyType(
    {
        "CRAWLIO_CONFIG_URI": f"s3://{BUCKET}/{CONFIG_KEY}",
        "CRAWLIO_STATE_TABLE": "crawlio-state",
        "CRAWLIO_OBJECTS_TABLE": "crawlio-objects",
        "CRAWLIO_ARCHIVE_URI": f"s3://{BUCKET}/{ARCHIVE_PREFIX}",
    }
)
ALL_VARIABLES = (
    CONFIG_URI_VARIABLE,
    STATE_TABLE_VARIABLE,
    OBJECTS_TABLE_VARIABLE,
    ARCHIVE_URI_VARIABLE,
    DRY_RUN_VARIABLE,
    LOG_LEVEL_VARIABLE,
)
REQUIRED_VARIABLES = ALL_VARIABLES[:4]
OPTIONAL_VARIABLES = ALL_VARIABLES[4:]
BROKEN_VALUES = {
    CONFIG_URI_VARIABLE: f"s3://{BUCKET}",
    STATE_TABLE_VARIABLE: "ab",
    OBJECTS_TABLE_VARIABLE: "bad name",
    ARCHIVE_URI_VARIABLE: "file:///archive/",
    DRY_RUN_VARIABLE: "maybe",
    LOG_LEVEL_VARIABLE: "LOUD",
}
WORKING_VALUES = {
    **COMPLETE_ENVIRONMENT,
    DRY_RUN_VARIABLE: "true",
    LOG_LEVEL_VARIABLE: "debug",
}
BLANK_VALUES = [
    "",
    " ",
    "\t",
    " \n ",
    "\r\n",
    "\x0b",
    "\u00a0",
    "\u2003",
    "\u3000",
]
LINE_BREAKS = ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"]
TABLE_NAME_PATTERN = r"[A-Za-z0-9_.-]{3,255}"
TABLE_NAME_ALPHABET = "abcXYZ019_.-"
UNSUPPORTED_TABLE_NAME_CHARACTERS = " /:\n\t\u00e9"
LONGEST_TABLE_NAME = "t" * 255
TABLE_VARIABLES = [
    pytest.param(STATE_TABLE_VARIABLE, attrgetter("state_table"), id="state-table"),
    pytest.param(
        OBJECTS_TABLE_VARIABLE, attrgetter("objects_table"), id="objects-table"
    ),
]
BUCKET_NAMES = st.from_regex(
    r"lake-([a-z0-9]{1,8}\.){0,2}[a-z0-9]{0,7}[0-9]", fullmatch=True
)
OBJECT_KEYS = st.from_regex(
    r"([a-z0-9_.=-]{1,8}/){0,3}[a-z0-9_.=-]{1,10}", fullmatch=True
)
PREFIXES = st.from_regex(r"([a-z0-9_.=-]{1,8}/){0,4}", fullmatch=True)
LOCAL_PATHS = st.from_regex(r"[A-Za-z0-9_./-]{1,40}", fullmatch=True)
VALID_TABLE_NAMES = st.from_regex(TABLE_NAME_PATTERN, fullmatch=True)
INVALID_TABLE_NAMES = st.text(
    alphabet=TABLE_NAME_ALPHABET + UNSUPPORTED_TABLE_NAME_CHARACTERS, max_size=300
).filter(
    lambda text: (
        bool(text.strip()) and re.fullmatch(TABLE_NAME_PATTERN, text, re.ASCII) is None
    )
)
ARBITRARY_TEXT = st.text(st.characters(exclude_categories=()), max_size=40)
ARBITRARY_ENVIRONMENTS = st.fixed_dictionaries(
    {
        name: st.one_of(st.just(WORKING_VALUES[name]), ARBITRARY_TEXT)
        for name in REQUIRED_VARIABLES
    },
    optional={
        name: st.one_of(st.just(WORKING_VALUES[name]), ARBITRARY_TEXT)
        for name in OPTIONAL_VARIABLES
    },
)
FAILING_ENVIRONMENTS = st.builds(
    lambda environment, name: {**environment, name: BROKEN_VALUES[name]},
    ARBITRARY_ENVIRONMENTS,
    st.sampled_from(ALL_VARIABLES),
)


def environment_with(overrides: Mapping[str, str]) -> dict[str, str]:
    return {**COMPLETE_ENVIRONMENT, **overrides}


def environment_without(*variables: str) -> dict[str, str]:
    return {
        name: value
        for name, value in COMPLETE_ENVIRONMENT.items()
        if name not in variables
    }


def damaged_environment(
    missing: Collection[str], invalid: Mapping[str, str]
) -> dict[str, str]:
    return {**environment_without(*missing), **invalid}


def parsed(overrides: Mapping[str, str]) -> RuntimeSettings:
    return RuntimeSettings.from_environment(environment_with(overrides))


def error_for(environment: Mapping[str, str]) -> RuntimeSettingsError:
    with pytest.raises(RuntimeSettingsError) as raised:
        RuntimeSettings.from_environment(environment)

    return raised.value


def problems_of(environment: Mapping[str, str]) -> tuple[str, ...]:
    return error_for(environment).problems


def outcome_of(
    environment: Mapping[str, str],
) -> RuntimeSettings | RuntimeSettingsError:
    try:
        return RuntimeSettings.from_environment(environment)
    except RuntimeSettingsError as error:
        return error


def single_problem_of(environment: Mapping[str, str]) -> str:
    problems = problems_of(environment)
    assert len(problems) == 1

    return problems[0]


def variable_reported_by(problem: str) -> str | None:
    leading_word = problem.partition(" ")[0]

    return leading_word if leading_word in ALL_VARIABLES else None


def variables_reported_by(problems: tuple[str, ...]) -> tuple[str | None, ...]:
    return tuple(variable_reported_by(problem) for problem in problems)


def assign(instance: object, field_name: str, new_value: object) -> None:
    setattr(instance, field_name, new_value)


def any_casing_of(word: str) -> st.SearchStrategy[str]:
    return st.tuples(
        *(st.sampled_from((letter.lower(), letter.upper())) for letter in word)
    ).map("".join)


def is_spelling_of(text: str, words: Collection[str]) -> bool:
    folded = {text.lower(), text.upper().lower(), text.casefold()}

    return not folded.isdisjoint(words)


class TestRuntimeSettingsFromACompleteEnvironment:
    def test_reads_every_variable(self) -> None:
        environment = {
            "CRAWLIO_CONFIG_URI": "s3://example-lake/config/crawlio.config.json",
            "CRAWLIO_STATE_TABLE": "crawlio-state",
            "CRAWLIO_OBJECTS_TABLE": "crawlio-objects",
            "CRAWLIO_ARCHIVE_URI": "s3://example-lake/crawlio-archive/",
            "CRAWLIO_DRY_RUN": "true",
            "CRAWLIO_LOG_LEVEL": "debug",
        }

        settings = RuntimeSettings.from_environment(environment)

        assert settings == RuntimeSettings(
            config_location=ObjectKey(BUCKET, CONFIG_KEY),
            state_table="crawlio-state",
            objects_table="crawlio-objects",
            archive=S3Location(BUCKET, ARCHIVE_PREFIX),
            dry_run=True,
            log_level=LogLevel.DEBUG,
        )

    def test_reads_a_config_object_in_s3(self) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.config_location == ObjectKey(BUCKET, CONFIG_KEY)

    def test_reads_a_config_file_in_the_bundle(self) -> None:
        settings = parsed({CONFIG_URI_VARIABLE: "bundle/crawlio.config.json"})

        assert settings.config_location == Path("bundle/crawlio.config.json")

    def test_reads_the_archive_location(self) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.archive == S3Location(BUCKET, ARCHIVE_PREFIX)

    def test_reads_both_table_names(self) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.state_table == "crawlio-state"
        assert settings.objects_table == "crawlio-objects"

    def test_dry_run_is_off_when_not_given(self) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.dry_run is False

    def test_log_level_is_info_when_not_given(self) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.log_level is LogLevel.INFO

    def test_ignores_unrelated_variables(self) -> None:
        unrelated = {
            "AWS_REGION": "us-east-1",
            "AWS_LAMBDA_FUNCTION_NAME": "crawlio-ingest",
            "PATH": "/usr/local/bin:/usr/bin",
        }

        settings = RuntimeSettings.from_environment(environment_with(unrelated))

        assert settings == RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

    def test_ignores_unknown_crawlio_variables_even_when_they_look_invalid(
        self,
    ) -> None:
        unknown = {
            "CRAWLIO_RETRY_LIMIT": "many",
            "CRAWLIO_DRY_RUN_REASON": "",
            "CRAWLIO_LOG_LEVELS": "LOUD",
        }

        settings = RuntimeSettings.from_environment(environment_with(unknown))

        assert settings == RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

    def test_reads_only_the_mapping_it_is_given(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(DRY_RUN_VARIABLE, "true")
        monkeypatch.setenv(CONFIG_URI_VARIABLE, "s3://other-lake/other.json")

        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        assert settings.dry_run is False
        assert settings.config_location == ObjectKey(BUCKET, CONFIG_KEY)

    def test_reads_the_environment_of_the_running_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, value in COMPLETE_ENVIRONMENT.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv(DRY_RUN_VARIABLE, "true")
        monkeypatch.delenv(LOG_LEVEL_VARIABLE, raising=False)

        settings = RuntimeSettings.from_environment(os.environ)

        assert settings.config_location == ObjectKey(BUCKET, CONFIG_KEY)
        assert settings.dry_run is True
        assert settings.log_level is LogLevel.INFO


class TestRequiredVariables:
    @pytest.mark.parametrize("variable", REQUIRED_VARIABLES)
    def test_reports_a_missing_variable_by_name(self, variable: str) -> None:
        problem = single_problem_of(environment_without(variable))

        assert variable in problem

    @pytest.mark.parametrize("blank", BLANK_VALUES)
    @pytest.mark.parametrize("variable", REQUIRED_VARIABLES)
    def test_treats_a_blank_value_as_missing(self, variable: str, blank: str) -> None:
        problem = single_problem_of(environment_with({variable: blank}))

        assert problem == single_problem_of(environment_without(variable))

    def test_reports_every_blank_variable_once_like_an_empty_environment(self) -> None:
        blanks = dict.fromkeys(REQUIRED_VARIABLES, " ")

        problems = problems_of(blanks)

        assert problems == problems_of({})
        assert len(problems) == len(REQUIRED_VARIABLES)

    def test_reports_every_missing_variable_in_variable_order(self) -> None:
        environment = environment_without(ARCHIVE_URI_VARIABLE, STATE_TABLE_VARIABLE)

        problems = problems_of(environment)

        assert variables_reported_by(problems) == (
            STATE_TABLE_VARIABLE,
            ARCHIVE_URI_VARIABLE,
        )


class TestConfigUri:
    @pytest.mark.parametrize(
        ("uri", "expected_location"),
        [
            pytest.param(
                "s3://example-lake/config/crawlio.config.json",
                ObjectKey("example-lake", "config/crawlio.config.json"),
                id="s3-object-in-a-folder",
            ),
            pytest.param(
                "s3://example-lake/crawlio.config.json",
                ObjectKey("example-lake", "crawlio.config.json"),
                id="s3-object-at-the-bucket-root",
            ),
            pytest.param(
                "crawlio.config.json",
                Path("crawlio.config.json"),
                id="bare-file-name",
            ),
            pytest.param(
                "config/crawlio.config.json",
                Path("config/crawlio.config.json"),
                id="relative-path",
            ),
            pytest.param(
                "/var/task/crawlio.config.json",
                Path("/var/task/crawlio.config.json"),
                id="absolute-path",
            ),
            pytest.param(
                "s3-config.json",
                Path("s3-config.json"),
                id="file-name-that-only-starts-like-s3",
            ),
        ],
    )
    def test_reads_an_s3_object_or_a_local_path(
        self, uri: str, expected_location: ObjectKey | Path
    ) -> None:
        settings = parsed({CONFIG_URI_VARIABLE: uri})

        assert settings.config_location == expected_location

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param("s3://", id="nothing-after-the-scheme"),
            pytest.param("s3://example-lake", id="no-key-and-no-slash"),
            pytest.param("s3://example-lake/", id="empty-key"),
            pytest.param("s3://example-lake/config/", id="key-ending-in-a-slash"),
            pytest.param("s3:///crawlio.config.json", id="no-bucket"),
            pytest.param("s3://example-lake/ ", id="blank-key"),
            pytest.param("s3:// /crawlio.config.json", id="blank-bucket"),
        ],
    )
    def test_rejects_an_s3_uri_that_does_not_name_an_object(self, uri: str) -> None:
        problem = single_problem_of(environment_with({CONFIG_URI_VARIABLE: uri}))

        assert CONFIG_URI_VARIABLE in problem
        assert repr(uri) in problem

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param(
                "S3://example-lake/crawlio.config.json", id="uppercase-scheme"
            ),
            pytest.param("s3:/example-lake/crawlio.config.json", id="single-slash"),
            pytest.param("https://example-lake/crawlio.config.json", id="https-scheme"),
        ],
    )
    def test_treats_anything_without_the_exact_s3_scheme_as_a_local_path(
        self, uri: str
    ) -> None:
        settings = parsed({CONFIG_URI_VARIABLE: uri})

        assert settings.config_location == Path(uri)

    @given(BUCKET_NAMES, OBJECT_KEYS)
    def test_any_s3_object_uri_names_its_bucket_and_key(
        self, bucket: str, key: str
    ) -> None:
        settings = parsed({CONFIG_URI_VARIABLE: f"s3://{bucket}/{key}"})

        assert settings.config_location == ObjectKey(bucket, key)

    @given(LOCAL_PATHS)
    def test_any_other_text_is_a_local_path(self, text: str) -> None:
        settings = parsed({CONFIG_URI_VARIABLE: text})

        assert settings.config_location == Path(text)


class TestTableNames:
    @pytest.mark.parametrize(("variable", "read_table"), TABLE_VARIABLES)
    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("abc", id="shortest"),
            pytest.param(LONGEST_TABLE_NAME, id="longest"),
            pytest.param("crawlio-state", id="hyphenated"),
            pytest.param("Crawlio_State.v1-2", id="every-allowed-punctuation"),
            pytest.param("123", id="digits-only"),
        ],
    )
    def test_accepts_names_within_the_dynamodb_rules(
        self,
        variable: str,
        read_table: Callable[[RuntimeSettings], str],
        name: str,
    ) -> None:
        settings = parsed({variable: name})

        assert read_table(settings) == name

    @pytest.mark.parametrize("variable", [STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE])
    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("ab", id="too-short"),
            pytest.param("a" * 256, id="too-long"),
            pytest.param("crawlio state", id="space-inside"),
            pytest.param(" crawlio-state", id="leading-space"),
            pytest.param("crawlio-state ", id="trailing-space"),
            pytest.param("crawlio-state\n", id="trailing-newline"),
            pytest.param("crawlio/state", id="slash"),
            pytest.param("crawlio:state", id="colon"),
            pytest.param("crawlio$state", id="dollar"),
            pytest.param("crawlio\x00state", id="nul-character"),
            pytest.param("crawlio-st\u00e1te", id="non-ascii-letter"),
            pytest.param("\u0661\u0662\u0663", id="non-ascii-digits"),
        ],
    )
    def test_rejects_names_outside_the_dynamodb_rules(
        self, variable: str, name: str
    ) -> None:
        problem = single_problem_of(environment_with({variable: name}))

        assert variable in problem
        assert repr(name) in problem

    @pytest.mark.parametrize(("variable", "read_table"), TABLE_VARIABLES)
    @given(name=VALID_TABLE_NAMES)
    def test_any_valid_name_is_kept_unchanged(
        self,
        variable: str,
        read_table: Callable[[RuntimeSettings], str],
        name: str,
    ) -> None:
        settings = parsed({variable: name})

        assert read_table(settings) == name

    @pytest.mark.parametrize("variable", [STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE])
    @given(name=INVALID_TABLE_NAMES)
    def test_any_invalid_name_is_reported_with_its_value(
        self, variable: str, name: str
    ) -> None:
        problem = single_problem_of(environment_with({variable: name}))

        assert variable in problem
        assert repr(name) in problem


class TestArchiveUri:
    @pytest.mark.parametrize(
        ("uri", "expected_archive"),
        [
            pytest.param(
                "s3://example-lake/archive/",
                S3Location("example-lake", "archive/"),
                id="prefix-with-trailing-slash",
            ),
            pytest.param(
                "s3://example-lake/archive",
                S3Location("example-lake", "archive/"),
                id="prefix-without-trailing-slash",
            ),
            pytest.param(
                "s3://example-lake/crawlio/prod/archive",
                S3Location("example-lake", "crawlio/prod/archive/"),
                id="nested-prefix-without-trailing-slash",
            ),
            pytest.param(
                "s3://example-lake/",
                S3Location("example-lake", ""),
                id="empty-prefix",
            ),
            pytest.param(
                "s3://example-lake",
                S3Location("example-lake", ""),
                id="bucket-only",
            ),
        ],
    )
    def test_reads_a_bucket_and_normalised_prefix(
        self, uri: str, expected_archive: S3Location
    ) -> None:
        settings = parsed({ARCHIVE_URI_VARIABLE: uri})

        assert settings.archive == expected_archive

    @pytest.mark.parametrize(
        "uri",
        [
            pytest.param("example-lake/archive/", id="no-scheme"),
            pytest.param("/var/task/archive/", id="local-path"),
            pytest.param("file:///archive/", id="file-scheme"),
            pytest.param("https://example-lake/archive/", id="https-scheme"),
            pytest.param("S3://example-lake/archive/", id="uppercase-scheme"),
            pytest.param("s3://", id="nothing-after-the-scheme"),
            pytest.param("s3:///archive/", id="no-bucket"),
            pytest.param("s3:// /archive/", id="blank-bucket"),
            pytest.param("s3://   ", id="only-blanks-after-the-scheme"),
            pytest.param("s3://\t/archive/", id="tab-as-bucket"),
            pytest.param("s3://example-lake /archive/", id="space-in-the-bucket"),
            pytest.param("s3://example-lake\n/archive/", id="newline-in-the-bucket"),
        ],
    )
    def test_rejects_anything_that_is_not_an_s3_location(self, uri: str) -> None:
        problem = single_problem_of(environment_with({ARCHIVE_URI_VARIABLE: uri}))

        assert ARCHIVE_URI_VARIABLE in problem
        assert repr(uri) in problem

    @given(BUCKET_NAMES, PREFIXES)
    def test_any_bucket_and_prefix_round_trip(self, bucket: str, prefix: str) -> None:
        uri = f"s3://{bucket}/{prefix}"

        settings = parsed({ARCHIVE_URI_VARIABLE: uri})

        assert settings.archive == S3Location(bucket, prefix)
        assert settings.archive.uri == uri


class TestDryRun:
    @pytest.mark.parametrize(
        ("spelling", "expected"),
        [
            pytest.param("true", True, id="true"),
            pytest.param("TRUE", True, id="TRUE"),
            pytest.param("True", True, id="True"),
            pytest.param("tRuE", True, id="tRuE"),
            pytest.param("false", False, id="false"),
            pytest.param("FALSE", False, id="FALSE"),
            pytest.param("False", False, id="False"),
            pytest.param("fAlSe", False, id="fAlSe"),
        ],
    )
    def test_accepts_true_and_false_in_any_case(
        self, spelling: str, expected: bool
    ) -> None:
        settings = parsed({DRY_RUN_VARIABLE: spelling})

        assert settings.dry_run is expected

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("", id="empty"),
            pytest.param(" ", id="blank"),
            pytest.param("1", id="one"),
            pytest.param("0", id="zero"),
            pytest.param("yes", id="yes"),
            pytest.param("no", id="no"),
            pytest.param("y", id="y"),
            pytest.param("t", id="t"),
            pytest.param("on", id="on"),
            pytest.param("off", id="off"),
            pytest.param("enabled", id="enabled"),
            pytest.param(" true", id="leading-space"),
            pytest.param("true ", id="trailing-space"),
            pytest.param("false ", id="false-with-trailing-space"),
            pytest.param("true\n", id="trailing-newline"),
            pytest.param("truee", id="misspelt"),
        ],
    )
    def test_rejects_anything_but_true_or_false(self, value: str) -> None:
        problem = single_problem_of(environment_with({DRY_RUN_VARIABLE: value}))

        assert DRY_RUN_VARIABLE in problem
        assert repr(value) in problem

    @given(any_casing_of("true"))
    def test_any_casing_of_true_turns_dry_run_on(self, spelling: str) -> None:
        settings = parsed({DRY_RUN_VARIABLE: spelling})

        assert settings.dry_run is True

    @given(any_casing_of("false"))
    def test_any_casing_of_false_turns_dry_run_off(self, spelling: str) -> None:
        settings = parsed({DRY_RUN_VARIABLE: spelling})

        assert settings.dry_run is False

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("fal\u017fe", id="long-s-that-uppercases-to-s"),
            pytest.param("\uff54\uff52\uff55\uff45", id="fullwidth-true"),
            pytest.param("tru\u0435", id="cyrillic-e"),
            pytest.param("true\u200b", id="zero-width-space-after"),
            pytest.param("\u200btrue", id="zero-width-space-before"),
            pytest.param("tr\u200due", id="zero-width-joiner-inside"),
            pytest.param("true\x00", id="trailing-nul"),
        ],
    )
    def test_rejects_lookalike_and_invisible_characters(self, value: str) -> None:
        problem = single_problem_of(environment_with({DRY_RUN_VARIABLE: value}))

        assert DRY_RUN_VARIABLE in problem
        assert repr(value) in problem

    @given(st.text().filter(lambda text: not is_spelling_of(text, {"true", "false"})))
    def test_any_other_text_is_rejected(self, value: str) -> None:
        problem = single_problem_of(environment_with({DRY_RUN_VARIABLE: value}))

        assert DRY_RUN_VARIABLE in problem
        assert repr(value) in problem


class TestLogLevel:
    @pytest.mark.parametrize(
        ("spelling", "expected"),
        [
            pytest.param(spelling, level, id=spelling)
            for level in LogLevel
            for spelling in (
                level.value,
                level.value.lower(),
                level.value.capitalize(),
            )
        ],
    )
    def test_accepts_the_standard_names_in_any_case(
        self, spelling: str, expected: LogLevel
    ) -> None:
        settings = parsed({LOG_LEVEL_VARIABLE: spelling})

        assert settings.log_level is expected

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("WARN", id="warn-alias"),
            pytest.param("warn", id="lowercase-warn-alias"),
            pytest.param("FATAL", id="fatal-alias"),
            pytest.param("NOTSET", id="notset"),
            pytest.param("10", id="debug-number"),
            pytest.param("20", id="info-number"),
            pytest.param("0", id="zero"),
            pytest.param("", id="empty"),
            pytest.param(" ", id="blank"),
            pytest.param("TRACE", id="unknown-name"),
            pytest.param("VERBOSE", id="another-unknown-name"),
            pytest.param(" INFO", id="leading-space"),
            pytest.param("INFO ", id="trailing-space"),
            pytest.param("INFO\n", id="trailing-newline"),
            pytest.param("INFO,DEBUG", id="list"),
        ],
    )
    def test_rejects_aliases_numbers_and_unknown_names(self, value: str) -> None:
        problem = single_problem_of(environment_with({LOG_LEVEL_VARIABLE: value}))

        assert LOG_LEVEL_VARIABLE in problem
        assert repr(value) in problem

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("\u0131nfo", id="dotless-i"),
            pytest.param("\u0130NFO", id="dotted-capital-i"),
            pytest.param("WARN\u0130NG", id="dotted-capital-i-inside"),
            pytest.param("\uff29\uff2e\uff26\uff2f", id="fullwidth-info"),
            pytest.param("ERR\u041eR", id="cyrillic-o"),
            pytest.param("info\u200b", id="zero-width-space-after"),
            pytest.param("IN\u200dFO", id="zero-width-joiner-inside"),
            pytest.param("INFO\x00", id="trailing-nul"),
        ],
    )
    def test_rejects_lookalike_and_invisible_characters(self, value: str) -> None:
        problem = single_problem_of(environment_with({LOG_LEVEL_VARIABLE: value}))

        assert LOG_LEVEL_VARIABLE in problem
        assert repr(value) in problem

    @pytest.mark.parametrize(
        ("spelling", "standard_severity"),
        [
            pytest.param("debug", logging.DEBUG, id="debug"),
            pytest.param("INFO", logging.INFO, id="info"),
            pytest.param("Warning", logging.WARNING, id="warning"),
            pytest.param("error", logging.ERROR, id="error"),
            pytest.param("CRITICAL", logging.CRITICAL, id="critical"),
        ],
    )
    def test_configures_a_standard_logger_at_the_matching_severity(
        self, spelling: str, standard_severity: int
    ) -> None:
        settings = parsed({LOG_LEVEL_VARIABLE: spelling})
        logger = logging.Logger("example")

        logger.setLevel(settings.log_level)

        assert logger.level == standard_severity

    @given(
        st.sampled_from(list(LogLevel)).flatmap(
            lambda level: st.tuples(st.just(level), any_casing_of(level.value))
        )
    )
    def test_any_casing_of_a_standard_name_parses(
        self, level_and_spelling: tuple[LogLevel, str]
    ) -> None:
        level, spelling = level_and_spelling

        settings = parsed({LOG_LEVEL_VARIABLE: spelling})

        assert settings.log_level is level

    @given(
        st.text().filter(
            lambda text: not is_spelling_of(text, {level.lower() for level in LogLevel})
        )
    )
    def test_any_other_text_is_rejected(self, value: str) -> None:
        problem = single_problem_of(environment_with({LOG_LEVEL_VARIABLE: value}))

        assert LOG_LEVEL_VARIABLE in problem
        assert repr(value) in problem


class TestEveryProblemAtOnce:
    def test_an_empty_environment_reports_all_four_required_variables_in_order(
        self,
    ) -> None:
        problems = problems_of({})

        assert variables_reported_by(problems) == REQUIRED_VARIABLES

    @pytest.mark.parametrize(
        ("environment", "expected_variables"),
        [
            pytest.param(
                damaged_environment({CONFIG_URI_VARIABLE}, {DRY_RUN_VARIABLE: "yes"}),
                (CONFIG_URI_VARIABLE, DRY_RUN_VARIABLE),
                id="missing-config-and-invalid-dry-run",
            ),
            pytest.param(
                damaged_environment(
                    {ARCHIVE_URI_VARIABLE}, {LOG_LEVEL_VARIABLE: "LOUD"}
                ),
                (ARCHIVE_URI_VARIABLE, LOG_LEVEL_VARIABLE),
                id="missing-archive-and-invalid-log-level",
            ),
            pytest.param(
                damaged_environment(
                    {STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE},
                    {DRY_RUN_VARIABLE: ""},
                ),
                (STATE_TABLE_VARIABLE, OBJECTS_TABLE_VARIABLE, DRY_RUN_VARIABLE),
                id="missing-tables-and-empty-dry-run",
            ),
            pytest.param(
                damaged_environment(
                    {ARCHIVE_URI_VARIABLE},
                    {STATE_TABLE_VARIABLE: "ab", LOG_LEVEL_VARIABLE: "WARN"},
                ),
                (STATE_TABLE_VARIABLE, ARCHIVE_URI_VARIABLE, LOG_LEVEL_VARIABLE),
                id="invalid-table-missing-archive-and-invalid-log-level",
            ),
        ],
    )
    def test_reports_missing_and_invalid_variables_together(
        self,
        environment: Mapping[str, str],
        expected_variables: tuple[str, ...],
    ) -> None:
        problems = problems_of(environment)

        assert variables_reported_by(problems) == expected_variables

    def test_reports_all_six_variables_when_every_one_is_invalid(self) -> None:
        problems = problems_of(environment_with(BROKEN_VALUES))

        assert variables_reported_by(problems) == ALL_VARIABLES

    def test_quotes_each_offending_value_in_its_own_problem(self) -> None:
        problems = problems_of(environment_with(BROKEN_VALUES))

        for problem, variable in zip(problems, ALL_VARIABLES, strict=True):
            assert repr(BROKEN_VALUES[variable]) in problem

    @given(
        broken=st.sets(st.sampled_from(ALL_VARIABLES), min_size=1),
        insertion_order=st.permutations(ALL_VARIABLES),
    )
    def test_reports_problems_in_variable_order_whatever_the_mapping_order(
        self, broken: set[str], insertion_order: list[str]
    ) -> None:
        damaged = environment_with({name: BROKEN_VALUES[name] for name in broken})
        environment = {
            name: damaged[name] for name in insertion_order if name in damaged
        }

        problems = problems_of(environment)

        expected = tuple(name for name in ALL_VARIABLES if name in broken)
        assert variables_reported_by(problems) == expected

    def test_reports_both_optional_variables_when_only_they_are_wrong(self) -> None:
        environment = environment_with(
            {DRY_RUN_VARIABLE: "maybe", LOG_LEVEL_VARIABLE: "LOUD"}
        )

        problems = problems_of(environment)

        assert variables_reported_by(problems) == (
            DRY_RUN_VARIABLE,
            LOG_LEVEL_VARIABLE,
        )

    @pytest.mark.parametrize("line_break", LINE_BREAKS)
    def test_keeps_a_value_with_a_line_break_inside_its_own_problem(
        self, line_break: str
    ) -> None:
        injected = f"INFO{line_break}{STATE_TABLE_VARIABLE} is required"

        error = error_for(environment_with({LOG_LEVEL_VARIABLE: injected}))

        assert len(error.problems) == 1
        assert len(str(error).splitlines()) == 1 + len(error.problems)

    def test_reports_a_value_naming_another_variable_against_its_own_variable(
        self,
    ) -> None:
        environment = environment_with({LOG_LEVEL_VARIABLE: DRY_RUN_VARIABLE})

        problems = problems_of(environment)

        assert variables_reported_by(problems) == (LOG_LEVEL_VARIABLE,)

    def test_message_lists_each_problem_on_its_own_line_after_a_header(self) -> None:
        error = error_for(environment_with(BROKEN_VALUES))

        lines = str(error).splitlines()

        assert lines[1:] == list(error.problems)


class TestAnyEnvironment:
    @given(ARBITRARY_ENVIRONMENTS)
    def test_is_accepted_or_rejected_with_a_runtime_settings_error(
        self, environment: Mapping[str, str]
    ) -> None:
        outcome = outcome_of(environment)

        assert isinstance(outcome, RuntimeSettings | RuntimeSettingsError)

    @given(FAILING_ENVIRONMENTS)
    @example(
        environment_with(
            {
                DRY_RUN_VARIABLE: BROKEN_VALUES[DRY_RUN_VARIABLE],
                LOG_LEVEL_VARIABLE: DRY_RUN_VARIABLE,
            }
        )
    )
    def test_reports_each_failing_variable_once_in_variable_order(
        self, environment: Mapping[str, str]
    ) -> None:
        problems = problems_of(environment)

        reported = variables_reported_by(problems)
        assert None not in reported
        assert list(reported) == sorted(set(reported), key=ALL_VARIABLES.index)


class TestRuntimeSettingsValue:
    @pytest.mark.parametrize(
        ("field_name", "new_value"),
        [
            pytest.param("config_location", Path("other.json"), id="config-location"),
            pytest.param("state_table", "other-state", id="state-table"),
            pytest.param("objects_table", "other-objects", id="objects-table"),
            pytest.param("archive", S3Location("other-lake", ""), id="archive"),
            pytest.param("dry_run", True, id="dry-run"),
            pytest.param("log_level", LogLevel.ERROR, id="log-level"),
        ],
    )
    def test_cannot_be_modified(self, field_name: str, new_value: object) -> None:
        settings = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)

        with pytest.raises(FrozenInstanceError):
            assign(settings, field_name, new_value)

    def test_settings_from_the_same_environment_are_equal(self) -> None:
        first = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)
        second = RuntimeSettings.from_environment(dict(COMPLETE_ENVIRONMENT))

        assert first == second
        assert hash(first) == hash(second)

    def test_settings_from_different_environments_are_not_equal(self) -> None:
        default = RuntimeSettings.from_environment(COMPLETE_ENVIRONMENT)
        dry = parsed({DRY_RUN_VARIABLE: "true"})

        assert default != dry
