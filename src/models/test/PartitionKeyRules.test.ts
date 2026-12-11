import { ConfigDocument, JsonObject, documentWith } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { verifyAcceptances, verifyRejections } from './support/CaseVerification';
import { partitionKeysNamed } from './support/TableDocuments';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface PatternScope {
    readonly name: string;
    readonly keysPath: string;
}

interface PatternCase {
    readonly description: string;
    readonly pattern: string;
}

const PATTERN_SCOPES: PatternScope[] = [
    { name: 'defaults', keysPath: '/defaults/partitionKeys' },
    { name: 'a table', keysPath: '/tables/2/partitionKeys' }
];

const UNCOMPILABLE_PATTERNS: PatternCase[] = [
    { description: 'an unclosed group', pattern: '(' },
    { description: 'an unclosed character class', pattern: '[a-' },
    { description: 'a quantifier with nothing to repeat', pattern: '*a' },
    { description: 'a plus with nothing to repeat', pattern: '+' },
    { description: 'a repetition range that runs backwards', pattern: 'a{2,1}' },
    { description: 'a closing parenthesis without a group', pattern: ')' },
    { description: 'a trailing backslash', pattern: '\\' },
    { description: 'a character range that runs backwards', pattern: '[z-a]' },
    { description: 'a quantifier on a quantifier', pattern: 'a**' },
    { description: 'an unclosed lookbehind', pattern: '(?<=a' }
];

const COMPILABLE_PATTERNS: PatternCase[] = [
    { description: 'four digits', pattern: '\\d{4}' },
    { description: 'two digits in a character class', pattern: '[0-9]{2}' },
    { description: 'a non-capturing group with alternatives', pattern: '(?:a|b)+' },
    { description: 'anchored digits', pattern: '^\\d+$' },
    { description: 'a negated character class', pattern: '[^/]+' },
    { description: 'any characters', pattern: '.+' },
    { description: 'a date with a hyphen', pattern: '\\d{4}-\\d{2}' },
    { description: 'a capturing group', pattern: '(\\d{4})' },
    { description: 'alternatives without a group', pattern: 'a|b' }
];

const ACCEPTED_BY_JAVASCRIPT_AND_PYTHON: PatternCase[] = [
    { description: 'a nested quantifier that backtracks catastrophically', pattern: '(a+)+$' },
    { description: 'overlapping alternatives under a quantifier that backtrack catastrophically', pattern: '(a|aa)+$' },
    { description: 'a star of a star followed by a literal', pattern: '(.*)*x' },
    { description: 'a repeated digit group followed by digits', pattern: '(\\d+)*\\d{2}$' },
    { description: 'a lookahead after digits', pattern: '\\d{4}(?=-)' },
    { description: 'a hexadecimal escape', pattern: '\\x41' },
    { description: 'a four digit unicode escape', pattern: '\\u0041' },
    { description: 'a hundred thousand literal characters', pattern: 'a'.repeat(100 * 1024) },
    { description: 'twenty thousand alternatives', pattern: Array.from({ length: 20000 }, () => 'a').join('|') },
    { description: 'a thousand capturing groups', pattern: '()'.repeat(1000) }
];

const REJECTED_BY_PORTABLE_GRAMMAR_ACCEPTED_BY_JAVASCRIPT_AND_PYTHON: PatternCase[] = [
    { description: 'a negative lookbehind', pattern: '(?<!a)b' },
    { description: 'a positive lookbehind', pattern: '(?<=a)b' },
    { description: 'a modifier group that turns a flag off', pattern: '(?-i:a)' },
    { description: 'a modifier group that turns a flag on', pattern: '(?s:a)' },
    { description: 'an opening brace that starts no repetition', pattern: '{' },
    { description: 'a repetition without an upper bound that is never closed', pattern: 'a{1,' },
    { description: 'a repetition without a lower bound', pattern: 'a{,3}' },
    { description: 'a POSIX class name inside a character class', pattern: '[[:alpha:]]' },
    { description: 'a backreference to a group that exists', pattern: '(\\d{4})(\\d{2})\\2' },
    { description: 'a repetition of 65536', pattern: 'a{65536}' },
    { description: 'a repetition of 1001', pattern: 'a{1001}' },
    { description: 'a thousand and one capturing groups', pattern: '()'.repeat(1001) },
    { description: 'a start-of-input escape', pattern: '\\Aa' },
    { description: 'an escaped hyphen outside a class', pattern: 'a\\-b' },
    { description: 'a lone closing brace', pattern: 'a}' },
    { description: 'a lone closing bracket', pattern: 'a]' },
    { description: 'a quantified lookahead', pattern: '(?=a)*a' },
    { description: 'a lone surrogate', pattern: 'a\uD800' },
    { description: 'thirty-three nested groups', pattern: `${'('.repeat(33)}a${')'.repeat(33)}` }
];

