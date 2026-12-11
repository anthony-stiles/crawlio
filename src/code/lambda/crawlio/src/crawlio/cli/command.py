from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar

from crawlio.cli.environment import CliEnvironment


@dataclass(frozen=True, slots=True)
class CommandReport:
    lines: tuple[str, ...]
    applied: bool = False
    details: Mapping[str, object] = field(default_factory=dict)
    has_violation: bool = False


@dataclass(frozen=True, slots=True)
class Refusal:
    error_type: str
    message: str
    text_lines: tuple[str, ...]
    details: Mapping[str, object] = field(default_factory=dict)
    report_lines: tuple[str, ...] = ()

    @classmethod
    def of(cls, command_name: str, error: Exception) -> Refusal:
        message = str(error)

        return cls(
            type(error).__name__, message, (f"crawlio {command_name}: {message}",)
        )


class Command(ABC):
    name: ClassVar[str]

    @abstractmethod
    def run(self, environment: CliEnvironment) -> CommandReport: ...

    def refusal_for(self, error: Exception) -> Refusal:
        return Refusal.of(self.name, error)
