import { MAX_CAPTURING_GROUPS, MAX_GROUP_DEPTH, MAX_REPETITION_COUNT, PortablePatternGrammar, PortablePatternViolation } from '../src/PortablePatternGrammar';
import { violationOf } from './support/PortablePatternViolations';

type RejectedPattern = [pattern: string, position: number];

interface CapturingShape {
    readonly description: string;
    readonly atLimit: string;
    readonly pastLimit: string;
    readonly position: number;
}

interface AcceptedGroup {
    readonly rule: string;
    readonly patterns: string[];
}

interface RejectedGroup {
    readonly rule: string;
    readonly patterns: RejectedPattern[];
}

interface LargePattern {
    readonly description: string;
    readonly pattern: string;
}

const grammar = new PortablePatternGrammar();

const GRINNING_FACE = '\u{1F600}';
const SMIRKING_FACE = '\u{1F60F}';
const GROUP_OPENERS = ['(', '(?:', '(?=', '(?!'];
const FIRST_DEPTH_PAST_LIMIT = MAX_GROUP_DEPTH + 1;
const HUNDRED_THOUSAND = 100000;
const TWO_HUNDRED_THOUSAND = 200000;
const FIVE_THOUSAND = 5000;
const FIRST_CAPTURE_PAST_LIMIT_POSITION = 2000;
const CAPTURE_COUNTS_PAST_LIMIT = [1001, 1002, 5000, 32767, 32769, HUNDRED_THOUSAND];

const CAPTURING_SHAPES: CapturingShape[] = [
    {
        description: 'sequential empty groups',
        atLimit: '()'.repeat(1000),
        pastLimit: '()'.repeat(1001),
        position: FIRST_CAPTURE_PAST_LIMIT_POSITION
    },
    {
        description: 'sequential groups with content',
        atLimit: '(a)'.repeat(1000),
        pastLimit: '(a)'.repeat(1001),
        position: 3000
    },
    {
        description: 'alternated groups',
        atLimit: `${'(a)|'.repeat(999)}(b)`,
        pastLimit: `${'(a)|'.repeat(1000)}(b)`,
        position: 4000
    },
    {
        description: 'groups nested two deep',
        atLimit: '((a))'.repeat(500),
        pastLimit: '((a))'.repeat(501),
        position: 2500
    },
    {
        description: 'groups nested three deep',
        atLimit: `${'(((a)))'.repeat(333)}(a)`,
        pastLimit: '(((a)))'.repeat(334),
        position: 2332
    },
    {
        description: 'groups nested as deep as allowed',
        atLimit: `${nestedGroups('(', MAX_GROUP_DEPTH).repeat(31)}${nestedGroups('(', 8)}`,
        pastLimit: `${nestedGroups('(', MAX_GROUP_DEPTH).repeat(31)}${nestedGroups('(', 9)}`,
        position: 2023
    },
    {
        description: 'groups inside non-capturing groups',
        atLimit: '(?:(a))'.repeat(1000),
        pastLimit: '(?:(a))'.repeat(1001),
        position: 7003
    },
    {
        description: 'groups inside lookaheads',
        atLimit: '(?=(a))'.repeat(1000),
        pastLimit: '(?=(a))'.repeat(1001),
        position: 7003
    },
    {
        description: 'groups with a quantifier',
        atLimit: '(a)*'.repeat(1000),
        pastLimit: '(a)*'.repeat(1001),
        position: 4000
    }
];

const NON_CAPTURING_RUNS = [
    { description: 'non-capturing groups', block: '(?:)' },
    { description: 'positive lookaheads', block: '(?=a)' },
    { description: 'negative lookaheads', block: '(?!a)' }
];

const UNSUPPORTED_ESCAPES = [
    '\\A', '\\Z', '\\z', '\\0', '\\1', '\\2', '\\9', '\\a', '\\e', '\\f', '\\v', '\\k<y>', '\\p{L}', '\\P{L}',
    '\\Q', '\\E', '\\N', '\\g', '\\c', '\\/', '\\u{1F600}', '\\x{41}', '\\y', '\\_', '\\ ', '\\&', '\\~', '\\\u00e9', `\\${GRINNING_FACE}`
];

