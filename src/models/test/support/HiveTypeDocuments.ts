import { JsonObject, documentWith } from './ConfigDocument';

export interface ColumnTable {
    readonly format: string;
    readonly index: number;
}

const CSV_TABLE_INDEX = 1;

export const COLUMN_TABLES: ColumnTable[] = [
    { format: 'parquet', index: 0 },
    { format: 'csv', index: CSV_TABLE_INDEX },
    { format: 'json', index: 2 }
];

export function columnTypePointer(tableIndex: number, columnIndex = 0): string {
    return `/tables/${tableIndex}/columns/${columnIndex}/type`;
}

export function columnsTyped(...types: string[]): JsonObject[] {
    return types.map((type, position) => ({ name: `column_${position}`, type }));
}

export function documentWithColumnTypes(tableIndex: number, ...types: string[]): JsonObject {
    return documentWith(`/tables/${tableIndex}/columns`, columnsTyped(...types));
}

export function documentWithColumnType(type: string): JsonObject {
    return documentWithColumnTypes(CSV_TABLE_INDEX, type);
}