const REJECTED_BY_JAVASCRIPT_AND_PYTHON: PatternCase[] = [
    { description: 'inline flags at the start of the pattern', pattern: '(?i)\\d{4}' },
    { description: 'inline flags in the middle of the pattern', pattern: 'a(?i)b' },
    { description: 'an unknown inline flag', pattern: '(?z)' },
    { description: 'a repetition of a repetition', pattern: '\\d{2}{3}' },
    { description: 'a group extension without a letter', pattern: '(?)' },
    { description: 'a Python named backreference to a group that does not exist', pattern: '(?P=year)' },
    { description: 'an alternative that starts with a quantifier', pattern: 'a|*' },
    { description: 'a hundred thousand nested groups', pattern: `${'('.repeat(100000)}${')'.repeat(100000)}` }
];

const REJECTED_BY_JAVASCRIPT_ACCEPTED_BY_PYTHON: PatternCase[] = [
    { description: 'a named group in the Python spelling', pattern: '(?P<year>\\d{4})' },
    { description: 'a possessive plus', pattern: '\\d++' },
    { description: 'a possessive star', pattern: 'a*+' },
    { description: 'an atomic group', pattern: '(?>a|b)' },
    { description: 'an inline comment', pattern: '(?#year)\\d{4}' },
    { description: 'an ASCII flag group', pattern: '(?a:\\d)' },
    { description: 'a verbose flag group', pattern: '(?x: a )' }
];

const ACCEPTED_BY_JAVASCRIPT_REJECTED_BY_PYTHON: PatternCase[] = [
    { description: 'a named group in the JavaScript spelling', pattern: '(?<year>\\d{4})' },
    { description: 'a named backreference', pattern: '(?<year>\\d)\\k<year>' },
    { description: 'a Unicode property escape', pattern: '\\p{L}+' },
    { description: 'a lookbehind of variable width', pattern: '(?<=a|bc)b' },
    { description: 'a backreference to a group that does not exist', pattern: '\\1' },
    { description: 'a character class range that ends in a class escape', pattern: '[\\d-z]' },
    { description: 'an escape that names no character class', pattern: '\\Q' },
    { description: 'a braced Unicode escape', pattern: '\\u{1F600}' }
];

function keyWithPattern(name: string, pattern: string): JsonObject {
    return { name, segment: `${name}={value}`, pattern };
}

function defaultKeysNamed(...names: string[]): JsonObject {
    return ConfigDocument.valid().set('/defaults/partitionKeys', partitionKeysNamed(...names)).build();
}

function tableKeysNamed(tableIndex: number, ...names: string[]): JsonObject {
    return ConfigDocument.valid().set(`/tables/${tableIndex}/partitionKeys`, partitionKeysNamed(...names)).build();
}

function documentWithDefaultAndTableKeys(defaultKeys: string[], tableKeys: string[]): JsonObject {
    return ConfigDocument.valid()
        .set('/defaults/partitionKeys', partitionKeysNamed(...defaultKeys))
        .set('/tables/0/partitionKeys', partitionKeysNamed(...tableKeys))
        .build();
}

function keysWithSegments(...nameAndSegmentPairs: [string, string][]): JsonObject[] {
    return nameAndSegmentPairs.map(([name, segment]) => ({ name, segment }));
}

describe('partition key name uniqueness', () => {
    const rejections: Rejection[] = [
        rejection('a repeated default key', defaultKeysNamed('year', 'year'), '/defaults/partitionKeys/1/name', 'year'),
        rejection('a repeated default key after other keys', defaultKeysNamed('year', 'month', 'year'), '/defaults/partitionKeys/2/name', 'year'),
        rejection('a repeated key of a table', tableKeysNamed(0, 'year', 'year'), '/tables/0/partitionKeys/1/name', 'year'),
        rejection('a repeated key of a later table', tableKeysNamed(2, 'year', 'month', 'month'), '/tables/2/partitionKeys/2/name', 'month'),
        rejection(
            'a repeated default key name with different segments',
            ConfigDocument.valid().set('/defaults/partitionKeys', keysWithSegments(['dt', 'dt={value}'], ['dt', 'day={value}'])).build(),
            '/defaults/partitionKeys/1/name',
            'dt'
        ),
        rejection(
            'a repeated table key name with different segments',
            ConfigDocument.valid().set('/tables/1/partitionKeys', keysWithSegments(['dt', 'dt={value}'], ['dt', 'day={value}'])).build(),
            '/tables/1/partitionKeys/1/name',
            'dt'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance('distinct default keys', defaultKeysNamed('year', 'month', 'day')),
        acceptance('distinct keys of a table', tableKeysNamed(0, 'year', 'month', 'day')),
        acceptance('the same key in the defaults and in a table', documentWithDefaultAndTableKeys(['year', 'month'], ['year', 'month'])),
        acceptance('the same key in the defaults and in a table with other keys', documentWithDefaultAndTableKeys(['year'], ['region', 'year']))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);

    it('reports a repeated default key once however many tables inherit it', () => {
        const document = defaultKeysNamed('year', 'year');

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/defaults/partitionKeys/1/name', 'year')]);
    });

    it('reports every later copy of a key', () => {
        const document = tableKeysNamed(0, 'year', 'year', 'year');

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/tables/0/partitionKeys/1/name', 'year'),
            errorAt('/tables/0/partitionKeys/2/name', 'year')
        ]));
    });

    it('reports repeated keys of the defaults and of a table separately', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', partitionKeysNamed('year', 'year'))
            .set('/tables/1/partitionKeys', partitionKeysNamed('month', 'month'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/defaults/partitionKeys/1/name', 'year'),
            errorAt('/tables/1/partitionKeys/1/name', 'month')
        ]));
    });
});

