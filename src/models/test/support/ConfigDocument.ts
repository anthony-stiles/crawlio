export type JsonValue = string | number | boolean | null | JsonValue[] | JsonObject;

export interface JsonObject {
    [key: string]: JsonValue;
}

type JsonContainer = JsonObject | JsonValue[];

interface Location {
    readonly parent: JsonContainer;
    readonly key: string;
}

export class ConfigDocument {
    private readonly root: JsonObject = validDocument();

    static valid(): ConfigDocument {
        return new ConfigDocument();
    }

    set(pointer: string, value: JsonValue): this {
        const { parent, key } = this.locate(pointer);
        if (Array.isArray(parent)) {
            parent[Number(key)] = value;
        } else {
            parent[key] = value;
        }

        return this;
    }

    remove(pointer: string): this {
        const { parent, key } = this.locate(pointer);
        if (Array.isArray(parent)) {
            parent.splice(Number(key), 1);
        } else {
            delete parent[key];
        }

        return this;
    }

    build(): JsonObject {
        return structuredClone(this.root);
    }

    private locate(pointer: string): Location {
        const segments = pointer.split('/').slice(1);
        const key = segments[segments.length - 1];
        const parentSegments = segments.slice(0, -1);
        const parent = parentSegments.reduce<JsonValue>((current, segment) => childOf(current, segment, pointer), this.root);
        if (!isContainer(parent)) {
            throw new Error(`Pointer ${pointer} has no container in the valid document`);
        }

        return { parent, key };
    }
}

export function documentWith(pointer: string, value: JsonValue): JsonObject {
    return ConfigDocument.valid().set(pointer, value).build();
}

export function documentWithout(pointer: string): JsonObject {
    return ConfigDocument.valid().remove(pointer).build();
}

function childOf(value: JsonValue, segment: string, pointer: string): JsonValue {
    const child = isContainer(value) ? readChild(value, segment) : undefined;
    if (child === undefined) {
        throw new Error(`Pointer ${pointer} does not exist in the valid document`);
    }

    return child;
}

function readChild(container: JsonContainer, segment: string): JsonValue | undefined {
    if (Array.isArray(container)) {
        return container[Number(segment)];
    }

    return container[segment];
}

function isContainer(value: JsonValue): value is JsonContainer {
    return typeof value === 'object' && value !== null;
}

function validDocument(): JsonObject {
    return {
        version: 1,
        deployment: 'example-prod',
        defaults: {
            database: 'example_lake',
            mode: 'active',
            timezone: 'UTC',
            partitionKeys: [
                { name: 'arrivalyear', segment: 'arrivalYear={value}', pattern: '\\d{4}' },
                { name: 'arrivalmonth', segment: 'arrivalMonth={value}', pattern: '\\d{2}' }
            ],
            partitionIndex: { name: 'example_partition_index' },
            evolution: {
                preset: 'manual',
                overrides: {},
                bootstrap: false
            },
            inspection: {
                parquetTailBytes: 65536,
                textHeadBytes: 65536,
                exactCountMaxBytes: 8388608
            },
            removalGraceSeconds: 1800,
            reconcile: { lookbackHours: 72 }
        },
        tables: [
            {
                name: 'inventory',
                location: 's3://example-lake/lake/inventory/',
                format: { type: 'parquet' }
            },
            {
                name: 'rates',
                location: 's3://example-lake/lake/rates/',
                format: {
                    type: 'csv',
                    delimiter: ',',
                    headerLines: 1,
                    quoteChar: null,
                    compression: 'none'
                },
                columns: [
                    { name: 'comp_cd', type: 'string' },
                    { name: 'rate', type: 'double' }
                ]
            },
            {
                name: 'customers',
                location: 's3://example-lake/lake/customers/',
                format: { type: 'json', compression: 'gzip' },
                exclude: ['**/*.tmp']
            }
        ],
        sinks: [
            { type: 'log' },
            {
                type: 'eventbridge',
                busName: 'crawlio-events',
                filter: {
                    events: ['PartitionAvailable', 'SchemaChanged'],
                    origins: ['notification', 'reconcile'],
                    modes: ['active']
                }
            }
        ]
    };
}
