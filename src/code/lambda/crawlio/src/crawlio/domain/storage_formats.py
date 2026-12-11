from enum import StrEnum

from crawlio.domain.catalog import (
    OPENX_JSON_SERDE,
    OWNER_PARAMETER,
    NewTable,
    PartitionIndex,
    StorageFormat,
)
from crawlio.domain.contract import TableContract
from crawlio.domain.file_format import (
    Compression,
    CsvFormat,
    FileFormat,
    JsonFormat,
    ParquetFormat,
)
from crawlio.domain.identity import TableRef
from crawlio.domain.schema import Schema

PARQUET_INPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
PARQUET_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
PARQUET_SERDE = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
TEXT_INPUT_FORMAT = "org.apache.hadoop.mapred.TextInputFormat"
TEXT_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"
LAZY_SIMPLE_SERDE = "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe"
OPEN_CSV_SERDE = "org.apache.hadoop.hive.serde2.OpenCSVSerde"

CLASSIFICATION_PARAMETER = "classification"
COMPRESSION_TYPE_PARAMETER = "compressionType"
TYPE_OF_DATA_PARAMETER = "typeOfData"
SKIP_HEADER_PARAMETER = "skip.header.line.count"
FILE_TYPE_OF_DATA = "file"
SKIPPED_HEADER_LINE = "1"

PARQUET_STORAGE = StorageFormat(
    PARQUET_INPUT_FORMAT,
    PARQUET_OUTPUT_FORMAT,
    PARQUET_SERDE,
    {"serialization.format": "1"},
)
JSON_STORAGE = StorageFormat(TEXT_INPUT_FORMAT, TEXT_OUTPUT_FORMAT, OPENX_JSON_SERDE)


class Classification(StrEnum):
    PARQUET = "parquet"
    CSV = "csv"
    JSON = "json"


class StorageFormats:
    def for_format(self, file_format: FileFormat) -> StorageFormat:
        match file_format:
            case ParquetFormat():
                return PARQUET_STORAGE
            case CsvFormat():
                return self._csv_storage(file_format)
            case JsonFormat():
                return JSON_STORAGE

    def table_parameters(self, contract: TableContract) -> dict[str, str]:
        file_format = contract.file_format
        parameters = {
            CLASSIFICATION_PARAMETER: self._classification(file_format).value,
            COMPRESSION_TYPE_PARAMETER: self._compression(file_format).value,
            TYPE_OF_DATA_PARAMETER: FILE_TYPE_OF_DATA,
            OWNER_PARAMETER: contract.deployment,
        }
        if isinstance(file_format, CsvFormat) and file_format.has_header:
            parameters[SKIP_HEADER_PARAMETER] = SKIPPED_HEADER_LINE

        return parameters

    def table_schema(self, contract: TableContract, observed: Schema) -> Schema:
        partition_names = {name.lower() for name in contract.layout.names}

        return Schema(
            tuple(
                column
                for column in observed.columns
                if column.name not in partition_names
            )
        )

    def new_table(self, contract: TableContract, schema: Schema) -> NewTable:
        table_schema = self.table_schema(contract, schema)

        return NewTable(
            ref=TableRef(contract.database, contract.name),
            schema=table_schema,
            partition_keys=contract.layout.names,
            location=contract.location,
            storage_format=self.for_format(contract.file_format).for_schema(
                table_schema
            ),
            parameters=self.table_parameters(contract),
            partition_index=self._partition_index(contract),
        )

    @staticmethod
    def _csv_storage(file_format: CsvFormat) -> StorageFormat:
        delimiter = file_format.delimiter
        if file_format.quote_char is None:
            return StorageFormat(
                TEXT_INPUT_FORMAT,
                TEXT_OUTPUT_FORMAT,
                LAZY_SIMPLE_SERDE,
                {"field.delim": delimiter, "serialization.format": delimiter},
            )

        return StorageFormat(
            TEXT_INPUT_FORMAT,
            TEXT_OUTPUT_FORMAT,
            OPEN_CSV_SERDE,
            {"separatorChar": delimiter, "quoteChar": file_format.quote_char},
        )

    @staticmethod
    def _classification(file_format: FileFormat) -> Classification:
        match file_format:
            case ParquetFormat():
                return Classification.PARQUET
            case CsvFormat():
                return Classification.CSV
            case JsonFormat():
                return Classification.JSON

    @staticmethod
    def _compression(file_format: FileFormat) -> Compression:
        match file_format:
            case ParquetFormat():
                return Compression.NONE
            case CsvFormat(compression=compression):
                return compression
            case JsonFormat(compression=compression):
                return compression

    @staticmethod
    def _partition_index(contract: TableContract) -> PartitionIndex | None:
        if contract.partition_index_name is None or not contract.layout.names:
            return None

        return PartitionIndex(contract.partition_index_name, contract.layout.names)
