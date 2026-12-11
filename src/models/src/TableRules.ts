import { BucketNameRules } from './BucketNameRules';
import { ConfigRuleGroup } from './ConfigRuleGroup';
import { CrawlioConfig, TableConfig, TableMode } from './CrawlioConfig';
import { messageAt, quoted } from './ValidationMessage';

interface IndexedTable {
    readonly index: number;
    readonly table: TableConfig;
}

export class TableRules implements ConfigRuleGroup {
    private readonly bucketNameRules = new BucketNameRules();

    check(config: CrawlioConfig): readonly string[] {
        return [
            ...this.overlappingLocations(config),
            ...this.duplicateTableNames(config),
            ...this.misplacedShadowTables(config)
        ];
    }

    private overlappingLocations(config: CrawlioConfig): string[] {
        const tablesWithValidBuckets = this.tablesWithValidBuckets(config);

        return tablesWithValidBuckets.flatMap(({ index, table }, position) => {
            const earlier = tablesWithValidBuckets.slice(0, position).find((candidate) => this.overlap(candidate.table, table));

            return earlier === undefined ? [] : [this.overlapMessage(config, earlier.index, index)];
        });
    }

    private tablesWithValidBuckets(config: CrawlioConfig): readonly IndexedTable[] {
        return config.tables
            .map((table, index): IndexedTable => ({ index, table }))
            .filter(({ table }) => this.bucketNameRules.hasValidBucket(table.location));
    }

    private duplicateTableNames(config: CrawlioConfig): string[] {
        return config.tables.flatMap((table, index) => {
            const isDuplicate = this.earlierTables(config, index).some((earlier) => this.sameQualifiedName(config, earlier, table));

            return isDuplicate ? [this.duplicateMessage(config, index)] : [];
        });
    }

    private misplacedShadowTables(config: CrawlioConfig): string[] {
        return config.tables.flatMap((table, index) => {
            const isMisplaced = this.modeOf(config, table) === 'shadow' && this.databaseOf(config, table) === config.defaults.database;

            return isMisplaced ? [this.shadowMessage(config, index)] : [];
        });
    }

    private earlierTables(config: CrawlioConfig, index: number): readonly TableConfig[] {
        return config.tables.slice(0, index);
    }

    private overlap(first: TableConfig, second: TableConfig): boolean {
        return first.location.startsWith(second.location) || second.location.startsWith(first.location);
    }

    private sameQualifiedName(config: CrawlioConfig, first: TableConfig, second: TableConfig): boolean {
        return first.name === second.name && this.databaseOf(config, first) === this.databaseOf(config, second);
    }

    private databaseOf(config: CrawlioConfig, table: TableConfig): string {
        return table.database ?? config.defaults.database;
    }

    private modeOf(config: CrawlioConfig, table: TableConfig): TableMode {
        return table.mode ?? config.defaults.mode ?? 'active';
    }

    private overlapMessage(config: CrawlioConfig, earlierIndex: number, laterIndex: number): string {
        const earlier = config.tables[earlierIndex].location;
        const later = config.tables[laterIndex].location;
        const [outer, inner] = earlier.length <= later.length ? [earlier, later] : [later, earlier];

        return messageAt(
            this.pointerTo(laterIndex, 'location'),
            `overlaps ${this.pointerTo(earlierIndex, 'location')} (${quoted(outer)} contains ${quoted(inner)})`
        );
    }

    private duplicateMessage(config: CrawlioConfig, index: number): string {
        const table = config.tables[index];

        return messageAt(
            this.pointerTo(index, 'name'),
            `duplicate table name "${table.name}" in database "${this.databaseOf(config, table)}"`
        );
    }

    private shadowMessage(config: CrawlioConfig, index: number): string {
        return messageAt(
            this.pointerTo(index, 'database'),
            `shadow table needs its own database that differs from the default database "${config.defaults.database}"`
        );
    }

    private pointerTo(index: number, property: keyof TableConfig): string {
        return `/tables/${index}/${property}`;
    }
}
