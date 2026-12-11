from crawlio.domain.contract import TableContract
from crawlio.domain.file_format import CsvFormat, JsonFormat, ParquetFormat
from crawlio.formats.csv import CsvInspector
from crawlio.formats.inspection import FileInspector
from crawlio.formats.json_lines import JsonLinesInspector
from crawlio.formats.parquet import FooterDecoder, ParquetInspector


class InspectorFactoryError(ValueError):
    pass


class InspectorFactory:
    def __init__(self, footer_decoder: FooterDecoder) -> None:
        self._footer_decoder = footer_decoder

    def for_contract(self, contract: TableContract) -> FileInspector:
        match contract.file_format:
            case ParquetFormat():
                return ParquetInspector(self._footer_decoder, contract.inspection)
            case CsvFormat() as file_format:
                return self._csv_inspector(contract, file_format)
            case JsonFormat() as file_format:
                return JsonLinesInspector(file_format, contract.inspection)

    @staticmethod
    def _csv_inspector(contract: TableContract, file_format: CsvFormat) -> CsvInspector:
        if contract.baseline is None:
            raise InspectorFactoryError(
                f"csv table {contract.qualified_name} has no baseline columns"
            )

        return CsvInspector(file_format, contract.baseline, contract.inspection)
