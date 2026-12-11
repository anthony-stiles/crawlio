import json
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TextIO

CRAWLIO_LOGGER_NAME = "crawlio"
TIME_KEY = "time"
LEVEL_KEY = "level"
LOGGER_KEY = "logger"
MESSAGE_KEY = "message"
EXCEPTION_KEY = "exception"
STACK_KEY = "stack"

CORE_KEYS = frozenset(
    {TIME_KEY, LEVEL_KEY, LOGGER_KEY, MESSAGE_KEY, EXCEPTION_KEY, STACK_KEY}
)
PLAIN_RECORD = logging.LogRecord("", logging.NOTSET, "", 0, "", (), None)
STANDARD_RECORD_ATTRIBUTES = frozenset(vars(PLAIN_RECORD)) | {"message", "asctime"}
NOT_AN_EXTRA = CORE_KEYS | STANDARD_RECORD_ATTRIBUTES
MISMATCHED_PERCENT_ARGUMENTS = (KeyError, TypeError, ValueError)
UNSTRICT_JSON_VALUE = (TypeError, ValueError)
UNSAFE_LINE_CHARACTERS = re.compile(r"[\ud800-\udfff\x85\u2028\u2029]")


def _text_of(value: object) -> str:
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__} that cannot be described>"


class _StrictJsonLine:
    def render(self, fields: Mapping[str, object]) -> str:
        document = {name: self._encodable(value) for name, value in fields.items()}
        line = json.dumps(document, ensure_ascii=False)

        return UNSAFE_LINE_CHARACTERS.sub(self._escaped, line)

    def _encodable(self, value: object) -> object:
        try:
            return json.loads(json.dumps(value, allow_nan=False, default=_text_of))
        except UNSTRICT_JSON_VALUE:
            return _text_of(value)

    def _escaped(self, unsafe: re.Match[str]) -> str:
        return f"\\u{ord(unsafe.group()):04x}"


class JsonLogFormatter(logging.Formatter):
    _json_line = _StrictJsonLine()

    def format(self, record: logging.LogRecord) -> str:
        fields = {
            **self._core_fields(record),
            **self._extra_fields(record),
            **self._failure_fields(record),
        }

        return self._json_line.render(fields)

    def _core_fields(self, record: logging.LogRecord) -> dict[str, object]:
        created_at = datetime.fromtimestamp(record.created, UTC)

        return {
            TIME_KEY: created_at.isoformat(timespec="milliseconds"),
            LEVEL_KEY: record.levelname,
            LOGGER_KEY: record.name,
            MESSAGE_KEY: self._message(record),
        }

    def _message(self, record: logging.LogRecord) -> str:
        try:
            return record.getMessage()
        except MISMATCHED_PERCENT_ARGUMENTS:
            return _text_of(record.msg)

    def _extra_fields(self, record: logging.LogRecord) -> dict[str, object]:
        return {
            name: value
            for name, value in vars(record).items()
            if name not in NOT_AN_EXTRA
        }

    def _failure_fields(self, record: logging.LogRecord) -> dict[str, object]:
        fields: dict[str, object] = {}
        exc_info = record.exc_info
        if exc_info is not None and exc_info[0] is not None:
            fields[EXCEPTION_KEY] = self.formatException(exc_info)
        if record.stack_info:
            fields[STACK_KEY] = self.formatStack(record.stack_info)

        return fields


class _LoggerFamily:
    def __init__(self, name: str) -> None:
        self._name = name
        self._child_prefix = f"{name}."

    def contains(self, logger_name: str) -> bool:
        return logger_name == self._name or logger_name.startswith(self._child_prefix)


class LogAllowList(logging.Filter):
    def __init__(self, crawlio_level: int, always_logged: Iterable[str]) -> None:
        super().__init__()
        self._crawlio_level = crawlio_level
        self._crawlio = _LoggerFamily(CRAWLIO_LOGGER_NAME)
        self._always_logged = [_LoggerFamily(name) for name in always_logged]

    def filter(self, record: logging.LogRecord) -> bool:
        if any(family.contains(record.name) for family in self._always_logged):
            return True

        return record.levelno >= self._threshold_for(record.name)

    def _threshold_for(self, logger_name: str) -> int:
        if self._crawlio.contains(logger_name):
            return self._crawlio_level

        return logging.WARNING


class JsonLogging:
    def __init__(self, stream: TextIO, always_logged: Iterable[str] = ()) -> None:
        self._stream = stream
        self._always_logged = tuple(always_logged)

    def install(self, level: str) -> None:
        crawlio_level = self._level_number(level)
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        root.addHandler(self._json_handler(crawlio_level))
        root.setLevel(logging.WARNING)
        logging.getLogger(CRAWLIO_LOGGER_NAME).setLevel(crawlio_level)
        for name in self._always_logged:
            logging.getLogger(name).setLevel(logging.INFO)

    def _level_number(self, level: str) -> int:
        level_number = logging.getLevelNamesMapping().get(level)
        if level_number is None:
            raise ValueError(f"unknown log level: {level}")

        return level_number

    def _json_handler(self, crawlio_level: int) -> logging.Handler:
        handler = logging.StreamHandler(self._stream)
        handler.setFormatter(JsonLogFormatter())
        handler.addFilter(LogAllowList(crawlio_level, self._always_logged))

        return handler