const MALFORMED_ESCAPES: RejectedPattern[] = [
    ['\\x', 0],
    ['\\x4', 0],
    ['\\x4g', 0],
    ['\\xg4', 0],
    ['a\\x4', 1],
    ['\\u', 0],
    ['\\u004', 0],
    ['\\u00g1', 0],
    ['\\u12', 0],
    ['[\\x4]', 1],
    ['[\\u004]', 1],
    ['\\', 0],
    ['a\\', 1],
    ['(\\', 1],
    ['\\\\\\A', 2]
];

const SPECIFICATION_POSITIONS: RejectedPattern[] = [
    ['\\A', 0],
    ['a\\Z', 1],
    ['a*+', 2],
    ['a{,3}', 1],
    ['a{1001}', 1],
    ['(?<y>a)', 0],
    ['x(?i)', 1],
    ['[]', 0],
    ['[a&&b]', 3],
    ['[z-a]', 1],
    [']', 0],
    ['(a', 2],
    ['[a', 2],
    ['a)', 1],
    [nestedGroups('(', FIRST_DEPTH_PAST_LIMIT), MAX_GROUP_DEPTH],
    ['^*', 1],
    ['abc\uD800', 3]
];

const ACCEPTED_GROUPS: AcceptedGroup[] = [
    {
        rule: 'literals',
        patterns: [
            'a', 'abc', 'a-b', 'a/b', 'a,b=c<d>e!f:g#h@i%j', 'a b', 'a"b', "a'b", 'a&&b', 'a||b', 'a~~b', 'é', '\n', '\u2028', '\u0000',
            '.', 'a.b', GRINNING_FACE, `a${GRINNING_FACE}b`, `${GRINNING_FACE}{2}`, '\uD83D\uDE00', '\uD800\uDC00', '\uDBFF\uDFFF'
        ]
    },
    {
        rule: 'alternatives, including empty ones',
        patterns: ['', 'a|b', 'a|b|c|d', 'a|', '|a', '||', '(|a)', '(a|)', '(?:|)', '(a|b|c)']
    },
    {
        rule: 'empty groups, quantified or not',
        patterns: ['()', '(?:)', '(?=)', '(?!)', '()*', '(?:)+', '()?', '(?:){2}', '()+?', 'a()b', 'a(?:)*b']
    },
    {
        rule: 'assertions',
        patterns: [
            '^', '$', '^$', '^a|b$', 'a^b', '^^', '$$', '\\b', '\\B', '\\bx\\B', '^\\b$', '(?=a)(?!b)', '(?=a|b)', '(?!(?=a))',
            '^(?!tmp)[a-z]+$', '(?=\\d)\\w{1,8}', '\\d{4}(?=-)'
        ]
    },
    {
        rule: 'escapes',
        patterns: [
            '\\d', '\\D', '\\w', '\\W', '\\s', '\\S', '\\t', '\\n', '\\r', '\\x41', '\\x4a', '\\x4A', '\\x00', '\\xFF', '\\u00e9', '\\u00E9',
            '\\u0041', '\\uD7FF', '\\uE000', '\\uFFFF', '\\\\', '\\^', '\\$', '\\.', '\\|', '\\?', '\\*', '\\+', '\\(', '\\)', '\\[', '\\]',
            '\\{', '\\}', '\\\\\\^\\$\\.\\|\\?\\*\\+\\(\\)\\[\\]\\{\\}', '\\D\\w\\W\\s\\S', '\\t\\n\\r', '\\x41\\x42', 'x\\.y', '\\\\A'
        ]
    },
    {
        rule: 'character classes',
        patterns: [
            '[a]', '[abc]', '[a-z]', '[a-a]', '[a-c0-9x-z]', '[A-Za-z0-9_\\-]+', '[^/]+', '[^a]', '[^a-z]', '[\\d\\s]', '[\\D\\W\\S]', '[\\s\\S]',
            '[^\\d]', '[^\\n\\r]', '[\\x41-\\x5a]', '[\\u0041-\\u005a]', '[\\x00-\\x1f]', '[\\u0000-\\uFFFF]', '[\\t-\\r]', '[\\]\\[\\^\\-]',
            '[\\\\]', '[é-ü]', '[a\\^]', '[\\^a]', '[^\\^]', '[\\^-a]', '[\\w\\-.]', '[\\d\\-]', '[a\\-z]', '[\\--a]', '[.*+?$|(){}]', '[{}]',
            '[()]', '[/]', '[a-zA-Z]{2,3}', `[${GRINNING_FACE}]`, `[${GRINNING_FACE}-${SMIRKING_FACE}]`, `[a${GRINNING_FACE}]`, `[a-${GRINNING_FACE}]`
        ]
    },
    {
        rule: 'unescaped ampersands, bars and tildes in classes that are not doubled',
        patterns: ['[&|~]', '[a\\|\\|b]', '[&a&]', '[|&]', '[a&b&c]', '[~|~]', '[a&|b]', '[\\||]', '[|\\|]', '[&-&]', '[|-|]', '[~-~]']
    },
    {
        rule: 'quantifiers',
        patterns: [
            'a*', 'a+', 'a?', 'a{0}', 'a{3}', 'a{2,}', 'a{0,}', 'a{1,1000}', 'a{0,1000}', 'a*?', 'a+?', 'a??', 'a{3}?', 'a{2,}?', 'a{1,1000}?',
            '.*', '.+?', '\\d+', '[a-z]*', '(a|b)+', '(a)*', '(?:a)+?', '(a){2,3}', '\\.+', '\\$*', '\\x41{2}', '\\u00e9+', '\\}?', '\\bx?',
            'a*b+c?', 'a{1,}x{2}', '[a-z]{1,8}', '.{3}', '(a|b){2,3}'
        ]
    },
    {
        rule: 'repetition counts of up to four digits and at most 1000',
        patterns: ['a{1}', 'a{1000}', 'a{1000,}', 'a{1000,1000}', 'a{0001}', 'a{0000}', 'a{0,0}', 'a{5,5}', 'a{2,10}?']
    },
    {
        rule: 'braces and brackets that are escaped or inside a class',
        patterns: ['\\{3\\}', '[}]', '[{]', '\\}', '\\]', 'a\\{', '[\\]]']
    },
    {
        rule: 'groups',
        patterns: ['(a)', '(?:a)', '(?=a)', '(?!a)', '((a)(b))', '((?:a)(?=b))', '(?:19|20)\\d{2}', '(a+)+$', '(.*)*x']
    },
    {
        rule: 'group nesting that returns to the surface',
        patterns: [
            nestedGroups('(', MAX_GROUP_DEPTH),
            ...GROUP_OPENERS.map((opener) => nestedGroups(opener, MAX_GROUP_DEPTH)),
            nestedGroups('(', MAX_GROUP_DEPTH).repeat(3),
            '(a)'.repeat(1000),
            `${nestedGroups('(?=', 16)}${nestedGroups('(?:', 16)}`
        ]
    }
];

