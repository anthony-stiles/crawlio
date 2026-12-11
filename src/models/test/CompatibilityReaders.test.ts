import { allowedValuesAt, sorted } from './support/AllowedValues';
import { ConfigDocument, JsonObject, JsonValue, documentWith } from './support/ConfigDocument';
import { Acceptance, acceptance } from './support/ConfigCases';
import { SCOPES } from './support/ConfigScopes';
import { ALL_COMPATIBILITY_READERS, NAMED_COMPATIBILITY_READERS } from './support/ConfigVocabulary';
import { verifyAcceptances } from './support/CaseVerification';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface AcceptedCompatibility {
    readonly description: string;
    readonly compatibility: JsonValue;
}

interface RejectedCompatibility extends AcceptedCompatibility {
    readonly errorPointer: string;
    readonly messageFragments: readonly string[];
}

interface ScopeReaders {
    readonly scopePath: string;
    readonly names: readonly string[];
}

const COMPATIBILITY = '/compatibility';

const READERS = `${COMPATIBILITY}/readers`;

const DEFAULTS_READERS = '/defaults/compatibility/readers';

function readersOf(...names: string[]): JsonObject {
    return { readers: names };
}

function acceptedCompatibility(description: string, compatibility: JsonValue): AcceptedCompatibility {
    return { description, compatibility };
}

function rejectedCompatibility(description: string, compatibility: JsonValue, errorPointer: string, ...messageFragments: string[]): RejectedCompatibility {
    return { description, compatibility, errorPointer, messageFragments };
}

function documentWithReaders(...scopes: ScopeReaders[]): JsonObject {
    return scopes
        .reduce((document, { scopePath, names }) => document.set(`${scopePath}${COMPATIBILITY}`, readersOf(...names)), ConfigDocument.valid())
        .build();
}

function readersAt(scopePath: string, ...names: string[]): ScopeReaders {
    return { scopePath, names };
}

const ACCEPTED_COMPATIBILITIES: AcceptedCompatibility[] = [
    ...NAMED_COMPATIBILITY_READERS.map((reader) => acceptedCompatibility(`the ${reader} reader alone`, readersOf(reader))),
    acceptedCompatibility('the unknown reader alone', readersOf('unknown')),
    acceptedCompatibility('two named readers', readersOf('spark-3.5', 'spark-4')),
    acceptedCompatibility('every named reader', readersOf(...NAMED_COMPATIBILITY_READERS)),
    acceptedCompatibility('every named reader in reverse order', readersOf(...[...NAMED_COMPATIBILITY_READERS].reverse())),
    acceptedCompatibility('no readers', {})
];

const REJECTED_COMPATIBILITIES: RejectedCompatibility[] = [
    rejectedCompatibility('an empty readers list', readersOf(), READERS),
    rejectedCompatibility('a reader listed twice', readersOf('spark-4', 'spark-4'), READERS),
    rejectedCompatibility('a reader listed twice around another', readersOf('athena-v3', 'spark-4', 'athena-v3'), READERS),
    rejectedCompatibility('unknown listed twice', readersOf('unknown', 'unknown'), READERS),
    rejectedCompatibility('spark without its minor version', readersOf('spark-3'), `${READERS}/0`),
    rejectedCompatibility('a capitalised reader', readersOf('Athena-v3'), `${READERS}/0`),
    rejectedCompatibility('an upper case spark reader', readersOf('SPARK-4'), `${READERS}/0`),
    rejectedCompatibility('unknown in capitals', readersOf('UNKNOWN'), `${READERS}/0`),
    rejectedCompatibility('capitalised unknown next to a named reader', readersOf('Unknown', 'spark-4'), `${READERS}/0`),
    rejectedCompatibility('a reader and its upper case copy', readersOf('spark-4', 'SPARK-4'), `${READERS}/1`),
    rejectedCompatibility('a reader with a trailing space', readersOf('spark-4 '), `${READERS}/0`),
    rejectedCompatibility('a reader with a leading space', readersOf(' spark-4'), `${READERS}/0`),
    rejectedCompatibility('unknown with a trailing line feed', readersOf('unknown\n'), `${READERS}/0`),
    rejectedCompatibility('a reader with an underscore in place of the hyphen', readersOf('spark_4'), `${READERS}/0`),
    rejectedCompatibility('spark 3.5 without the hyphen', readersOf('spark3.5'), `${READERS}/0`),
    rejectedCompatibility('spark 3.5 with a patch version', readersOf('spark-3.5.1'), `${READERS}/0`),
    rejectedCompatibility('athena without its version', readersOf('athena'), `${READERS}/0`),
    rejectedCompatibility('unknown listed around a named reader', readersOf('unknown', 'spark-4', 'unknown'), READERS),
    rejectedCompatibility('true as a reader', { readers: [true]}, `${READERS}/0`),
    rejectedCompatibility('a list inside the readers', { readers: [['spark-4']]}, `${READERS}/0`),
    rejectedCompatibility('an object as a reader', { readers: [{ name: 'spark-4' }]}, `${READERS}/0`),
    rejectedCompatibility('a reader that crawlio does not know after a valid one', readersOf('spark-4', 'presto'), `${READERS}/1`),
    rejectedCompatibility('an empty reader name', readersOf(''), `${READERS}/0`),
    rejectedCompatibility('a reader written as a number', { readers: [4]}, `${READERS}/0`),
    rejectedCompatibility('null as a reader', { readers: [null]}, `${READERS}/0`),
    rejectedCompatibility('null readers', { readers: null }, READERS),
    rejectedCompatibility('readers written as a string', { readers: 'spark-4' }, READERS),
    rejectedCompatibility('readers written as an object', { readers: {}}, READERS),
    rejectedCompatibility('a compatibility that is null', null, COMPATIBILITY),
    rejectedCompatibility('a compatibility that is a list of readers', ['spark-4'], COMPATIBILITY),
    rejectedCompatibility('a compatibility that is a string', 'spark-4', COMPATIBILITY),
    rejectedCompatibility('a property besides readers', { readers: ['spark-4'], engine: 'spark' }, COMPATIBILITY, 'engine'),
    ...NAMED_COMPATIBILITY_READERS.map((reader) => rejectedCompatibility(`unknown before ${reader}`, readersOf('unknown', reader), READERS, 'unknown')),
    ...NAMED_COMPATIBILITY_READERS.map((reader) => rejectedCompatibility(`unknown after ${reader}`, readersOf(reader, 'unknown'), READERS, 'unknown')),
    rejectedCompatibility('unknown between named readers', readersOf('athena-v3', 'unknown', 'hive-3'), READERS, 'unknown'),
    rejectedCompatibility('unknown with every named reader', readersOf('unknown', ...NAMED_COMPATIBILITY_READERS), READERS, 'unknown')
];

