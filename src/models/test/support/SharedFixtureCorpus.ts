import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

export interface ValidFixture {
    readonly name: string;
    readonly text: string;
}

export interface InvalidFixture extends ValidFixture {
    readonly expectedPath: string | undefined;
}

export type ParsedFixture =
    | { readonly parsed: true; readonly document: unknown }
    | { readonly parsed: false };

const CONFIG_DIRECTORY = join(__dirname, '..', '..', '..', '..', 'shared-fixtures', 'config');
const EXPECTATIONS_FILE = join(CONFIG_DIRECTORY, 'expectations.json');
const JSON_EXTENSION = '.json';

export function validFixtures(): ValidFixture[] {
    return fixturesIn('valid');
}

export function invalidFixtures(): InvalidFixture[] {
    const expectedPaths = readExpectedPaths();

    return fixturesIn('invalid').map((fixture) => ({ ...fixture, expectedPath: expectedPaths[fixture.name] }));
}

export function parseFixture(text: string): ParsedFixture {
    try {
        return { parsed: true, document: JSON.parse(text) };
    } catch (error) {
        if (error instanceof SyntaxError) {
            return { parsed: false };
        }
        throw error;
    }
}

function fixturesIn(directoryName: string): ValidFixture[] {
    const directory = join(CONFIG_DIRECTORY, directoryName);

    return readdirSync(directory)
        .filter((fileName) => fileName.endsWith(JSON_EXTENSION))
        .sort()
        .map((fileName) => ({ name: fileName, text: readFileSync(join(directory, fileName), 'utf8') }));
}

function readExpectedPaths(): Record<string, string | undefined> {
    const expectations: unknown = JSON.parse(readFileSync(EXPECTATIONS_FILE, 'utf8'));
    if (!isStringRecord(expectations)) {
        throw new Error(`${EXPECTATIONS_FILE} must map fixture file names to path strings`);
    }

    return expectations;
}

function isStringRecord(value: unknown): value is Record<string, string> {
    return typeof value === 'object'
        && value !== null
        && !Array.isArray(value)
        && Object.values(value).every((entry) => typeof entry === 'string');
}
