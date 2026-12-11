import { ConfigValidator } from '../src';
import { pointerOfError, pythonPathOfError, pythonPathOfPointer } from './support/PythonProblemPath';
import { invalidFixtures, parseFixture, validFixtures } from './support/SharedFixtureCorpus';

const validator = new ConfigValidator();

const VALID_FIXTURES = validFixtures();
const INVALID_FIXTURES = invalidFixtures();

interface Verdict {
    readonly rejected: boolean;
    readonly errors: readonly string[];
}

function verdictOn(document: unknown): Verdict {
    const result = validator.validate(document);

    return result.valid ? { errors: [], rejected: false } : { errors: result.errors, rejected: true };
}

describe('PythonProblemPath', () => {
    it.each([
        ['/', 'document'],
        ['/version', 'version'],
        ['/tables/0/columns/1/name', 'tables[0].columns[1].name'],
        ['/tables/12', 'tables[12]'],
        ['/sinks/1/filter/events/0', 'sinks[1].filter.events[0]'],
        ['/defaults/evolution/overrides/typeConflict', 'defaults.evolution.overrides.typeConflict'],
        ['/a~1b/c', 'a/b.c'],
        ['/a~0b', 'a~b'],
        ['/a~01', 'a~1'],
        ['/tables/01/name', 'tables.01.name']
    ])('translates the pointer %s to %s', (pointer, expectedPath) => {
        expect(pythonPathOfPointer(pointer)).toBe(expectedPath);
    });

    it.each([
        ['/tables/0/columns/1/name: duplicate column name', '/tables/0/columns/1/name'],
        ['/: must be a plain JSON object', '/'],
        ['/notes: must NOT have additional properties: notes', '/notes']
    ])('extracts the pointer of the error %s', (error, expectedPointer) => {
        expect(pointerOfError(error)).toBe(expectedPointer);
    });

    it('translates the pointer of an error to a Python path', () => {
        expect(pythonPathOfError('/sinks/1/filter/events: duplicate event')).toBe('sinks[1].filter.events');
    });

    it.each([
        ['/: must NOT have additional properties: "notes"', 'notes'],
        ['/defaults/compatibility: must NOT have additional properties: "reader"', 'defaults.compatibility.reader'],
        ['/tables/0: must NOT have additional properties: "colour"', 'tables[0].colour'],
        ['/: must have required property \'tables\'', 'tables'],
        ['/defaults: must have required property \'database\'', 'defaults.database'],
        ['/tables/0: must have required property \'columns\'', 'tables[0].columns']
    ])('places the named property of the error %s under its parent at %s', (error, expectedPath) => {
        expect(pythonPathOfError(error)).toBe(expectedPath);
    });

    it.each([
        ['/: must be a plain JSON object', 'document'],
        ['/tables: must NOT have fewer than 1 items', 'tables'],
        ['/defaults/database: must match pattern "^[a-z]+$"', 'defaults.database']
    ])('keeps the parent path of the error %s', (error, expectedPath) => {
        expect(pythonPathOfError(error)).toBe(expectedPath);
    });

    it('refuses an error without a pointer', () => {
        expect(() => pointerOfError('no pointer here')).toThrow('no pointer here');
    });
});

describe('shared fixture corpus', () => {
    it('contains valid fixtures', () => {
        expect(VALID_FIXTURES.length).toBeGreaterThan(0);
    });

    it('contains invalid fixtures', () => {
        expect(INVALID_FIXTURES.length).toBeGreaterThan(0);
    });
});

describe.each(VALID_FIXTURES)('valid fixture $name', ({ text }) => {
    it('is accepted by the validator', () => {
        const verdict = verdictOn(JSON.parse(text));

        expect(verdict).toStrictEqual({ errors: [], rejected: false });
    });
});

describe.each(INVALID_FIXTURES)('invalid fixture $name', ({ text, expectedPath }) => {
    const fixture = parseFixture(text);

    it('is rejected', () => {
        const verdict: Verdict = fixture.parsed ? verdictOn(fixture.document) : { errors: [], rejected: true };

        expect(verdict).toMatchObject({ rejected: true });
    });

    if (fixture.parsed && expectedPath !== undefined) {
        it(`reports a problem at ${expectedPath}`, () => {
            const reportedPaths = verdictOn(fixture.document).errors.map(pythonPathOfError);

            expect(reportedPaths).toContain(expectedPath);
        });
    }
});
