import { readFileSync } from 'node:fs';
import { join } from 'node:path';

interface ContractDefault {
    readonly description: string;
    readonly pointer: string;
    readonly value: unknown;
}

interface IntegrityProperty {
    readonly name: string;
    readonly pointer: string;
}

const SCHEMA_PATH = join(__dirname, '..', 'schema', 'crawlio-config.schema.json');

const SCHEMA: unknown = JSON.parse(readFileSync(SCHEMA_PATH, 'utf8'));

const DRAFT_2020_12 = 'https://json-schema.org/draft/2020-12/schema';

const INTEGRITY_PROPERTIES: IntegrityProperty[] = [
    { name: 'the defaults', pointer: '/$defs/Defaults/properties/integrity' },
    { name: 'a table', pointer: '/$defs/Table/properties/integrity' }
];

function contractDefault(description: string, pointer: string, value: unknown): ContractDefault {
    return { description, pointer, value };
}

const CONTRACT_DEFAULTS: ContractDefault[] = [
    contractDefault('a single log sink for sinks', '/properties/sinks/default', [{ type: 'log' }]),
    contractDefault('no globs for exclude', '/$defs/Table/properties/exclude/default', []),
    contractDefault('active for the mode', '/$defs/Defaults/properties/mode/default', 'active'),
    contractDefault('UTC for the timezone', '/$defs/Defaults/properties/timezone/default', 'UTC'),
    contractDefault('no partition keys', '/$defs/Defaults/properties/partitionKeys/default', []),
    contractDefault('1800 seconds of removal grace', '/$defs/Defaults/properties/removalGraceSeconds/default', 1800),
    contractDefault('auto for the evolution preset', '/$defs/EvolutionPolicy/properties/preset/default', 'auto'),
    contractDefault('no evolution overrides', '/$defs/EvolutionPolicy/properties/overrides/default', {}),
    contractDefault('no evolution bootstrap', '/$defs/EvolutionPolicy/properties/bootstrap/default', false),
    contractDefault('the unknown reader for the compatibility readers', '/$defs/Compatibility/properties/readers/default', ['unknown']),
    contractDefault('65536 bytes for the parquet tail', '/$defs/InspectionLimits/properties/parquetTailBytes/default', 65536),
    contractDefault('65536 bytes for the text head', '/$defs/InspectionLimits/properties/textHeadBytes/default', 65536),
    contractDefault('8388608 bytes for the exact count limit', '/$defs/InspectionLimits/properties/exactCountMaxBytes/default', 8388608),
    contractDefault('72 hours of reconcile lookback', '/$defs/ReconcileSettings/properties/lookbackHours/default', 72),
    contractDefault('a comma csv delimiter', '/$defs/CsvFormat/properties/delimiter/default', ','),
    contractDefault('one csv header line', '/$defs/CsvFormat/properties/headerLines/default', 1),
    contractDefault('no csv quote character', '/$defs/CsvFormat/properties/quoteChar/default', null),
    contractDefault('no csv compression', '/$defs/CsvFormat/properties/compression/default', 'none'),
    contractDefault('no json compression', '/$defs/JsonFormat/properties/compression/default', 'none')
];

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null;
}

function valueAt(document: unknown, pointer: string): unknown {
    return pointer
        .split('/')
        .slice(1)
        .reduce<unknown>((current, segment) => (isRecord(current) ? current[segment] : undefined), document);
}

function defaultPointerBehind(pointer: string): string | undefined {
    const node = valueAt(SCHEMA, pointer);
    if (!isRecord(node)) {
        return undefined;
    }
    if ('default' in node) {
        return `${pointer}/default`;
    }

    return typeof node.$ref === 'string' ? defaultPointerBehind(node.$ref.slice(1)) : undefined;
}

function resolvedDefaultAt(pointer: string): unknown {
    const declaringPointer = defaultPointerBehind(pointer);

    return declaringPointer === undefined ? undefined : valueAt(SCHEMA, declaringPointer);
}

function defaultPointersIn(node: unknown, pointer = ''): string[] {
    if (!isRecord(node)) {
        return [];
    }

    return Object.entries(node).flatMap(([key, child]) => [
        ...(key === 'default' ? [`${pointer}/default`] : []),
        ...defaultPointersIn(child, `${pointer}/${key}`)
    ]);
}

describe('the schema document', () => {
    it('is written for the JSON Schema 2020-12 draft', () => {
        expect(valueAt(SCHEMA, '/$schema')).toBe(DRAFT_2020_12);
    });
});

describe('schema default annotations', () => {
    it.each(CONTRACT_DEFAULTS)('declare $description', ({ pointer, value }) => {
        expect(valueAt(SCHEMA, pointer)).toStrictEqual(value);
    });

    it.each(INTEGRITY_PROPERTIES)('declare etag for the integrity of $name', ({ pointer }) => {
        expect(resolvedDefaultAt(pointer)).toBe('etag');
    });

    it('appear nowhere except where the contract names a default', () => {
        const declaredPointers = defaultPointersIn(SCHEMA).sort();
        const integrityPointers = INTEGRITY_PROPERTIES.flatMap(({ pointer }) => defaultPointerBehind(pointer) ?? []);
        const contractPointers = [...CONTRACT_DEFAULTS.map(({ pointer }) => pointer), ...integrityPointers];

        expect(declaredPointers).toEqual([...new Set(contractPointers)].sort());
    });
});
