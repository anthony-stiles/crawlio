from dataclasses import dataclass

ERROR_HEADER = "invalid crawlio config:"


@dataclass(frozen=True, slots=True)
class ConfigProblem:
    path: str
    message: str


class ConfigError(Exception):
    def __init__(self, problems: tuple[ConfigProblem, ...]) -> None:
        super().__init__(problems)
        self.problems = problems

    def __str__(self) -> str:
        lines = [f"  {problem.path}: {problem.message}" for problem in self.problems]

        return "\n".join([ERROR_HEADER, *lines])
