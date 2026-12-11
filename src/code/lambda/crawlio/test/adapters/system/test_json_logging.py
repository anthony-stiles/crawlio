import io
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import TracebackType

import pytest
from crawlio.adapters.system.json_logging import JsonLogFormatter, JsonLogging
from crawlio.handlers.aws_runtime import EVENTS_LOGGER_NAME
from crawlio.handlers.settings import LogLevel
from hypothesis import given
from hypothesis import strategies as st

LOGGER_NAME = "crawlio.example"
CORE_KEYS = ["time", "level", "logger", "message"]
CREATED_AT = 1_700_000_000.123
CREATED_AT_TEXT = "2023-11-14T22:13:20.123+00:00"
HALF_HOUR_AHEAD_OF_UTC = "IST-5:30"
IMPOSTOR = "impostor"
STACK_TEXT = 'Stack (most recent call last):\n  File "example.py", line 1, in run'
AWKWARD_MESSAGE = 'line one\nline "two"\r\ttabbed \\ backslash'
INTERNATIONAL_TEXT = "Zürich café 日本語 🚀"
ALL_LEVEL_NAMES = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
ANY_TEXT = st.text()
LOG_LEVELS = list(LogLevel)
WARNING_AND_ABOVE = ALL_LEVEL_NAMES[2:]
CRAWLIO_LOGGER_NAMES = ["crawlio", "crawlio.adapters.aws.s3_archive"]
THIRD_PARTY_LOGGER_NAMES = [
    "botocore.endpoint",
    "boto3",
    "urllib3.connectionpool",
    "thirdparty",
    "crawlio_extras",
]
LOGGED_AT_OR_ABOVE = [
    pytest.param(LogLevel.DEBUG, ALL_LEVEL_NAMES, id="debug"),
    pytest.param(LogLevel.INFO, ALL_LEVEL_NAMES[1:], id="info"),
    pytest.param(LogLevel.WARNING, ALL_LEVEL_NAMES[2:], id="warning"),
    pytest.param(LogLevel.ERROR, ALL_LEVEL_NAMES[3:], id="error"),
    pytest.param(LogLevel.CRITICAL, ALL_LEVEL_NAMES[4:], id="critical"),
]
CORE_VALUES_OF_THE_RECORD = [
    pytest.param("time", CREATED_AT_TEXT, id="time"),
    pytest.param("level", "INFO", id="level"),
    pytest.param("logger", LOGGER_NAME, id="logger"),
    pytest.param("message", "hello", id="message"),
]


class Crate:
    def __str__(self) -> str:
        return "crate-7"


class ExplodingText:
    def __str__(self) -> str:
        raise RuntimeError("cannot describe itself")


def circular_dict() -> dict[str, object]:
    container: dict[str, object] = {}
    container["self"] = container

    return container


