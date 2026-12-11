from pathlib import Path

import pytest
from crawlio.cli.memory_environment import MemoryCliEnvironment
from crawlio.handlers.memory_runtime import InMemoryPorts

from ..handlers.runtime_fixtures import (
    BUCKET,
    INVENTORY_REF,
    config_document,
    create_inventory_table,
    inventory_config,
    inventory_key,
    new_memory_ports,
    put_inventory_object,
)
from .cli_fixtures import (
    CatalogLookups,
    memory_environment,
    put_config_object,
    run_cli,
    write_config,
)

OBJECT_URI = inventory_key().uri
UNTRACKED_URI = f"s3://{BUCKET}/elsewhere/other.parquet"
CORRUPT_URI = inventory_key("corrupt.parquet").uri
MISSING_URI = inventory_key("missing.parquet").uri
TRACKED_LINES = [
    f"object: {OBJECT_URI}",
    "resolution: located",
    "table: example_db.inventory",
    "partition: us",
    "observed: id bigint, name string",
    "records: 3 (exact)",
    "decision: unchanged",
]
UNTRACKED_LINES = [f"object: {UNTRACKED_URI}", "resolution: untracked"]
NOT_OBJECT_URIS = (
    "not-an-s3-uri",
    "/data/part-0.parquet",
    "https://example-lake/lake/inventory/part-0.parquet",
    "s3://example-lake",
    "s3://example-lake/",
)


@pytest.fixture
def catalog() -> CatalogLookups:
    return CatalogLookups()


@pytest.fixture
def memory(catalog: CatalogLookups) -> InMemoryPorts:
    memory = new_memory_ports()
    memory.catalog = catalog
    create_inventory_table(memory, inventory_config())
    put_inventory_object(memory)

    return memory


@pytest.fixture
def environment(memory: InMemoryPorts) -> MemoryCliEnvironment:
    return memory_environment(memory)


@pytest.fixture
def config_path(tmp_path: Path) -> str:
    return str(write_config(tmp_path))


class TestExplanation:
    def test_prints_the_explanation_of_a_tracked_object(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli("explain", config_path, OBJECT_URI, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == TRACKED_LINES
        assert run.stderr == ""

    def test_prints_the_explanation_of_an_untracked_object(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli("explain", config_path, UNTRACKED_URI, environment=environment)

        assert run.exit_code == 0
        assert run.stdout_lines == UNTRACKED_LINES

    def test_explains_an_object_that_cannot_be_inspected(
        self,
        memory: InMemoryPorts,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        put_inventory_object(memory, "corrupt.parquet", b"not parquet")

        run = run_cli("explain", config_path, CORRUPT_URI, environment=environment)

        assert run.exit_code == 0
        assert any(line.startswith("reason: ") for line in run.stdout_lines)

    def test_reads_the_config_from_the_object_store(
        self, memory: InMemoryPorts, environment: MemoryCliEnvironment
    ) -> None:
        config_uri = put_config_object(memory, config_document())

        run = run_cli("explain", config_uri, OBJECT_URI, environment=environment)

        assert run.stdout_lines == TRACKED_LINES

    def test_refuses_an_object_missing_from_the_object_store(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli("explain", config_path, MISSING_URI, environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr == (
            f"crawlio explain: {MISSING_URI} was not found in the object store\n"
        )

    def test_refuses_a_config_that_is_not_valid(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        invalid = tmp_path / "invalid.json"
        invalid.write_text("{}")

        run = run_cli("explain", str(invalid), OBJECT_URI, environment=environment)

        assert run.exit_code == 1
        assert run.stdout == ""
        assert run.stderr.startswith("crawlio explain:")
        assert "deployment: Field required" in run.stderr


class TestJsonExplanation:
    def test_adds_nothing_beyond_the_lines(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "explain", config_path, OBJECT_URI, "--json", environment=environment
        )

        assert run.exit_code == 0
        assert run.stderr == ""
        assert len(run.stdout_lines) == 1
        assert run.report() == {
            "schemaVersion": 1,
            "command": "explain",
            "ok": True,
            "applied": False,
            "lines": TRACKED_LINES,
        }

    def test_reports_a_missing_object_as_a_json_error(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "explain", config_path, MISSING_URI, "--json", environment=environment
        )

        assert run.exit_code == 1
        assert run.stderr == ""
        assert run.report() == {
            "schemaVersion": 1,
            "command": "explain",
            "ok": False,
            "error": {
                "type": "ExplainError",
                "message": f"{MISSING_URI} was not found in the object store",
            },
        }

    def test_reports_an_invalid_config_as_a_json_error(
        self, environment: MemoryCliEnvironment, tmp_path: Path
    ) -> None:
        invalid = tmp_path / "invalid.json"
        invalid.write_text("{}")

        run = run_cli(
            "explain", str(invalid), OBJECT_URI, "--json", environment=environment
        )

        assert run.exit_code == 1
        assert run.report()["ok"] is False
        assert run.reported_error()["type"] == "ConfigError"


class TestOffline:
    def test_consults_the_catalog_by_default(
        self,
        catalog: CatalogLookups,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run_cli("explain", config_path, OBJECT_URI, environment=environment)

        assert INVENTORY_REF in catalog.tables_asked_for

    def test_makes_no_catalog_call(
        self,
        catalog: CatalogLookups,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "explain", config_path, OBJECT_URI, "--offline", environment=environment
        )

        assert run.exit_code == 0
        assert catalog.tables_asked_for == []

    def test_decides_against_an_empty_catalog(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "explain", config_path, OBJECT_URI, "--offline", environment=environment
        )

        assert run.stdout_lines[:-1] == TRACKED_LINES[:-1]
        assert run.stdout_lines[-1] == "decision: quarantine"

    def test_accepts_the_flag_before_the_arguments(
        self,
        catalog: CatalogLookups,
        environment: MemoryCliEnvironment,
        config_path: str,
    ) -> None:
        run = run_cli(
            "explain", "--offline", config_path, OBJECT_URI, environment=environment
        )

        assert run.exit_code == 0
        assert catalog.tables_asked_for == []


class TestUsage:
    def test_requires_an_object_key(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli("explain", config_path, environment=environment)

        assert run.exit_code == 2

    def test_rejects_a_second_object_key(
        self, environment: MemoryCliEnvironment, config_path: str
    ) -> None:
        run = run_cli(
            "explain", config_path, OBJECT_URI, OBJECT_URI, environment=environment
        )

        assert run.exit_code == 2

    @pytest.mark.parametrize("key", NOT_OBJECT_URIS)
    def test_rejects_a_key_that_is_not_an_s3_object_uri(
        self, environment: MemoryCliEnvironment, config_path: str, key: str
    ) -> None:
        run = run_cli("explain", config_path, key, environment=environment)

        assert run.exit_code == 2
        assert run.stdout == ""
        assert "usage: crawlio" in run.stderr
