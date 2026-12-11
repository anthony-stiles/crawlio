import json
import re
import unicodedata
from pathlib import Path

FIXTURES_DIRECTORY_NAME = "shared-fixtures"
VERSION_FILE_NAME = "unicode-version.json"
VERSION_KEY = "pythonUnicodeVersion"
DOTTED_NUMERIC_VERSION = re.compile(r"[0-9]+(\.[0-9]+)+")


def find_repository_root() -> Path:
    for directory in Path(__file__).resolve().parents:
        if (directory / FIXTURES_DIRECTORY_NAME).is_dir():
            return directory

    raise FileNotFoundError(f"no {FIXTURES_DIRECTORY_NAME} directory above {__file__}")


def read_committed_unicode_version() -> str:
    path = find_repository_root() / FIXTURES_DIRECTORY_NAME / VERSION_FILE_NAME
    content: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(content, dict)
    version = content[VERSION_KEY]
    assert isinstance(version, str)

    return version


def unicode_version_changed_message(committed_version: str) -> str:
    return (
        f"Python's Unicode version changed from {committed_version} to "
        f"{unicodedata.unidata_version}: update {FIXTURES_DIRECTORY_NAME}/"
        f"{VERSION_FILE_NAME} and re-run the TypeScript guard "
        "(Node's Unicode version must be at least Python's)."
    )


class TestPythonUnicodeVersionPin:
    def test_running_python_uses_the_committed_unicode_version(self) -> None:
        committed_version = read_committed_unicode_version()

        assert unicodedata.unidata_version == committed_version, (
            unicode_version_changed_message(committed_version)
        )

    def test_committed_unicode_version_is_dotted_and_numeric(self) -> None:
        committed_version = read_committed_unicode_version()

        assert DOTTED_NUMERIC_VERSION.fullmatch(committed_version)