NOT_FINITE_NUMBERS = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param([1.5, float("nan")], id="nan-in-list"),
    pytest.param({"ratio": float("inf")}, id="infinity-in-dict"),
]
MISMATCHED_PERCENT_ARGUMENTS = [
    pytest.param("copied %d files", ("many",), id="wrong-type"),
    pytest.param("copied files", (1, 2), id="too-many"),
    pytest.param("copied %s of %s", ("one",), id="too-few"),
]
MESSAGES_THAT_ARE_NOT_TEXT = [
    pytest.param(ValueError("boom"), "boom", id="exception"),
    pytest.param({"table": "inventory"}, "{'table': 'inventory'}", id="dict"),
    pytest.param(42, "42", id="integer"),
]
UNICODE_LINE_BREAKS = [
    pytest.param("\x85", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
]
LONE_SURROGATE = "\udc80"
NOT_JSON_VALUES = [
    pytest.param(
        datetime(2024, 5, 17, 8, 30, tzinfo=UTC),
        "2024-05-17 08:30:00+00:00",
        id="datetime",
    ),
    pytest.param({"inventory"}, "{'inventory'}", id="set"),
    pytest.param(Path("lake/inventory"), "lake/inventory", id="path"),
    pytest.param(Decimal("1.50"), "1.50", id="decimal"),
    pytest.param(ValueError("boom"), "boom", id="exception"),
    pytest.param(Crate(), "crate-7", id="object"),
    pytest.param(circular_dict(), "{'self': {...}}", id="circular-dict"),
    pytest.param(
        {("inventory", "rates"): 1},
        "{('inventory', 'rates'): 1}",
        id="tuple-keyed-dict",
    ),
]


def record_with(**attributes: object) -> logging.LogRecord:
    defaults: dict[str, object] = {
        "name": LOGGER_NAME,
        "levelno": logging.INFO,
        "levelname": "INFO",
        "msg": "hello",
    }

    return logging.makeLogRecord({**defaults, **attributes})


def parse_entry(line: str) -> dict[str, object]:
    entry: dict[str, object] = json.loads(line)

    return entry


def entry_for(record: logging.LogRecord) -> dict[str, object]:
    return parse_entry(JsonLogFormatter().format(record))


def entries_in(stream: io.StringIO) -> list[dict[str, object]]:
    return [parse_entry(line) for line in stream.getvalue().splitlines()]


def reject_non_standard_number(token: str) -> object:
    raise ValueError(f"{token} is not a standard JSON number")


def strict_entry_for(line: str) -> dict[str, object]:
    entry: dict[str, object] = json.loads(
        line, parse_constant=reject_non_standard_number
    )

    return entry


def text_at(entry: dict[str, object], key: str) -> str:
    value = entry[key]
    assert isinstance(value, str)

    return value


def raised_error() -> ValueError:
    try:
        raise ValueError("boom")
    except ValueError as error:
        return error


def exc_info_of(
    error: ValueError,
) -> tuple[type[ValueError], ValueError, TracebackType | None]:
    return (ValueError, error, error.__traceback__)


def emit_at_every_level(logger: logging.Logger) -> None:
    logger.debug("debug message")
    logger.info("info message")
    logger.warning("warning message")
    logger.error("error message")
    logger.critical("critical message")


class CapturedLogger:
    def __init__(self) -> None:
        self.stream = io.StringIO()
        handler = logging.StreamHandler(self.stream)
        handler.setFormatter(JsonLogFormatter())
        self.logger = logging.Logger(LOGGER_NAME)
        self.logger.addHandler(handler)

    @property
    def lines(self) -> list[str]:
        return self.stream.getvalue().splitlines()

    @property
    def entry(self) -> dict[str, object]:
        [line] = self.lines

        return parse_entry(line)


@dataclass(frozen=True, slots=True)
class LoggerState:
    level: int
    handlers: tuple[logging.Handler, ...]
    propagate: bool
    disabled: bool

    @classmethod
    def of(cls, logger: logging.Logger) -> LoggerState:
        return cls(
            logger.level, tuple(logger.handlers), logger.propagate, logger.disabled
        )

    def apply_to(self, logger: logging.Logger) -> None:
        logger.setLevel(self.level)
        logger.handlers[:] = self.handlers
        logger.propagate = self.propagate
        logger.disabled = self.disabled


UNTOUCHED_LOGGER = LoggerState(logging.NOTSET, (), True, False)


def named_loggers() -> dict[str, logging.Logger]:
    return {
        name: logger
        for name, logger in logging.root.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }


@contextmanager
def restored_root_logger() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    root_state = LoggerState.of(root)
    states = {name: LoggerState.of(logger) for name, logger in named_loggers().items()}
    try:
        yield root
    finally:
        for name, logger in named_loggers().items():
            states.get(name, UNTOUCHED_LOGGER).apply_to(logger)
        root_state.apply_to(root)


class TestJsonLogFormatterOutputShape:
    def test_writes_one_line_that_is_a_json_object(self) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied files")

        assert len(captured.lines) == 1
        assert isinstance(json.loads(captured.lines[0]), dict)

    def test_starts_with_time_level_logger_and_message_in_that_order(self) -> None:
        captured = CapturedLogger()

        captured.logger.warning("copied files", extra={"table": "inventory"})

        assert list(captured.entry)[:4] == CORE_KEYS

    def test_writes_nothing_but_the_core_keys_for_a_plain_record(self) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied files")

        assert list(captured.entry) == CORE_KEYS

    def test_reports_the_level_name_and_the_logger_name(self) -> None:
        captured = CapturedLogger()

        captured.logger.error("copy failed")

        assert captured.entry["level"] == "ERROR"
        assert captured.entry["logger"] == LOGGER_NAME

    def test_applies_percent_arguments_to_the_message(self) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied %d of %s", 3, "inventory")

        assert captured.entry["message"] == "copied 3 of inventory"

    def test_formats_the_same_record_identically_every_time(self) -> None:
        record = record_with(exc_info=exc_info_of(raised_error()))
        formatter = JsonLogFormatter()

        first = formatter.format(record)
        second = formatter.format(record)

        assert first == second


class TestJsonLogFormatterTime:
    @pytest.fixture
    def local_zone_ahead_of_utc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[None]:
        monkeypatch.setenv("TZ", HALF_HOUR_AHEAD_OF_UTC)
        time.tzset()

        yield

        monkeypatch.undo()
        time.tzset()

    def test_writes_the_creation_moment_in_utc_with_milliseconds(self) -> None:
        record = record_with(created=CREATED_AT)

        entry = entry_for(record)

        assert entry["time"] == CREATED_AT_TEXT

    def test_does_not_use_the_local_time_zone(
        self, local_zone_ahead_of_utc: None
    ) -> None:
        record = record_with(created=CREATED_AT)

        entry = entry_for(record)

        assert entry["time"] == CREATED_AT_TEXT

    def test_writes_the_moment_a_real_record_was_created(self) -> None:
        captured = CapturedLogger()
        before = datetime.now(UTC)

        captured.logger.info("copied files")

        after = datetime.now(UTC)
        moment = datetime.fromisoformat(text_at(captured.entry, "time"))
        assert before.replace(microsecond=0) <= moment <= after


class TestJsonLogFormatterExtras:
    def test_writes_each_extra_field_with_its_value(self) -> None:
        captured = CapturedLogger()

        captured.logger.info(
            "copied files", extra={"table": "inventory", "request_id": "req-1"}
        )

        assert captured.entry["table"] == "inventory"
        assert captured.entry["request_id"] == "req-1"

    def test_keeps_json_native_values_as_json_values(self) -> None:
        captured = CapturedLogger()
        extra = {
            "count": 3,
            "ratio": 0.5,
            "is_dry_run": True,
            "missing": None,
            "tables": ["inventory", "rates"],
            "labels": {"team": "data"},
        }

        captured.logger.info("copied files", extra=extra)

        written = {key: captured.entry[key] for key in extra}
        assert written == extra

    @pytest.mark.parametrize(("value", "expected_text"), NOT_JSON_VALUES)
    def test_writes_a_value_json_cannot_encode_as_its_text(
        self, value: object, expected_text: str
    ) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied files", extra={"detail": value})

        assert captured.entry["detail"] == expected_text

    def test_writes_values_json_cannot_encode_inside_containers_as_text(self) -> None:
        moment = datetime(2024, 5, 17, 8, 30, tzinfo=UTC)
        record = record_with(detail={"moment": moment, "tables": [{"inventory"}]})

        entry = entry_for(record)

        expected = {"moment": "2024-05-17 08:30:00+00:00", "tables": ["{'inventory'}"]}
        assert entry["detail"] == expected

    @pytest.mark.parametrize(("name", "expected_value"), CORE_VALUES_OF_THE_RECORD)
    def test_does_not_let_an_extra_overwrite_a_core_field(
        self, name: str, expected_value: str
    ) -> None:
        record = record_with(created=CREATED_AT, **{name: IMPOSTOR})

        entry = entry_for(record)

        assert entry[name] == expected_value
        assert list(entry)[:4] == CORE_KEYS

    def test_does_not_let_an_extra_overwrite_the_exception_text(self) -> None:
        captured = CapturedLogger()

        captured.logger.error(
            "copy failed", exc_info=raised_error(), extra={"exception": IMPOSTOR}
        )

        assert "ValueError: boom" in text_at(captured.entry, "exception")

    def test_does_not_let_an_extra_overwrite_the_stack_text(self) -> None:
        record = record_with(stack_info=STACK_TEXT, stack=IMPOSTOR)

        entry = entry_for(record)

        assert entry["stack"] == STACK_TEXT


class TestJsonLogFormatterFailures:
    def test_writes_the_traceback_under_exception(self) -> None:
        captured = CapturedLogger()

        captured.logger.error("copy failed", exc_info=raised_error())

        traceback_text = text_at(captured.entry, "exception")
        assert "Traceback (most recent call last)" in traceback_text
        assert "ValueError: boom" in traceback_text

    def test_keeps_the_traceback_on_a_single_output_line(self) -> None:
        captured = CapturedLogger()

        captured.logger.error("copy failed", exc_info=raised_error())

        assert len(captured.lines) == 1
        assert "\n" in text_at(captured.entry, "exception")

    def test_writes_the_exception_of_logger_exception(self) -> None:
        captured = CapturedLogger()

        try:
            raise ValueError("boom")
        except ValueError:
            captured.logger.exception("copy failed")

        assert "ValueError: boom" in text_at(captured.entry, "exception")

    def test_writes_no_exception_key_when_there_is_no_exception(self) -> None:
        captured = CapturedLogger()

        captured.logger.error("copy failed")

        assert "exception" not in captured.entry

    def test_writes_stack_info_under_stack(self) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied files", stack_info=True)

        stack_text = text_at(captured.entry, "stack")
        assert stack_text.startswith("Stack (most recent call last)")
        assert "test_writes_stack_info_under_stack" in stack_text
        assert len(captured.lines) == 1

    def test_writes_no_stack_key_when_there_is_no_stack_info(self) -> None:
        captured = CapturedLogger()

        captured.logger.info("copied files")

        assert "stack" not in captured.entry

    def test_writes_no_exception_key_when_no_exception_is_being_handled(self) -> None:
        captured = CapturedLogger()

        captured.logger.error("copy failed", exc_info=True)

        assert "exception" not in captured.entry

    def test_orders_extras_then_exception_then_stack_after_the_core_keys(self) -> None:
        captured = CapturedLogger()

        captured.logger.error(
            "copy failed",
            exc_info=raised_error(),
            stack_info=True,
            extra={"request_id": "req-1"},
        )

        expected_order = [*CORE_KEYS, "request_id", "exception", "stack"]
        assert list(captured.entry) == expected_order


class TestJsonLogFormatterText:
    def test_keeps_non_ascii_text_readable_in_the_output(self) -> None:
        captured = CapturedLogger()

        captured.logger.info(INTERNATIONAL_TEXT, extra={"city": "München"})

        assert INTERNATIONAL_TEXT in captured.lines[0]
        assert "München" in captured.lines[0]
        assert "\\u" not in captured.lines[0]

    def test_round_trips_a_message_with_newlines_quotes_and_backslashes(self) -> None:
        record = record_with(msg=AWKWARD_MESSAGE)

        line = JsonLogFormatter().format(record)

        assert parse_entry(line)["message"] == AWKWARD_MESSAGE
        assert "\n" not in line

    @given(message=ANY_TEXT)
    def test_round_trips_any_message_on_a_single_line(self, message: str) -> None:
        record = record_with(msg=message)

        line = JsonLogFormatter().format(record)

        assert parse_entry(line)["message"] == message
        assert "\n" not in line
        assert "\r" not in line

    @given(detail=ANY_TEXT)
    def test_round_trips_any_extra_text_on_a_single_line(self, detail: str) -> None:
        record = record_with(detail=detail)

        line = JsonLogFormatter().format(record)

        assert parse_entry(line)["detail"] == detail
        assert "\n" not in line
        assert "\r" not in line


class TestJsonLogFormatterSurvival:
    def test_still_writes_the_record_when_an_extra_cannot_be_described(self) -> None:
        record = record_with(table="inventory", detail=ExplodingText())

        line = JsonLogFormatter().format(record)

        entry = parse_entry(line)
        assert entry["message"] == "hello"
        assert entry["table"] == "inventory"
        assert "\n" not in line

    @pytest.mark.parametrize("number", NOT_FINITE_NUMBERS)
    def test_writes_strict_json_for_a_number_that_is_not_finite(
        self, number: object
    ) -> None:
        record = record_with(table="inventory", detail=number)

        line = JsonLogFormatter().format(record)

        entry = strict_entry_for(line)
        assert entry["table"] == "inventory"

    @pytest.mark.parametrize(("template", "arguments"), MISMATCHED_PERCENT_ARGUMENTS)
    def test_writes_a_line_for_a_message_whose_percent_arguments_do_not_match(
        self,
        template: str,
        arguments: tuple[object, ...],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        captured = CapturedLogger()

        captured.logger.info(template, *arguments)

        assert template in text_at(captured.entry, "message")
        assert captured.entry["level"] == "INFO"
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(("message", "expected_text"), MESSAGES_THAT_ARE_NOT_TEXT)
    def test_writes_the_text_of_a_message_that_is_not_a_string(
        self, message: object, expected_text: str
    ) -> None:
        record = record_with(msg=message)

        entry = entry_for(record)

        assert entry["message"] == expected_text

    def test_writes_a_line_a_utf8_stream_can_encode_for_a_lone_surrogate(self) -> None:
        record = record_with(
            msg=f"copied {LONE_SURROGATE}", detail=f"a{LONE_SURROGATE}b"
        )

        line = JsonLogFormatter().format(record)

        assert line.encode("utf-8")
        assert parse_entry(line)["level"] == "INFO"

    @pytest.mark.parametrize("line_break", UNICODE_LINE_BREAKS)
    def test_keeps_unicode_line_breaks_off_the_output_line(
        self, line_break: str
    ) -> None:
        message = f"first{line_break}second"
        record = record_with(msg=message, detail=message)

        line = JsonLogFormatter().format(record)

        assert len(line.splitlines()) == 1
        assert parse_entry(line)["message"] == message
        assert parse_entry(line)["detail"] == message


class TestJsonLoggingInstall:
    def test_writes_a_json_line_for_a_record_from_a_crawlio_logger(self) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("INFO")
            logging.getLogger("crawlio.example").info("copied %d files", 3)

        [entry] = entries_in(stream)
        assert entry["logger"] == "crawlio.example"
        assert entry["level"] == "INFO"
        assert entry["message"] == "copied 3 files"

    def test_writes_a_json_line_for_a_warning_from_a_logger_outside_crawlio(
        self,
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("INFO")
            logging.getLogger("third.party").warning("slow %s", "response")

        [entry] = entries_in(stream)
        assert entry["logger"] == "third.party"
        assert entry["level"] == "WARNING"
        assert entry["message"] == "slow response"

    def test_writes_extra_fields_of_warnings_from_a_logger_outside_crawlio(
        self,
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("INFO")
            logging.getLogger("third.party").warning("copied", extra={"table": "rates"})

        [entry] = entries_in(stream)
        assert entry["table"] == "rates"

    def test_suppresses_debug_records_at_info(self) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("INFO")
            logging.getLogger(LOGGER_NAME).debug("noisy detail")

        assert stream.getvalue() == ""

    def test_emits_debug_records_at_debug(self) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("DEBUG")
            logging.getLogger(LOGGER_NAME).debug("noisy detail")

        [entry] = entries_in(stream)
        assert entry["level"] == "DEBUG"

    @pytest.mark.parametrize(("level", "expected_levels"), LOGGED_AT_OR_ABOVE)
    def test_emits_only_records_at_or_above_a_log_level_member(
        self, level: LogLevel, expected_levels: list[str]
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install(level)
            emit_at_every_level(logging.getLogger(LOGGER_NAME))

        assert [entry["level"] for entry in entries_in(stream)] == expected_levels

    @pytest.mark.parametrize("logger_name", CRAWLIO_LOGGER_NAMES)
    @pytest.mark.parametrize(("level", "expected_levels"), LOGGED_AT_OR_ABOVE)
    def test_applies_the_log_level_to_the_whole_crawlio_hierarchy(
        self, level: LogLevel, expected_levels: list[str], logger_name: str
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install(level)
            emit_at_every_level(logging.getLogger(logger_name))

        assert [entry["level"] for entry in entries_in(stream)] == expected_levels

    @pytest.mark.parametrize("logger_name", THIRD_PARTY_LOGGER_NAMES)
    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_emits_only_warnings_and_above_from_a_logger_outside_crawlio(
        self, level: LogLevel, logger_name: str
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install(level)
            emit_at_every_level(logging.getLogger(logger_name))

        assert [entry["level"] for entry in entries_in(stream)] == WARNING_AND_ABOVE

    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_drops_debug_records_of_a_logger_outside_crawlio_with_its_own_level(
        self, level: LogLevel
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install(level)
            chatty = logging.getLogger("thirdparty.chatty")
            chatty.setLevel(logging.DEBUG)
            emit_at_every_level(chatty)

        assert [entry["level"] for entry in entries_in(stream)] == WARNING_AND_ABOVE

    @pytest.mark.parametrize(
        ("always_logged", "logger_name"),
        [
            pytest.param(
                EVENTS_LOGGER_NAME, EVENTS_LOGGER_NAME, id="the-family-itself"
            ),
            pytest.param(EVENTS_LOGGER_NAME, "crawlio.events.bus", id="a-child"),
            pytest.param("example.audit", "example.audit.trail", id="outside-crawlio"),
        ],
    )
    def test_emits_a_record_of_an_always_logged_family_below_the_crawlio_level(
        self, always_logged: str, logger_name: str
    ) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream, (always_logged,)).install("ERROR")
            logging.getLogger(logger_name).info("published")
            logging.getLogger(LOGGER_NAME).info("copied")

        [entry] = entries_in(stream)
        assert entry["logger"] == logger_name
        assert entry["level"] == "INFO"

    def test_leaves_one_handler_when_installed_twice(self) -> None:
        stream = io.StringIO()
        json_logging = JsonLogging(stream)

        with restored_root_logger() as root:
            json_logging.install("INFO")
            json_logging.install("INFO")
            logging.getLogger(LOGGER_NAME).info("copied")
            handler_count = len(root.handlers)

        assert handler_count == 1
        assert len(entries_in(stream)) == 1

    def test_sends_records_only_to_the_stream_of_the_latest_install(self) -> None:
        first_stream = io.StringIO()
        second_stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(first_stream).install("INFO")
            JsonLogging(second_stream).install("INFO")
            logging.getLogger(LOGGER_NAME).info("copied")

        assert first_stream.getvalue() == ""
        assert len(entries_in(second_stream)) == 1

    def test_applies_the_level_of_the_latest_install(self) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("INFO")
            JsonLogging(stream).install("DEBUG")
            logging.getLogger(LOGGER_NAME).debug("noisy detail")

        assert len(entries_in(stream)) == 1

    def test_applies_a_stricter_level_of_the_latest_install(self) -> None:
        stream = io.StringIO()

        with restored_root_logger():
            JsonLogging(stream).install("DEBUG")
            JsonLogging(stream).install("ERROR")
            emit_at_every_level(logging.getLogger(LOGGER_NAME))

        assert [entry["level"] for entry in entries_in(stream)] == ALL_LEVEL_NAMES[3:]

    def test_removes_the_handlers_that_were_on_the_root_logger(self) -> None:
        stream = io.StringIO()
        earlier_stream = io.StringIO()

        with restored_root_logger() as root:
            root.addHandler(logging.StreamHandler(earlier_stream))
            JsonLogging(stream).install("INFO")
            logging.getLogger(LOGGER_NAME).info("copied")
            handler_count = len(root.handlers)

        assert handler_count == 1
        assert earlier_stream.getvalue() == ""
        assert len(entries_in(stream)) == 1

    def test_rejects_an_unknown_level_and_leaves_logging_as_it_was(self) -> None:
        earlier_stream = io.StringIO()

        with restored_root_logger() as root:
            root.addHandler(logging.StreamHandler(earlier_stream))
            root.setLevel(logging.WARNING)
            logging.getLogger("crawlio").setLevel(logging.ERROR)
            logging.getLogger(EVENTS_LOGGER_NAME).setLevel(logging.CRITICAL)
            states_before = {
                name: LoggerState.of(logger) for name, logger in named_loggers().items()
            }
            root_before = LoggerState.of(root)

            with pytest.raises(ValueError, match="LOUD"):
                JsonLogging(io.StringIO()).install("LOUD")

            assert LoggerState.of(root) == root_before
            assert {
                name: LoggerState.of(logger) for name, logger in named_loggers().items()
            } == states_before