describe.each(PATTERN_SCOPES)('partition key pattern in $name', ({ keysPath }) => {
    it.each(UNCOMPILABLE_PATTERNS)('rejects $description', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectErrorAt(document, `${keysPath}/0/pattern`, JSON.stringify(pattern));
    });

    it.each(COMPILABLE_PATTERNS)('accepts $description', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectAccepted(document);
    });

    it.each(ACCEPTED_BY_JAVASCRIPT_AND_PYTHON)('accepts $description, which both JavaScript and Python compile', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectAccepted(document);
    });

    it.each(REJECTED_BY_JAVASCRIPT_AND_PYTHON)('rejects $description, which neither JavaScript nor Python compile', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectErrorAt(document, `${keysPath}/0/pattern`);
    });

    it.each(REJECTED_BY_PORTABLE_GRAMMAR_ACCEPTED_BY_JAVASCRIPT_AND_PYTHON)('rejects $description, which the portable grammar excludes although JavaScript and Python compile it', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectErrorAt(document, `${keysPath}/0/pattern`);
    });

    it.each(REJECTED_BY_JAVASCRIPT_ACCEPTED_BY_PYTHON)('rejects $description, which Python accepts and JavaScript rejects', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectErrorAt(document, `${keysPath}/0/pattern`);
    });

    it.each(ACCEPTED_BY_JAVASCRIPT_REJECTED_BY_PYTHON)('rejects $description, which JavaScript accepts and Python rejects', ({ pattern }) => {
        const document = documentWith(keysPath, [keyWithPattern('year', pattern)]);

        expectErrorAt(document, `${keysPath}/0/pattern`);
    });

    it('reports a grammar violation as the only problem of the pattern', () => {
        const document = documentWith(keysPath, [keyWithPattern('year', 'a*+')]);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`${keysPath}/0/pattern`)]);
    });

    it('names the position of the violation in the message', () => {
        const document = documentWith(keysPath, [keyWithPattern('year', 'a*+')]);

        expectErrorAt(document, `${keysPath}/0/pattern`, JSON.stringify('a*+'), 'at position 2');
    });

    it('counts the position of the violation in code points', () => {
        const document = documentWith(keysPath, [keyWithPattern('year', '\u{1F600}\u{1F600}\\A')]);

        expectErrorAt(document, `${keysPath}/0/pattern`, 'at position 2');
    });

    it('rejects the pattern of a later key at the position of that key', () => {
        const document = documentWith(keysPath, [keyWithPattern('year', '\\d{4}'), keyWithPattern('month', '(')]);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(`${keysPath}/1/pattern`)]);
    });

    it('reports every key with an uncompilable pattern', () => {
        const document = documentWith(keysPath, [keyWithPattern('year', '['), keyWithPattern('month', '\\d{2}'), keyWithPattern('day', '*')]);

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(`${keysPath}/0/pattern`),
            errorAt(`${keysPath}/2/pattern`)
        ]));
    });
});

describe('partition key patterns in several scopes', () => {
    it('reports an uncompilable default pattern once however many tables inherit it', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', [keyWithPattern('year', '(')])
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/defaults/partitionKeys/0/pattern')]);
    });

    it('reports uncompilable patterns of the defaults and of a table separately', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', [keyWithPattern('year', '(')])
            .set('/tables/1/partitionKeys', [keyWithPattern('month', '[a-')])
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/defaults/partitionKeys/0/pattern'),
            errorAt('/tables/1/partitionKeys/0/pattern')
        ]));
    });
});
