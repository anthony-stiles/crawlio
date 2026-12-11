import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { HOURS_PER_DAY, MAXIMUM_LOOKBACK_HOURS, RECEIPT_TTL_DAYS } from '../src';

const SCHEMA_PATH = join(__dirname, '..', 'schema', 'crawlio-config.schema.json');
const LOOKBACK_MAXIMUM_POINTER = '/$defs/ReconcileSettings/properties/lookbackHours/maximum';

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null;
}

function valueAt(document: unknown, pointer: string): unknown {
    return pointer
        .split('/')
        .slice(1)
        .reduce<unknown>((current, segment) => (isRecord(current) ? current[segment] : undefined), document);
}

function schemaLookbackMaximum(): unknown {
    const schema: unknown = JSON.parse(readFileSync(SCHEMA_PATH, 'utf8'));

    return valueAt(schema, LOOKBACK_MAXIMUM_POINTER);
}

describe('the reconcile lookback limit', () => {
    it('leaves one day before the receipts expire', () => {
        const receiptTtlHours = RECEIPT_TTL_DAYS * HOURS_PER_DAY;

        expect(receiptTtlHours - MAXIMUM_LOOKBACK_HOURS).toBe(HOURS_PER_DAY);
    });

    it('is the maximum declared by the schema', () => {
        expect(schemaLookbackMaximum()).toBe(MAXIMUM_LOOKBACK_HOURS);
    });

    it('is 1056 hours in the schema', () => {
        expect(schemaLookbackMaximum()).toBe(1056);
    });
});