const ACCEPTED_COMBINATIONS: Acceptance[] = [
    acceptance('different readers in the defaults and in a table', documentWithReaders(readersAt('/defaults', 'athena-v3', 'spark-4'), readersAt('/tables/0', 'spark-3.5'))),
    acceptance('named readers in a table under unknown defaults', documentWithReaders(readersAt('/defaults', 'unknown'), readersAt('/tables/0', 'spark-4'))),
    acceptance('unknown in a table under named defaults', documentWithReaders(readersAt('/defaults', 'spark-4'), readersAt('/tables/0', 'unknown'))),
    acceptance('the same readers in the defaults and in a table', documentWithReaders(readersAt('/defaults', 'spark-4'), readersAt('/tables/0', 'spark-4'))),
    acceptance('readers in every table and none in the defaults', documentWithReaders(readersAt('/tables/0', 'hive-3'), readersAt('/tables/1', 'spark-4'), readersAt('/tables/2', 'unknown'))),
    acceptance('an empty compatibility in a table under named defaults', ConfigDocument.valid()
        .set('/defaults/compatibility', readersOf('spark-4'))
        .set('/tables/0/compatibility', {})
        .build())
];

describe.each(SCOPES)('compatibility in $name', ({ path }) => {
    it.each(ACCEPTED_COMPATIBILITIES)('accepts $description', ({ compatibility }) => {
        const document = documentWith(`${path}${COMPATIBILITY}`, compatibility);

        expectAccepted(document);
    });

    it.each(REJECTED_COMPATIBILITIES)('rejects $description', ({ compatibility, errorPointer, messageFragments }) => {
        const document = documentWith(`${path}${COMPATIBILITY}`, compatibility);

        expectErrorAt(document, `${path}${errorPointer}`, ...messageFragments);
    });

    it('names exactly the five readers as allowed when rejecting an unknown reader', () => {
        const document = documentWith(`${path}${COMPATIBILITY}`, readersOf('spark-3'));

        const allowedReaders = allowedValuesAt(document, `${path}${READERS}/0`);

        expect(allowedReaders).toEqual(sorted(ALL_COMPATIBILITY_READERS));
    });
});

describe('compatibility in the defaults and in tables together', () => {
    verifyAcceptances(ACCEPTED_COMBINATIONS);

    it('reports a mix of unknown and a named reader in the defaults once however many tables inherit it', () => {
        const document = documentWithReaders(readersAt('/defaults', 'unknown', 'spark-4'));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(DEFAULTS_READERS, 'unknown')]);
    });

    it('reports only the defaults when a table replaces the mixed readers with valid ones', () => {
        const document = documentWithReaders(readersAt('/defaults', 'unknown', 'spark-4'), readersAt('/tables/0', 'spark-4'));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(DEFAULTS_READERS, 'unknown')]);
    });

    it('reports only the table when its readers are mixed and the defaults are valid', () => {
        const document = documentWithReaders(readersAt('/defaults', 'spark-4'), readersAt('/tables/1', 'unknown', 'hive-3'));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`/tables/1${READERS}`, 'unknown')]);
    });

    it('reports only the table when it mixes unknown with a named reader under defaults of unknown alone', () => {
        const document = documentWithReaders(readersAt('/defaults', 'unknown'), readersAt('/tables/1', 'unknown', 'spark-4'));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`/tables/1${READERS}`, 'unknown')]);
    });

    it('does not merge the readers of a table into the named readers of the defaults', () => {
        const document = documentWithReaders(readersAt('/defaults', 'spark-4'), readersAt('/tables/0', 'unknown'), readersAt('/tables/1', 'hive-3'));

        expectAccepted(document);
    });

    it('reports the mixed defaults and no error for a table whose own readers are unknown alone', () => {
        const document = documentWithReaders(readersAt('/defaults', 'unknown', 'hive-3'), readersAt('/tables/0', 'unknown'));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(DEFAULTS_READERS, 'unknown')]);
    });

    it('reports the defaults first and then every mixed table in order', () => {
        const document = documentWithReaders(
            readersAt('/defaults', 'unknown', 'spark-4'),
            readersAt('/tables/0', 'hive-3', 'unknown'),
            readersAt('/tables/1', 'spark-4'),
            readersAt('/tables/2', 'unknown', 'athena-v3')
        );

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(DEFAULTS_READERS, 'unknown'),
            errorAt(`/tables/0${READERS}`, 'unknown'),
            errorAt(`/tables/2${READERS}`, 'unknown')
        ]);
    });
});