const REJECTED_GROUPS: RejectedGroup[] = [
    rejected('the positions pinned by the specification', SPECIFICATION_POSITIONS),
    rejected('R1: assertions are never quantified', [
        ['$+', 1], ['\\b?', 2], ['\\B*', 2], ['(?=a)*', 5], ['(?!a){2}', 5], ['(?!a)?', 5], ['x^*', 2], ['^{2}', 1], ['$?', 1], ['(?=)*', 4],
        ['(?!)+', 4], ['(?=){2}', 4]
    ]),
    rejected('R1: a quantifier needs an atom before it', [
        ['*', 0], ['+', 0], ['?', 0], ['*a', 0], ['a|*', 2], ['a|?', 2], ['(*)', 1], ['(?:*)', 3], ['(?=*)', 3], ['(?!+)', 3], ['a|+', 2]
    ]),
    rejected('R1: nothing but one lazy mark follows a quantifier', [
        ['a**', 2], ['a++', 2], ['a?+', 2], ['a+*', 2], ['\\d++', 3], ['a???', 3], ['a*?+', 3], ['a*?*', 3], ['a+?+', 3], ['a{2}+', 4],
        ['a{2}*', 4], ['a{2}{3}', 4], ['a*?{2}', 3], ['a{2}?+', 5], ['(a|b)*+', 6], ['(?:a**', 5]
    ]),
    rejected('R2: a caret in a class is only a negation at the start', [
        ['[a^]', 2], ['[^^]', 2], ['[a-z^]', 4], ['[\\^^]', 3]
    ]),
    rejected('R2: an unescaped hyphen is only a range operator', [
        ['[-a]', 1], ['[^-a]', 2], ['[--a]', 1]
    ]),
    rejected('R2: an unescaped opening bracket in a class', [
        ['[[]', 1], ['[a[]', 2], ['[^[]', 2], ['[[:alpha:]]', 1]
    ]),
    rejected('R2: an empty class', [
        ['[^]', 0], ['[]a', 0], ['x[]', 1], ['[]]', 0], ['[]a]', 0]
    ]),
    rejected('R2: a range that runs backwards', [
        ['x[z-a]', 2], ['[a-cz-a]', 4], ['[\\x5a-\\x41]', 1], ['[\\u0062-\\u0061]', 1], ['[\\r-\\n]', 1], ['[é-a]', 1],
        [`[${SMIRKING_FACE}-${GRINNING_FACE}]`, 1]
    ]),
    rejected('R3: doubled ampersands, bars and tildes in a class', [
        ['[&&]', 2], ['[||]', 2], ['[~~]', 2], ['[^&&]', 3], ['[a&&&b]', 3], ['[a||b]', 3], ['[a~~b]', 3], ['x[a&&b]', 4], ['[!-&&]', 4],
        ['[&&-z]', 2], ['[|-||]', 4], ['[a-z~~]', 5], ['[\\d&&]', 4]
    ]),
    rejected('R4: escapes outside the allowlist', [
        ...UNSUPPORTED_ESCAPES.flatMap((escape): RejectedPattern[] => [[escape, 0], [`ab${escape}`, 2], [`[${escape}]`, 1]]),
        ['(a)\\1', 3],
        ['\\-', 0],
        ['a\\-b', 1],
        ['[\\b]', 1],
        ['[\\B]', 1],
        ['[\\&&]', 1],
        ['[\\~~]', 1]
    ]),
    rejected('R4: escapes that are cut short', MALFORMED_ESCAPES),
    rejected('R5: group openers other than ( (?: (?= (?!', [
        ['(?P<y>a)', 0], ['(?P=y)', 0], ['(?P>y)', 0], ['(?<=a)b', 0], ['(?<!a)b', 0], ['(?<=a|bc)d', 0], ['(?>a|b)', 0], ['(?#c)a', 0],
        ['(?(1)a|b)', 0], ['(?i)a', 0], ['(?u)sku', 0], ['(?i:a)', 0], ['(?-i:a)', 0], ['(?s:a)', 0], ['(?a:\\d)', 0], ['(?x: a )', 0],
        ['(?)', 0], ['(?z)', 0], ['a(b(?<y>c))', 3], ['(?:(?i)a)', 3], ['(?=(?>a))', 3]
    ]),
    rejected('R6: a brace that starts no repetition', [
        ['{', 0], ['a{', 1], ['a{x}', 1], ['a{1,2', 1], ['a{1', 1], ['a{1,', 1], ['{3}', 0], ['{3}x', 0], ['a|{3}', 2], ['({3})', 1], ['a{}', 1],
        ['a{,}', 1], ['a{ 1}', 1], ['a{1 ,2}', 1], ['a{1,2,3}', 1], ['a{-1}', 1], ['a{1.5}', 1], ['a{\u0663}', 1], ['a{1}{', 4]
    ]),
    rejected('R6: repetition counts above 1000, with more than four digits, or running backwards', [
        ['a{1,1001}', 1], ['a{1001,}', 1], ['a{1000,1001}', 1], ['a{2,1}', 1], ['a{01000}', 1], ['a{00001}', 1], ['a{12345}', 1],
        ['a{65536}', 1], ['a{4294967295}', 1], ['xyz{2,1}', 3], ['(a{1001})', 2], ['a{1,12345}', 1], ['ab{1001,2000}', 2], ['a{1}b{2,1}', 5]
    ]),
    rejected('R6: a lone closing brace or bracket outside a class', [
        ['}', 0], ['a}', 1], ['a]', 1], ['a{1}}', 4], ['(a]', 2]
    ]),
    rejected('R7: unbalanced groups and classes', [
        [')', 0], ['(a))', 3], ['(a)b)', 4], ['a|)', 2], ['(', 1], ['((a)', 4], ['(?:a', 4], ['(?=a', 4], ['(?!a', 4], ['(?:', 3], ['(?=', 3],
        ['(?!', 3], ['(a|', 3], ['(a[b]', 5], ['a[bc', 4], ['([a)', 4], ['[^a', 3], ['[', 1], ['[^', 2], ['a[', 2], ['([', 2], ['[\\d', 3], ['[a\\]', 4]
    ]),
    rejected('R7: the first violation from left to right wins over a missing closer', [
        ['(a*+', 3], ['[a&&b', 3], ['a*+\\A', 2], ['a{1001}\\Z', 1], ['a)(?i)', 1], ['(?i)a)', 0]
    ]),
    rejected('R8: a literal surrogate that is not half of a pair', [
        ['\uD800', 0], ['\uDC00', 0], ['\uDBFF', 0], ['\uDFFF', 0], ['a\uD800b', 1], ['\uD800a', 0], ['\uDC00\uD800', 0], ['a\uD83D', 1],
        ['[\uD800]', 1], ['\uD800{2}', 0]
    ]),
    rejected('R8: an escape of a surrogate', [
        ['\\uD800', 0], ['\\uDC00', 0], ['\\uDBFF', 0], ['\\uDFFF', 0], ['\\ud83d', 0], ['a\\uDBFF', 1], ['[\\uD800]', 1], ['\\uD83D\\uDE00', 0],
        ['[\\uD83D\\uDE00-\\uD83D\\uDE4F]', 1]
    ]),
    rejected('positions count code points, not UTF-16 code units', [
        [`${GRINNING_FACE}${GRINNING_FACE}\\A`, 2],
        [`${GRINNING_FACE})`, 1],
        [`é${GRINNING_FACE}]`, 2],
        [`${GRINNING_FACE.repeat(3)}a*+`, 5],
        [`[${GRINNING_FACE}-${SMIRKING_FACE}]]`, 5],
        [`${GRINNING_FACE}\uD800`, 1],
        [`${GRINNING_FACE}${GRINNING_FACE}(a`, 4]
    ])
];

