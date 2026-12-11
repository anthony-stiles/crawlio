import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig, TableConfig } from './CrawlioConfig';
import { messageAt, quoted } from './ValidationMessage';

const DEFAULT_DELIMITER = ',';

export class CsvFormatRules implements ConfigRuleGroup {
    check(config: CrawlioConfig): readonly string[] {
        return config.tables.flatMap((table, index) => this.quoteCharEqualToDelimiter(table, index));
    }

    private quoteCharEqualToDelimiter({ format }: TableConfig, tableIndex: number): string[] {
        if (format.type !== 'csv') {
            return [];
        }
        const delimiter = format.delimiter ?? DEFAULT_DELIMITER;
        if (format.quoteChar !== delimiter) {
            return [];
        }

        return [messageAt(`/tables/${tableIndex}/format/quoteChar`, `must differ from the delimiter ${quoted(delimiter)}`)];
    }
}
