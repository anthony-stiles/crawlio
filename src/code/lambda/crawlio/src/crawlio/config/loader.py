import json

from pydantic import ValidationError
from pydantic_core import ErrorDetails

from crawlio.config.document import CrawlioConfig
from crawlio.config.errors import ConfigError, ConfigProblem
from crawlio.config.rules import ConfigRules

DOCUMENT_PATH = "document"
KEY_MARKER = "[key]"
VALUE_ERROR_PREFIX = "Value error, "
MAX_NESTING_DEPTH = 64
NESTING_MESSAGE = f"invalid JSON: nested deeper than {MAX_NESTING_DEPTH} levels"


class PathFormatter:
    def format(self, location: tuple[int | str, ...]) -> str:
        path = ""
        for part in self.readable_parts(location):
            if isinstance(part, int):
                path += f"[{part}]"
            else:
                path += f".{part}" if path else part

        return path or DOCUMENT_PATH

    def readable_parts(self, location: tuple[int | str, ...]) -> list[int | str]:
        parts: list[int | str] = []
        is_union_tag = False
        for part in location:
            if is_union_tag:
                is_union_tag = False
            elif part != KEY_MARKER:
                parts.append(part)
                is_union_tag = self.is_union_location(parts)

        return parts

    @staticmethod
    def is_union_location(parts: list[int | str]) -> bool:
        if parts[-1] == "format":
            return True

        return len(parts) >= 2 and parts[-2] == "sinks" and isinstance(parts[-1], int)


class ProblemTranslator:
    def __init__(self, formatter: PathFormatter | None = None) -> None:
        self.formatter = formatter or PathFormatter()

    def translate(self, error: ValidationError) -> tuple[ConfigProblem, ...]:
        details = error.errors(
            include_url=False, include_context=False, include_input=False
        )

        return tuple(self.problem_for(detail) for detail in details)

    def problem_for(self, detail: ErrorDetails) -> ConfigProblem:
        return ConfigProblem(
            self.formatter.format(detail["loc"]),
            detail["msg"].removeprefix(VALUE_ERROR_PREFIX),
        )


class JsonReader:
    def read(self, text: str) -> object:
        content = self.parse(text)
        if self.is_nested_too_deeply(content):
            raise self.document_error(NESTING_MESSAGE)

        return content

    def parse(self, text: str) -> object:
        try:
            return json.loads(
                text,
                parse_int=float,
                parse_float=float,
                parse_constant=self.reject_non_standard_number,
            )
        except ValueError as error:
            raise self.document_error(f"invalid JSON: {error}") from error
        except RecursionError as error:
            raise self.document_error(NESTING_MESSAGE) from error

    @staticmethod
    def reject_non_standard_number(token: str) -> float:
        raise ValueError(f"{token} is not a valid JSON number")

    def is_nested_too_deeply(self, content: object) -> bool:
        level = [content]
        for _ in range(MAX_NESTING_DEPTH):
            level = [child for node in level for child in self.children(node)]
            if not level:
                return False

        return True

    @staticmethod
    def children(node: object) -> list[object]:
        if isinstance(node, dict):
            return list(node.values())

        return node if isinstance(node, list) else []

    @staticmethod
    def document_error(message: str) -> ConfigError:
        return ConfigError((ConfigProblem(DOCUMENT_PATH, message),))


class ConfigLoader:
    def __init__(
        self,
        rules: ConfigRules | None = None,
        translator: ProblemTranslator | None = None,
        reader: JsonReader | None = None,
    ) -> None:
        self.rules = rules or ConfigRules()
        self.translator = translator or ProblemTranslator()
        self.reader = reader or JsonReader()

    def parse(self, text: str) -> CrawlioConfig:
        config = self.validate_shape(self.reader.read(text))
        problems = self.rules.check(config)
        if problems:
            raise ConfigError(problems)

        return config

    def validate_shape(self, content: object) -> CrawlioConfig:
        try:
            return CrawlioConfig.model_validate(content)
        except ValidationError as error:
            raise ConfigError(self.translator.translate(error)) from error
