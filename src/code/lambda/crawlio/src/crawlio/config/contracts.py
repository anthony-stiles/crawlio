from crawlio.config.document import (
    ColumnConfig,
    CrawlioConfig,
    CsvFormatConfig,
    FormatConfig,
    JsonFormatConfig,
    ParquetFormatConfig,
    TableConfig,
)
from crawlio.config.settings import EffectiveSettings
from crawlio.domain.contract import TableContract
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.layout import S3Location
from crawlio.domain.schema import Column, Schema


class ContractBuilder:
    def build(self, config: CrawlioConfig) -> tuple[TableContract, ...]:
        return tuple(self.contract_for(config, table) for table in config.tables)

    def contract_for(self, config: CrawlioConfig, table: TableConfig) -> TableContract:
        settings = EffectiveSettings(table, config.defaults)

        return TableContract(
            deployment=config.deployment,
            database=settings.database,
            name=table.name,
            location=S3Location.parse(table.location),
            layout=settings.layout,
            file_format=self.file_format(table.format),
            baseline=self.baseline(table.columns),
            evolution=settings.evolution,
            mode=settings.mode,
            timezone=settings.timezone,
            inspection=settings.inspection,
            removal_grace=settings.removal_grace,
            reconcile_lookback=settings.reconcile_lookback,
            exclude=table.exclude or (),
            partition_index_name=settings.partition_index_name,
            integrity=settings.integrity,
        )

    @staticmethod
    def file_format(format_config: FormatConfig) -> FileFormat:
        match format_config:
            case ParquetFormatConfig():
                return ParquetFormat()
            case CsvFormatConfig():
                return CsvFormat(
                    format_config.delimiter,
                    format_config.header_lines,
                    format_config.quote_char,
                    Compression(format_config.compression),
                )
            case JsonFormatConfig():
                return JsonFormat(Compression(format_config.compression))

    @staticmethod
    def baseline(columns: tuple[ColumnConfig, ...] | None) -> Schema | None:
        if columns is None:
            return None

        return Schema(tuple(Column.of(column.name, column.type) for column in columns))
