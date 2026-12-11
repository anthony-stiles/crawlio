import { ConfigValidator } from '../src';
import { ConfigDocument } from './support/ConfigDocument';
import { CorpusEntry, readCorpusEntries, readCorpusEntriesIfPresent } from './support/PartitionPatternCorpus';
import { pythonPathOfError } from './support/PythonProblemPath';

type PatternAndOrigin = [pattern: string, origin: string];

const MINIMUM_CORPUS_ENTRIES = 300;
const PATTERN_PATH = 'defaults.partitionKeys[0].pattern';
const validator = new ConfigValidator();

const ENTRIES = readCorpusEntriesIfPresent();
const ACCEPTED_PATTERNS = ENTRIES.filter(({ accepted }) => accepted).map(patternAndOrigin);
const REJECTED_PATTERNS = ENTRIES.filter(({ accepted }) => !accepted).map(patternAndOrigin);

function patternAndOrigin({ pattern, origin }: CorpusEntry): PatternAndOrigin {
    return [pattern, origin];
}

function documentWithPattern(pattern: string): unknown {
    return ConfigDocument.valid()
        .set('/defaults/partitionKeys', [{ name: 'dt', segment: 'dt={value}', pattern }])
        .build();
}

describe('partition pattern corpus', () => {
    it('is found in the shared fixtures', () => {
        expect(readCorpusEntries()).toBeInstanceOf(Array);
    });

    it(`has at least ${MINIMUM_CORPUS_ENTRIES} entries`, () => {
        expect(readCorpusEntries().length).toBeGreaterThanOrEqual(MINIMUM_CORPUS_ENTRIES);
    });
});

if (ACCEPTED_PATTERNS.length > 0) {
    describe('partition pattern corpus entries expected to be accepted', () => {
        it.each(ACCEPTED_PATTERNS)('validator accepts %j (%s)', (pattern) => {
            const result = validator.validate(documentWithPattern(pattern));

            expect(result).toMatchObject({ valid: true });
        });

        it.each(ACCEPTED_PATTERNS)('JavaScript compiles %j (%s) with the u flag', (pattern) => {
            expect(() => new RegExp(pattern, 'u')).not.toThrow();
        });
    });
}

if (REJECTED_PATTERNS.length > 0) {
    describe('partition pattern corpus entries expected to be rejected', () => {
        it.each(REJECTED_PATTERNS)('validator rejects %j (%s) with exactly one problem at the pattern', (pattern) => {
            const result = validator.validate(documentWithPattern(pattern));

            const reportedPaths = result.valid ? [] : result.errors.map(pythonPathOfError);

            expect(result.valid).toBe(false);
            expect(reportedPaths).toEqual([PATTERN_PATH]);
        });
    });
}