const REJECTED_WITHOUT_PINNED_POSITION = [
    '[a-]', '[\\w-]', '[\\d-z]', '[a-\\d]', '[\\w-\\d]', '[a-', '(?', '(?<', '[a-z-9]'
];

const LARGE_ACCEPTED_PATTERNS: LargePattern[] = [
    { description: 'a literal run', pattern: 'a'.repeat(TWO_HUNDRED_THOUSAND) },
    { description: 'non-capturing groups side by side', pattern: '(?:a)'.repeat(TWO_HUNDRED_THOUSAND / 5) },
    { description: 'alternatives', pattern: `${'a|'.repeat(HUNDRED_THOUSAND - 1)}a` },
    { description: 'classes side by side', pattern: '[a-z]'.repeat(TWO_HUNDRED_THOUSAND / 5) },
    { description: 'astral literals', pattern: GRINNING_FACE.repeat(HUNDRED_THOUSAND) }
];

function rejected(rule: string, patterns: RejectedPattern[]): RejectedGroup {
    return { rule, patterns };
}

function nestedGroups(opener: string, depth: number): string {
    return `${opener.repeat(depth)}a${')'.repeat(depth)}`;
}

function mixedOpeners(depth: number): string[] {
    return Array.from({ length: depth }, (_, level) => GROUP_OPENERS[level % GROUP_OPENERS.length]);
}

