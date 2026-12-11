# Contributing

## Setup

You need Node.js 24 or newer, Python 3.14, [uv](https://docs.astral.sh/uv/) and Docker (for one test).

```sh
npm ci
uv sync --locked --all-groups
```

Run tests against local resources only. The Python tests use in-memory ports and moto, so no AWS account is needed. To make sure no test can reach AWS, set these in the shell before you run them:

```sh
export AWS_ENDPOINT_URL=http://127.0.0.1:9 AWS_EC2_METADATA_DISABLED=true
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
```

## Run every gate

```sh
bash scripts/validate-all.sh
```

A change is ready when this passes. The script runs these steps in order and stops at the first failure:

1. `npm run build`: compile the TypeScript workspaces.
2. `npm run typecheck`: type-check them.
3. `npm run lint`: ESLint over `src/models` and `src/iac`.
4. `npm test`: the Jest suites.
5. Offline `cdk synth`: synthesize the stack without AWS access.
6. `npm run check:bundle --workspace src/iac`: bundle size and build paths with a local uv.
7. `npm run test:docker --workspace src/iac`: bundle integrity and size in Docker.
8. `ruff format --check`: Python formatting.
9. `ruff check`: Python lint.
10. `mypy`: strict typing.
11. `pytest`: the Python suites, with a coverage floor.
12. `npm audit --audit-level=high`: npm dependencies.
13. `pip-audit`: locked Python requirements.

To run one step while you work, run its command from the list above. For Python, use `uv run --locked` in front of `ruff`, `mypy` or `pytest`.

## Conventions

- Write tests with the change. Tests describe behaviour with Given, When and Then.
- The TypeScript and Python config validators must agree. Add a fixture under `shared-fixtures/config` when you add a rule, and both suites will run it.
- Keep the architecture documents in `documentation/architecture` in step with behaviour changes.
- Python follows the settings in `pyproject.toml`. TypeScript follows `eslint.config.mts`. Both are checked by `validate-all`.
- Do not commit credentials, account ids, bucket names or data from a real environment. Use placeholders such as `example-lake` and `123456789012`.

## Pull requests

Describe what changed and why in a few bullets. Note any gate you could not run.

## Reporting vulnerabilities

Do not open an issue. Follow [SECURITY.md](SECURITY.md).
