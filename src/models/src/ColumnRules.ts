import { BlankText } from './BlankText';
import { ConfigRuleGroup } from './ConfigRuleGroup';
import { ColumnDefinition, CrawlioConfig, TableConfig } from './CrawlioConfig';
import { RepetitionFinder } from './RepetitionFinder';
import { messageAt, quoted } from './ValidationMessage';

export class ColumnRules implements ConfigRuleGroup {
    private readonly blankText = new BlankText();
    private readonly repetitionFinder = new RepetitionFinder();

    check(config: CrawlioConfig): readonly string[] {
        return config.tables.flatMap((table, index) => this.checkTable(config, table, index));
    }

    private checkTable(config: CrawlioConfig, table: TableConfig, tableIndex: number): string[] {
        const columns = table.columns ?? [];

        return [
            ...this.blankNames(columns, tableIndex),
            ...this.repeatedNames(columns, tableIndex),
            ...this.namesOfPartitionKeys(columns, this.partitionKeyNames(config, table), tableIndex)
        ];
    }

    private blankNames(columns: readonly ColumnDefinition[], tableIndex: number): string[] {
        return columns.flatMap((column, index) => {
            if (!this.blankText.isBlank(column.name)) {
                return [];
            }

            return [messageAt(this.namePointer(tableIndex, index), 'must not be blank')];
        });
    }

    private repeatedNames(columns: readonly ColumnDefinition[], tableIndex: number): string[] {
        const storedNames = columns.map((column) => this.storedName(column));

        return this.repetitionFinder.find(storedNames).map(({ index, firstIndex }) => messageAt(
            this.namePointer(tableIndex, index),
            `duplicate column ${quoted(columns[index].name)} ignoring case, first defined at ${this.namePointer(tableIndex, firstIndex)}`
        ));
    }

    private namesOfPartitionKeys(columns: readonly ColumnDefinition[], partitionKeyNames: ReadonlySet<string>, tableIndex: number): string[] {
        return columns.flatMap((column, index) => {
            if (!partitionKeyNames.has(this.storedName(column))) {
                return [];
            }

            return [messageAt(
                this.namePointer(tableIndex, index),
                `column ${quoted(column.name)} has the name of a partition key, ignoring case`
            )];
        });
    }

    private partitionKeyNames(config: CrawlioConfig, table: TableConfig): ReadonlySet<string> {
        const partitionKeys = table.partitionKeys ?? config.defaults.partitionKeys ?? [];

        return new Set(partitionKeys.map((key) => key.name.toLowerCase()));
    }

    private storedName({ name }: ColumnDefinition): string {
        return this.blankText.strip(name).toLowerCase();
    }

    private namePointer(tableIndex: number, columnIndex: number): string {
        return `/tables/${tableIndex}/columns/${columnIndex}/name`;
    }
}