function codePointCount(pattern: string): number {
    return Array.from(pattern).length;
}

describe('PortablePatternGrammar limits', () => {
    it('allows groups to nest 32 deep', () => {
        expect(MAX_GROUP_DEPTH).toBe(32);
    });

    it('allows repetition counts of 1000', () => {
        expect(MAX_REPETITION_COUNT).toBe(1000);
    });

    it('allows 1000 capturing groups', () => {
        expect(MAX_CAPTURING_GROUPS).toBe(1000);
    });
});

describe.each(CAPTURING_SHAPES)('PortablePatternGrammar capturing groups as $description', ({ atLimit, pastLimit, position }) => {
    it('accepts the maximum number of capturing groups', () => {
        expect(grammar.check(atLimit)).toBeUndefined();
    });

    it('rejects the capturing group past the maximum at its own opener', () => {
        expect(violationOf(pastLimit).position).toBe(position);
    });

    it('also compiles at the maximum number of capturing groups with the u flag', () => {
        expect(() => new RegExp(atLimit, 'u')).not.toThrow();
    });
});

describe('PortablePatternGrammar capturing group limit', () => {
    it('rejects the 1001st empty group at position 2000', () => {
        const violation = violationOf('()'.repeat(1001));

        expect(violation.position).toBe(FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });

    it('names the limit in the reason', () => {
        const { reason } = violationOf('()'.repeat(1001));

        expect(reason).toContain(String(MAX_CAPTURING_GROUPS));
        expect(reason).toMatch(/captur/i);
    });

    it('gives the limit a reason of its own', () => {
        const capturingReason = violationOf('()'.repeat(1001)).reason;
        const repetitionReason = violationOf('a{1001}').reason;

        expect(capturingReason).not.toBe(repetitionReason);
    });

    it.each(CAPTURE_COUNTS_PAST_LIMIT)('rejects %i empty groups at position 2000 with a violation of the grammar', (count) => {
        const pattern = '()'.repeat(count);

        expect(() => grammar.check(pattern)).toThrow(PortablePatternViolation);
        expect(violationOf(pattern).position).toBe(FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });

    it('rejects 32768 empty groups, the size at which V8 fails, at position 2000 and not by a SyntaxError', () => {
        const violation = violationOf('()'.repeat(32768));

        expect(violation).toBeInstanceOf(PortablePatternViolation);
        expect(violation).not.toBeInstanceOf(SyntaxError);
        expect(violation.position).toBe(FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });

    it('rejects the 1001st capturing group after other groups at its own opener', () => {
        const pattern = `(?:a)(?=b)${'()'.repeat(1001)}`;

        expect(violationOf(pattern).position).toBe(10 + FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });

    it('reports an earlier violation before the capturing group limit', () => {
        const pattern = `a*+${'()'.repeat(1001)}`;

        expect(violationOf(pattern).position).toBe(2);
    });

    it('reports the capturing group limit before a later violation', () => {
        const pattern = `${'()'.repeat(1001)}a*+`;

        expect(violationOf(pattern).position).toBe(FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });
});

describe.each(NON_CAPTURING_RUNS)('PortablePatternGrammar capturing group limit with $description', ({ block }) => {
    it('accepts five thousand of them', () => {
        expect(grammar.check(block.repeat(FIVE_THOUSAND))).toBeUndefined();
    });

    it('accepts five thousand of them next to 1000 capturing groups', () => {
        expect(grammar.check(`${block.repeat(FIVE_THOUSAND)}${'()'.repeat(1000)}`)).toBeUndefined();
    });

    it('accepts 1000 capturing groups interleaved with them', () => {
        expect(grammar.check(`()${block}`.repeat(1000))).toBeUndefined();
    });

    it('rejects the 1001st capturing group after five thousand of them at its own opener', () => {
        const pattern = `${block.repeat(FIVE_THOUSAND)}${'()'.repeat(1001)}`;

        expect(violationOf(pattern).position).toBe(block.length * FIVE_THOUSAND + FIRST_CAPTURE_PAST_LIMIT_POSITION);
    });

    it('rejects the 1001st capturing group among interleaved ones at its own opener', () => {
        const pattern = `()${block}`.repeat(1001);

        expect(violationOf(pattern).position).toBe((2 + block.length) * 1000);
    });
});

describe.each(ACCEPTED_GROUPS)('PortablePatternGrammar accepts $rule', ({ patterns }) => {
    it.each(patterns)('%j', (pattern) => {
        expect(grammar.check(pattern)).toBeUndefined();
    });

    it.each(patterns)('%j, which also compiles with the u flag', (pattern) => {
        expect(() => new RegExp(pattern, 'u')).not.toThrow();
    });
});

describe.each(REJECTED_GROUPS)('PortablePatternGrammar rejects $rule', ({ patterns }) => {
    it.each(patterns)('%j at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });
});

describe('PortablePatternGrammar rejections whose position the specification leaves open', () => {
    it.each(REJECTED_WITHOUT_PINNED_POSITION)('rejects %j at a position inside the pattern', (pattern) => {
        const { position } = violationOf(pattern);

        expect(position).toBeGreaterThanOrEqual(0);
        expect(position).toBeLessThanOrEqual(codePointCount(pattern));
    });
});

describe.each(GROUP_OPENERS)('PortablePatternGrammar nesting of %s groups', (opener) => {
    it('accepts the maximum depth', () => {
        expect(grammar.check(nestedGroups(opener, MAX_GROUP_DEPTH))).toBeUndefined();
    });

    it('rejects one level more at the opener of that level', () => {
        const violation = violationOf(nestedGroups(opener, FIRST_DEPTH_PAST_LIMIT));

        expect(violation.position).toBe(opener.length * MAX_GROUP_DEPTH);
    });

    it('rejects an unclosed pile one level too deep at the opener of that level', () => {
        const violation = violationOf(opener.repeat(FIRST_DEPTH_PAST_LIMIT));

        expect(violation.position).toBe(opener.length * MAX_GROUP_DEPTH);
    });

    it('rejects a hundred thousand levels at the opener of the first level past the maximum', () => {
        const violation = violationOf(nestedGroups(opener, HUNDRED_THOUSAND));

        expect(violation.position).toBe(opener.length * MAX_GROUP_DEPTH);
    });

    it('rejects a hundred thousand unclosed levels at the opener of the first level past the maximum', () => {
        const violation = violationOf(opener.repeat(HUNDRED_THOUSAND));

        expect(violation.position).toBe(opener.length * MAX_GROUP_DEPTH);
    });
});

describe('PortablePatternGrammar nesting of mixed group kinds', () => {
    it('accepts the maximum depth', () => {
        const openers = mixedOpeners(MAX_GROUP_DEPTH);

        expect(grammar.check(`${openers.join('')}a${')'.repeat(MAX_GROUP_DEPTH)}`)).toBeUndefined();
    });

    it('rejects one level more at the opener of that level', () => {
        const openers = mixedOpeners(FIRST_DEPTH_PAST_LIMIT);
        const pattern = `${openers.join('')}a${')'.repeat(FIRST_DEPTH_PAST_LIMIT)}`;

        const violation = violationOf(pattern);

        expect(violation.position).toBe(openers.slice(0, MAX_GROUP_DEPTH).join('').length);
    });

    it('rejects a lookahead nested inside the maximum depth of other groups', () => {
        const pattern = `${'('.repeat(MAX_GROUP_DEPTH)}(?=a)${')'.repeat(MAX_GROUP_DEPTH)}`;

        const violation = violationOf(pattern);

        expect(violation.position).toBe(MAX_GROUP_DEPTH);
    });
});

describe('PortablePatternGrammar on very long patterns', () => {
    it.each(LARGE_ACCEPTED_PATTERNS)('checks $description without trouble', ({ pattern }) => {
        expect(grammar.check(pattern)).toBeUndefined();
    });

    it('reports a violation at the end of a long pattern in code points', () => {
        const violation = violationOf(`${'a'.repeat(TWO_HUNDRED_THOUSAND - 1)})`);

        expect(violation.position).toBe(TWO_HUNDRED_THOUSAND - 1);
    });

    it('reports a violation after astral literals in code points, not in UTF-16 code units', () => {
        const violation = violationOf(`${GRINNING_FACE.repeat(HUNDRED_THOUSAND)})`);

        expect(violation.position).toBe(HUNDRED_THOUSAND);
    });
});

describe('PortablePatternViolation', () => {
    it('is an Error that carries the reason and the position', () => {
        const violation = violationOf('a*+');

        expect(violation).toBeInstanceOf(Error);
        expect(violation.reason).toEqual(expect.any(String));
        expect(violation.reason).not.toBe('');
        expect(violation.position).toBe(2);
    });

    it('puts the reason and the position into its message', () => {
        const { reason, position, message } = violationOf('a*+');

        expect(message).toBe(`${reason} at position ${position}`);
    });

    it('gives different constructs different reasons', () => {
        const reasons = ['a*+', '\\A', '(?<y>a)', '[]', 'a{1001}', '\uD800'].map((pattern) => violationOf(pattern).reason);

        expect(new Set(reasons).size).toBe(reasons.length);
    });
});

describe('PortablePatternGrammar as a shared instance', () => {
    it('accepts again after rejecting a pattern', () => {
        const sharedGrammar = new PortablePatternGrammar();

        expect(() => sharedGrammar.check('a*+')).toThrow();
        expect(sharedGrammar.check('a+')).toBeUndefined();
        expect(() => sharedGrammar.check('(a')).toThrow();
        expect(sharedGrammar.check('(a)')).toBeUndefined();
    });

    it('reports the same violation for the same pattern every time', () => {
        const messages = [1, 2, 3].map(() => violationOf('(?<y>a)').message);

        expect(new Set(messages).size).toBe(1);
        expect(messages[0]).toMatch(/at position 0$/);
    });
});
