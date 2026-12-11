# Engineering standards

Readability is the first priority, above cleverness, brevity and micro-performance. Code should read like the domain it models.

## Process: test-first, two people per unit

1. A **test author** writes behavioural tests for a unit and runs them to confirm they fail for the right reason (missing module or behaviour, not a typo).
2. A different **implementer** makes them pass without editing the tests. If a test looks wrong, the implementer reports it instead of changing it.
3. The test author reviews the implementation and adds missing edge cases; the loop repeats until the unit is complete.
4. Every unit leaves `ruff check`, `ruff format --check`, `mypy` (strict) and `pytest` green.

## Python (`src/code/lambda/crawlio`)

Structure (hexagonal):

| Package | Contains | May import |
|---|---|---|
| `crawlio.domain` | pure value objects and rules | stdlib only |
| `crawlio.config` | config document models (pydantic), loader, contract registry | domain |
| `crawlio.formats` | file inspectors (parquet, csv, json) | domain, ports |
| `crawlio.ports` | `typing.Protocol` interfaces for every side effect | domain |
| `crawlio.application` | use cases orchestrating ports | domain, config, formats, ports |
| `crawlio.adapters.memory` | in-memory port implementations used by tests and dry runs | domain, ports |
| `crawlio.adapters.aws` | boto3 port implementations | domain, ports |
| `crawlio.handlers` | Lambda entry points; wiring only | everything |
| `crawlio.cli` | command line; wiring only | everything |

Rules:
- No comments and no docstrings. If something needs explaining, rename or restructure it.
- Names are full words that describe intent (`partition_location`, not `ploc`). Booleans read as questions (`is_hidden`, `has_header`).
- Small units: functions do one thing (aim for ≤ 15 lines); classes have one reason to change.
- Value objects are `@dataclass(frozen=True, slots=True)`; closed sets are `enum.Enum` (`StrEnum` when the value is serialized).
- Dependencies are passed into constructors as ports. No module-level clients, no globals with side effects, no hidden I/O in domain code.
- Fully typed, `mypy --strict` clean. Never `Any`, `cast` only at boto3 boundaries, no `# type: ignore` without a specific error code.
- Errors are specific exception classes per module (e.g. `SchemaError`, `ConfigError`), never bare `Exception`.
- Prefer early returns over nesting; prefer comprehensions over manual accumulation when they stay readable.
- Logging only in `handlers`, `cli` and adapters, through stdlib `logging` with structured `extra` fields. The domain never logs.
- Absolute imports (`from crawlio.domain.schema import Schema`).
- Formatting and linting: `ruff format`, `ruff check` (line length 88).

Tests (`src/code/lambda/crawlio/test`, mirroring the package path):
- File basenames are unique across the suite (`test_<module>.py`).
- One `Test<Subject>` class per behaviour group; test names state the behaviour (`test_rejects_overlapping_table_locations`).
- Arrange, act and assert are separated by blank lines. No comments.
- Test through public APIs. Use in-memory adapters instead of mocks where one exists; use `moto` for AWS adapters; never call real AWS.
- Use `hypothesis` for parsers and round-trips. Use synthetic fixtures only (no real company table names, buckets or account IDs).

## TypeScript (`src/models`, `src/iac`)

- Strict mode; never `any`; `unknown` only at parse boundaries.
- 4-space indentation, single quotes, semicolons, no trailing commas, named imports only (no `import * as`).
- Classes and types `PascalCase`; class files `PascalCase.ts`; members `camelCase`; frozen constants `UPPER_SNAKE_CASE`.
- No comments.
- CDK constructs expose small, typed props interfaces with sensible secure defaults and are tested with `aws-cdk-lib/assertions` in `test/*.test.ts`.
