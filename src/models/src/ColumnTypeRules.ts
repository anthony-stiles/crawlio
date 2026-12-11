import { ConfigRuleGroup } from './ConfigRuleGroup';
import { ColumnDefinition, CrawlioConfig, TableConfig } from './CrawlioConfig';
import { HiveTypeParser } from './HiveTypeParser';
import { messageAt, quoted } from './ValidationMessage';

export class ColumnTypeRules implements ConfigRuleGroup {
    private readonly hiveTypeParser = new HiveTypeParser();

    check(config: CrawlioConfig): readonly string[] {
        return config.tables.flatMap((table, index) => this.invalidTypesIn(table, index));
    }

    private invalidTypesIn(table: TableConfig, tableIndex: number): string[] {
        return (table.columns ?? []).flatMap((column, index) => this.invalidTypeOf(column, tableIndex, index));
    }

    private invalidTypeOf({ type }: ColumnDefinition, tableIndex: number, columnIndex: number): string[] {
        const violation = this.hiveTypeParser.violationIn(type);
        if (violation === null) {
            return [];
        }

        return [messageAt(`/tables/${tableIndex}/columns/${columnIndex}/type`, `invalid Hive type ${quoted(type)}: ${violation}`)];
    }
}
