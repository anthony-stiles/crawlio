import { CrawlioCatalogDatabase } from '../../lib';

const DATABASE_NUMBER_WIDTH = 3;
const TABLE_NUMBER_WIDTH = 4;

export function countFromOne(count: number): number[] {
    return Array.from({ length: count }, (_unused, index) => index + 1);
}

export function databaseNamesOf(count: number): string[] {
    return countFromOne(count).map((number) => `scale_database_${String(number).padStart(DATABASE_NUMBER_WIDTH, '0')}`);
}

export function tableNamesOf(count: number): string[] {
    return countFromOne(count).map((number) => `scale_table_${String(number).padStart(TABLE_NUMBER_WIDTH, '0')}`);
}

export function catalogOf(databaseCount: number, tablesPerDatabase: number, exclusiveCount = 0): CrawlioCatalogDatabase[] {
    const listedCount = databaseCount - exclusiveCount;

    return databaseNamesOf(databaseCount).map((name, index) =>
        index < listedCount ? { name, tables: tableNamesOf(tablesPerDatabase) } : { name, exclusive: true }
    );
}
