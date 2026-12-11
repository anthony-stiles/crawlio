import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { isAtLeast } from './support/DottedVersion';

const UNICODE_VERSION_FILE = join(__dirname, '..', '..', '..', 'shared-fixtures', 'unicode-version.json');

function pythonUnicodeVersion(): string {
    const fixture: unknown = JSON.parse(readFileSync(UNICODE_VERSION_FILE, 'utf8'));
    if (typeof fixture !== 'object' || fixture === null || !('pythonUnicodeVersion' in fixture) || typeof fixture.pythonUnicodeVersion !== 'string') {
        throw new Error(`${UNICODE_VERSION_FILE} must be { "pythonUnicodeVersion": "<dot-separated version>" }`);
    }

    return fixture.pythonUnicodeVersion;
}

function nodeUnicodeVersion(): string {
    const version = process.versions.unicode;
    if (version === undefined) {
        throw new Error('This Node does not report its Unicode version in process.versions.unicode');
    }

    return version;
}

describe('Unicode version guard', () => {
    it('finds a dot-separated numeric Unicode version of Python', () => {
        expect(pythonUnicodeVersion()).toMatch(/^\d+(\.\d+)*$/);
    });

    it('runs on a Node whose Unicode version is not older than the one of Python', () => {
        const nodeVersion = nodeUnicodeVersion();
        const pythonVersion = pythonUnicodeVersion();

        if (!isAtLeast(nodeVersion, pythonVersion)) {
            throw new Error(`Node's Unicode version ${nodeVersion} is older than Python's ${pythonVersion}; the TS validator could become laxer on name collisions`);
        }
    });
});

describe('dotted version comparison', () => {
    it.each([
        ['16.0.0', '16.0.0'],
        ['17.0', '16.0.0'],
        ['16', '16.0.0'],
        ['16.0.0', '16.0'],
        ['16.0.1', '16.0'],
        ['16.10', '16.9'],
        ['17', '16.9.9']
    ])('finds %s at least %s', (version, minimum) => {
        expect(isAtLeast(version, minimum)).toBe(true);
    });

    it.each([
        ['15.1', '16.0.0'],
        ['16.0', '16.0.1'],
        ['16', '16.0.1'],
        ['16.9', '16.10'],
        ['9.0', '16.0.0']
    ])('finds %s older than %s', (version, minimum) => {
        expect(isAtLeast(version, minimum)).toBe(false);
    });

    it.each(['', '16.', '16.x', 'v16'])('refuses the version %j', (version) => {
        expect(() => isAtLeast(version, '16.0.0')).toThrow('dot-separated numeric version');
    });
});
