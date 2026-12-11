from collections.abc import Callable, Hashable, Iterable, Iterator
from itertools import combinations

from crawlio.config.document import (
    ColumnConfig,
    CrawlioConfig,
    CsvFormatConfig,
    PartitionKeyConfig,
)
from crawlio.config.errors import ConfigProblem
from crawlio.config.settings import EffectiveSettings
from crawlio.domain.contract import TableMode
from crawlio.domain.schema import Column

Rule = Callable[[CrawlioConfig], Iterator[ConfigProblem]]


def stored_column_name(column: ColumnConfig) -> str:
    return Column.of(column.name, column.type).name


def later_duplicates[Key: Hashable](keys: Iterable[Key]) -> Iterator[tuple[int, int]]:
    first_seen: dict[Key, int] = {}
    for index, key in enumerate(keys):
        if key in first_seen:
            yield index, first_seen[key]
        else:
            first_seen[key] = index


def locations_overlap(first: str, second: str) -> bool:
    return first.startswith(second) or second.startswith(first)


class ConfigRules:
    def check(self, config: CrawlioConfig) -> tuple[ConfigProblem, ...]:
        rules: tuple[Rule, ...] = (
            self.csv_tables_need_columns,
            self.shadow_tables_need_their_own_database,
            self.table_names_are_unique_per_database,
            self.table_locations_do_not_overlap,
            self.column_names_are_unique,
            self.columns_do_not_reuse_partition_key_names,
            self.partition_key_names_are_unique,
        )

        return tuple(problem for rule in rules for problem in rule(config))

    def csv_tables_need_columns(self, config: CrawlioConfig) -> Iterator[ConfigProblem]:
        for index, table in enumerate(config.tables):
            if isinstance(table.format, CsvFormatConfig) and table.columns is None:
                yield ConfigProblem(
                    f"tables[{index}].columns", "csv tables require columns"
                )

    def shadow_tables_need_their_own_database(
        self, config: CrawlioConfig
    ) -> Iterator[ConfigProblem]:
        default_database = config.defaults.database
        for index, table in enumerate(config.tables):
            settings = EffectiveSettings(table, config.defaults)
            if (
                settings.mode is TableMode.SHADOW
                and settings.database == default_database
            ):
                yield ConfigProblem(
                    f"tables[{index}].database",
                    f"shadow tables need a database other than {default_database!r}",
                )

    def table_names_are_unique_per_database(
        self, config: CrawlioConfig
    ) -> Iterator[ConfigProblem]:
        identities = [
            (EffectiveSettings(table, config.defaults).database, table.name)
            for table in config.tables
        ]
        for later, earlier in later_duplicates(identities):
            database, name = identities[later]
            yield ConfigProblem(
                f"tables[{later}].name",
                f"duplicate table {name!r} in database {database!r}, "
                f"already defined by tables[{earlier}]",
            )

    def table_locations_do_not_overlap(
        self, config: CrawlioConfig
    ) -> Iterator[ConfigProblem]:
        for (_, earlier), (later_index, later) in combinations(
            enumerate(config.tables), 2
        ):
            if locations_overlap(earlier.location, later.location):
                yield ConfigProblem(
                    f"tables[{later_index}].location",
                    f"location overlaps table {earlier.name!r} at {earlier.location}",
                )

    def column_names_are_unique(self, config: CrawlioConfig) -> Iterator[ConfigProblem]:
        for table_index, table in enumerate(config.tables):
            columns = table.columns or ()
            names = [stored_column_name(column) for column in columns]
            for later, earlier in later_duplicates(names):
                yield ConfigProblem(
                    f"tables[{table_index}].columns[{later}].name",
                    f"duplicate column {columns[later].name!r} ignoring case, "
                    f"already defined by columns[{earlier}]",
                )

    def columns_do_not_reuse_partition_key_names(
        self, config: CrawlioConfig
    ) -> Iterator[ConfigProblem]:
        for table_index, table in enumerate(config.tables):
            key_names = {
                key.name.lower()
                for key in EffectiveSettings(table, config.defaults).partition_keys
            }
            for column_index, column in enumerate(table.columns or ()):
                if stored_column_name(column) in key_names:
                    yield ConfigProblem(
                        f"tables[{table_index}].columns[{column_index}].name",
                        f"column {column.name!r} has the name of a partition key",
                    )

    def partition_key_names_are_unique(
        self, config: CrawlioConfig
    ) -> Iterator[ConfigProblem]:
        yield from self.duplicate_partition_keys(
            "defaults", config.defaults.partition_keys
        )
        for index, table in enumerate(config.tables):
            yield from self.duplicate_partition_keys(
                f"tables[{index}]", table.partition_keys
            )

    @staticmethod
    def duplicate_partition_keys(
        scope: str, keys: tuple[PartitionKeyConfig, ...] | None
    ) -> Iterator[ConfigProblem]:
        names = [key.name for key in keys or ()]
        for later, earlier in later_duplicates(names):
            yield ConfigProblem(
                f"{scope}.partitionKeys[{later}].name",
                f"duplicate partition key {names[later]!r}, "
                f"already defined by partitionKeys[{earlier}]",
            )
