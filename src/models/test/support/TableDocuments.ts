import { JsonObject, documentWith } from './ConfigDocument';

export function parquetTable(name: string, location: string, extraSettings: JsonObject = {}): JsonObject {
    return { name, location, format: { type: 'parquet' }, ...extraSettings };
}

export function documentWithTables(...tables: JsonObject[]): JsonObject {
    return documentWith('/tables', tables);
}

export function columnsNamed(...names: string[]): JsonObject[] {
    return names.map((name) => ({ name, type: 'string' }));
}

export function partitionKeysNamed(...names: string[]): JsonObject[] {
    return names.map((name) => ({ name, segment: `${name}={value}` }));
}
