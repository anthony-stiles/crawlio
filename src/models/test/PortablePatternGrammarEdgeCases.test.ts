import { MAX_GROUP_DEPTH, PortablePatternGrammar, PortablePatternViolation } from '../src/PortablePatternGrammar';
import { violationOf } from './support/PortablePatternViolations';

type PinnedPattern = [pattern: string, position: number];
type ClassMember = { readonly kind: 'shorthand' } | { readonly kind: 'character'; readonly value: number };

const grammar = new PortablePatternGrammar();

jest.setTimeout(120000);
const GRINNING_FACE = '\u{1F600}';
const FOLDED_HANDS = '\u{1F64F}';
const FIRST_ASTRAL = '\u{10000}';
const LAST_CODE_POINT = '\u{10FFFF}';
const HIGH_SURROGATE = '\uD83D';
const LOW_SURROGATE = '\uDE00';
const FIRST_DEPTH_PAST_LIMIT = MAX_GROUP_DEPTH + 1;
const BMP_SIZE = 0x10000;
const LAST_CODE_POINT_VALUE = 0x10FFFF;
const FIRST_ASTRAL_VALUE = 0x10000;
const ASTRAL_SAMPLE_STEP = 0x101;
const FIRST_SURROGATE = 0xD800;
const LAST_SURROGATE = 0xDFFF;
const HIGH_SURROGATE_COUNT = 0x400;
const MAX_BYTE = 0xFF;
const HUNDRED_THOUSAND = 100000;
const TWO_HUNDRED_THOUSAND = 200000;
const TIME_LIMIT_MILLISECONDS = 3000;
const FUZZ_PATTERN_COUNT = 150000;
const UINT32_RANGE = 4294967296;
const GROUP_OPENERS = ['(', '(?:', '(?=', '(?!'];
const METACHARACTERS = '\\^$.|?*+()[]{}';
const REJECTED_SINGLE_CHARACTERS = '\\()[]{}?*+';
const REJECTED_SINGLE_CLASS_CHARACTERS = '\\][-^';
const ESCAPES_OUTSIDE_CLASS = `dDwWsStnrbB${METACHARACTERS}`;
const ESCAPES_INSIDE_CLASS = `dDwWsStnr${METACHARACTERS}-`;
const HEX_DIGITS = '0123456789abcdefABCDEF';

const ASTRAL_ACCEPTED: string[] = [
    `[${GRINNING_FACE}-${FOLDED_HANDS}]`,
    `${GRINNING_FACE}{2}`,
    `${GRINNING_FACE}{2}?`,
    `${GRINNING_FACE}+`,
    `${GRINNING_FACE}{1000}`,
    `(${GRINNING_FACE}){2}`,
    `(?:${GRINNING_FACE}|${FOLDED_HANDS}){2,3}`,
    `[${GRINNING_FACE}-${FOLDED_HANDS}]{2,3}`,
    `[^${GRINNING_FACE}-${FOLDED_HANDS}]`,
    `[${GRINNING_FACE}${FOLDED_HANDS}]`,
    `[${GRINNING_FACE}-${GRINNING_FACE}]`,
    `[\\uFFFF-${GRINNING_FACE}]`,
    `[\\uE000-${GRINNING_FACE}]`,
    `[\\u0000-${GRINNING_FACE}]`,
    `[a-${GRINNING_FACE}]`,
    `[${FIRST_ASTRAL}-${LAST_CODE_POINT}]`,
    `[${GRINNING_FACE}-${LAST_CODE_POINT}]`,
    `[${LAST_CODE_POINT}]`,
    `[${HIGH_SURROGATE}${LOW_SURROGATE}-${HIGH_SURROGATE}${LOW_SURROGATE}]`,
    `[a-${HIGH_SURROGATE}${LOW_SURROGATE}]`,
    `^${GRINNING_FACE}$`,
    `(?=${GRINNING_FACE})${FOLDED_HANDS}`,
    `${GRINNING_FACE}|${FOLDED_HANDS}`,
    `${HIGH_SURROGATE}${LOW_SURROGATE}{2}`
];

const ASTRAL_REJECTED: PinnedPattern[] = [
    [`[${FOLDED_HANDS}-${GRINNING_FACE}]`, 1],
    [`[${GRINNING_FACE}-\\uFFFF]`, 1],
    [`[${GRINNING_FACE}-\\uE000]`, 1],
    [`[${GRINNING_FACE}-a]`, 1],
    [`[${GRINNING_FACE}-\\x7a]`, 1],
    [`[${GRINNING_FACE}-\\u0000]`, 1],
    [`[${LAST_CODE_POINT}-${GRINNING_FACE}]`, 1],
    [`[${LAST_CODE_POINT}-\\uFFFF]`, 1],
    [`[a${FOLDED_HANDS}-${GRINNING_FACE}]`, 2],
    [`${GRINNING_FACE}{2}{3}`, 4],
    [`${GRINNING_FACE}**`, 2],
    [`${GRINNING_FACE}*+`, 2],
    [`${GRINNING_FACE}{1001}`, 1],
    [`${GRINNING_FACE}{2,1}`, 1],
    [`${FOLDED_HANDS}{01000}`, 1],
    [`${FOLDED_HANDS}{ 1}`, 1],
    [`[${GRINNING_FACE}&&]`, 3],
    [`[${GRINNING_FACE}${GRINNING_FACE}^]`, 3],
    [`[a-z${GRINNING_FACE}^]`, 5],
    [`${GRINNING_FACE}|*`, 2],
    [`${GRINNING_FACE}(?<y>a)`, 1],
    [`${GRINNING_FACE}(a`, 3],
    [`[${GRINNING_FACE}`, 2],
    [`${GRINNING_FACE}[`, 2],
    [`${GRINNING_FACE}{`, 1],
    [`${GRINNING_FACE}]`, 1],
    [`${GRINNING_FACE}\\u12`, 1]
];

const ASTRAL_REJECTED_AT_UNPINNED_POSITIONS = [
    `[${GRINNING_FACE}-]`,
    `[${GRINNING_FACE}-\\d]`,
    `[\\d-${GRINNING_FACE}]`,
    `\\${GRINNING_FACE}`,
    `[\\${GRINNING_FACE}]`
];

const SURROGATE_ACCEPTED: string[] = [
    `a${HIGH_SURROGATE}${LOW_SURROGATE}`,
    `[${HIGH_SURROGATE}${LOW_SURROGATE}]`,
    `[a${HIGH_SURROGATE}${LOW_SURROGATE}z]`,
    `${HIGH_SURROGATE}${LOW_SURROGATE}+`,
    `${HIGH_SURROGATE}${LOW_SURROGATE}${HIGH_SURROGATE}${LOW_SURROGATE}`,
    '\uD800\uDC00',
    '\uDBFF\uDFFF',
    '[\uD800\uDC00-\uDBFF\uDFFF]'
];

const SURROGATE_REJECTED: PinnedPattern[] = [
    [`a*${HIGH_SURROGATE}`, 2],
    [`a${LOW_SURROGATE}`, 1],
    [`${HIGH_SURROGATE}${HIGH_SURROGATE}${LOW_SURROGATE}`, 0],
    [`${HIGH_SURROGATE}${LOW_SURROGATE}${LOW_SURROGATE}`, 1],
    [`${HIGH_SURROGATE}${LOW_SURROGATE}${HIGH_SURROGATE}`, 1],
    [`${LOW_SURROGATE}${HIGH_SURROGATE}${LOW_SURROGATE}`, 0],
    [`${HIGH_SURROGATE}|${LOW_SURROGATE}`, 0],
    [`(${HIGH_SURROGATE})${LOW_SURROGATE}`, 1],
    [`${HIGH_SURROGATE}\\x41`, 0],
    [`${HIGH_SURROGATE}*`, 0],
    [`${LOW_SURROGATE}+`, 0],
    [`${HIGH_SURROGATE}*+`, 0],
    [`a*+${HIGH_SURROGATE}`, 2],
    [`^${HIGH_SURROGATE}`, 1],
    [`${GRINNING_FACE}${LOW_SURROGATE}`, 1],
    [`${GRINNING_FACE}${HIGH_SURROGATE}`, 1],
    [`${HIGH_SURROGATE}${GRINNING_FACE}`, 0],
    [`[${HIGH_SURROGATE}]`, 1],
    [`[${LOW_SURROGATE}]`, 1],
    [`[a${HIGH_SURROGATE}]`, 2],
    [`[a${LOW_SURROGATE}]`, 2],
    [`[${HIGH_SURROGATE}${HIGH_SURROGATE}${LOW_SURROGATE}]`, 1],
    [`[${LOW_SURROGATE}${HIGH_SURROGATE}]`, 1],
    [`[${HIGH_SURROGATE}${LOW_SURROGATE}${LOW_SURROGATE}]`, 2],
    [`[a-${HIGH_SURROGATE}]`, 3],
    [`[${LOW_SURROGATE}-z]`, 1],
    [`[^${HIGH_SURROGATE}]`, 2],
    [`[${HIGH_SURROGATE}`, 1],
    [`[${HIGH_SURROGATE}${LOW_SURROGATE}`, 2],
    [`[${HIGH_SURROGATE}-${HIGH_SURROGATE}]`, 1]
];

const UNICODE_ESCAPE_ENDPOINTS: PinnedPattern[] = [
    ['[\\uD7FF-\\uD800]', 8],
    ['[\\uD800-\\uE000]', 1],
    ['[\\uDFFF-\\uE000]', 1],
    ['[\\uE000-\\uD7FF]', 1],
    ['[\\uD7FF-\\uDFFF]', 8],
    ['[a-\\uD800]', 3],
    ['[a-\\uDFFF]', 3],
    ['[\\ud7ff-\\udc00]', 8],
    ['[\\uDfFf]', 1],
    ['\\udbff', 0],
    ['\\udc00', 0]
];

const UNICODE_ESCAPE_ACCEPTED: string[] = [
    '[\\uD7FF-\\uE000]',
    '[\\uD7FF]',
    '[\\uE000]',
    '[\\uD7FE-\\uD7FF]',
    '[\\uE000-\\uE001]',
    '[\\ud7ff-\\ue000]',
    '[\\uD7FF-\\uD7FF]',
    '[\\uE000-\\uE000]',
    '[\\u0000-\\uD7FF]',
    '[\\uE000-\\uFFFF]',
    '\\ud7ff',
    '\\ue000',
    '\\u00414',
    '\\x414',
    '\\u00e9e',
    '[\\u00414-\\u00415]'
];

const FULL_WIDTH_ESCAPE_DIGITS: PinnedPattern[] = [
    ['\\u\uFF10\uFF10\uFF14\uFF11', 0],
    ['\\x\uFF14\uFF11', 0],
    ['[\\x\uFF14\uFF11]', 1],
    ['a{\uFF11}', 1],
    ['a{1,\uFF12}', 1]
];

const ENDPOINT_ESCAPE_ACCEPTED: string[] = [
    '[\\.-\\^]',
    '[\\\\-\\]]',
    '[\\[-\\]]',
    '[\\--\\.]',
    '[\\$-\\)]',
    '[\\*-\\+]',
    '[\\{-\\}]',
    '[\\(-\\)]',
    '[\\?-\\[]',
    '[\\|-\\}]',
    '[\\x41-Z]',
    '[A-\\x5a]',
    '[\\x41-\\u005a]',
    '[\\u0041-\\x5a]',
    '[\\t-\\x0d]',
    '[\\x09-\\r]',
    '[\\n-\\r]',
    '[\\t-\\n]',
    '[a-a]',
    '[\\x61-a]',
    '[a-\\x61]',
    '[\\u0061-\\x61]',
    '[\\x5A-\\x5a]',
    '[\\xFF-\\u0100]',
    '[\\x00-\\uFFFF]'
];

const ENDPOINT_ESCAPE_REJECTED: PinnedPattern[] = [
    ['[\\^-\\.]', 1],
    ['[\\]-\\\\]', 1],
    ['[\\]-\\[]', 1],
    ['[\\.-\\-]', 1],
    ['[\\x5a-A]', 1],
    ['[Z-\\x41]', 1],
    ['[\\u005a-\\x41]', 1],
    ['[\\x7a-\\u0061]', 1],
    ['[\\r-\\t]', 1],
    ['[\\n-\\t]', 1],
    ['[\\r-\\x09]', 1],
    ['[\\u0100-\\xFF]', 1],
    ['[a\\x5a-\\x41]', 2],
    ['[ab-a]', 2],
    ['[a-c\\u0062-\\x61]', 4]
];

const ESCAPED_OPERATOR_ACCEPTED: string[] = [
    '[\\x26&]',
    '[&\\x26]',
    '[\\u0026&]',
    '[&\\u0026]',
    '[\\x7c|]',
    '[|\\x7c]',
    '[\\x7e~]',
    '[~\\u007e]',
    '[\\x26\\x26]',
    '[\\u007c\\u007c]',
    '[&][&][|][|][~][~]'
];

const BRACE_ACCEPTED: string[] = [
    'a{0}',
    'a{0,0}',
    'a{1000,1000}',
    'a{1000,}',
    'a{0001,0002}?',
    'a{0001,0002}',
    'a{0999,1000}',
    'a{0000,0000}',
    'a{0,0000}',
    'a{0}?',
    'a{1,1}',
    'a{0001,}',
    'a{0000,}',
    'a{1000,1000}?',
    'a{9,10}',
    'a{2,10}',
    'a{99,100}',
    'a{999,1000}',
    '(a){0}',
    '.{1000}',
    '[a]{1000}',
    '\\d{0,1000}?',
    `${GRINNING_FACE}{1000}`,
    'a{0}b{0}',
    '(?:a{0}){0}'
];

const BRACE_REJECTED: PinnedPattern[] = [
    ['a{ 1}', 1],
    ['a{1 }', 1],
    ['a{-1}', 1],
    ['a{1,-2}', 1],
    ['a{10000}', 1],
    ['a{00000}', 1],
    ['a{0,10000}', 1],
    ['a{00001,2}', 1],
    ['a{1,00002}', 1],
    ['a{0002,0001}', 1],
    ['a{1,0}', 1],
    ['a{1000,999}', 1],
    ['a{10,9}', 1],
    ['a{9999}', 1],
    ['a{1001,1002}', 1],
    ['a{9999999999999999999999}', 1],
    ['a{1,2 }', 1],
    ['a{1, 2}', 1],
    ['a{ 1,2}', 1],
    ['a{+1}', 1],
    ['a{1e2}', 1],
    ['a{0x10}', 1],
    ['a{1_0}', 1],
    ['a{1;2}', 1],
    ['a{1.}', 1],
    ['a{ }', 1],
    ['a{1}?{2}', 5],
    ['a{1}??', 5],
    ['a{0}+', 4],
    ['a{0,0}*', 6],
    ['b{ 1}', 1],
    ['ab{1 }', 2],
    ['(a{1001})', 2],
    ['a{0}{0}', 4]
];

const OPENERS_BEFORE_QUANTIFIER: ReadonlyArray<readonly [prefix: string, opener: string]> = [
    ['', '('],
    ['', '(?:'],
    ['', '(?='],
    ['', '(?!'],
    ['a', '('],
    ['a*', '(?:'],
    ['a', '(?='],
    ['a', '(?!'],
    ['^', '('],
    ['(a)', '(?:'],
    ['(?=a)', '(?!']
];

const QUANTIFIER_FORMS = ['*', '+', '?', '{2}', '{2,}', '{2,3}', '*?', '+?', '??', '{2}?', '{2,}?', '{2,3}?'];

const ALTERNATION_ACCEPTED: string[] = [
    '(?=|a)',
    '(?!a|)',
    '(||)',
    '(?:|a|)',
    '|||',
    'a||b',
    '(a||b)',
    '|(|)|',
    '(|)|(|)',
    '^|$',
    '|^',
    '$|',
    '(|a)*',
    '(a|)+?',
    '(?:|){2,3}',
    'a*|b',
    'a{2}|b',
    '(?=a)|b',
    '\\b|\\B',
    '[a]|[b]',
    `${GRINNING_FACE}|`,
    `|${GRINNING_FACE}`,
    '(?:a|)(?:|b)',
    '((|)|)',
    '(|(|))',
    '(?=|)',
    '(?!|)'
];

const ALTERNATION_REJECTED: PinnedPattern[] = [
    ['|*', 1],
    ['||+', 2],
    ['(|?)', 2],
    ['(a|{2})', 3],
    ['(?=|*)', 4],
    ['|)', 1],
    ['(|', 2],
    ['|(', 2],
    ['(?:|', 4],
    ['^|*', 2],
    ['(a|)*+', 5],
    ['a|b|*', 4],
    ['(?!a|)?', 6],
    ['(|)|)', 4]
];

const MIXED_DEPTH_ACCEPTED: string[] = [
    nested(alternate(['(?=', '(?!'], MAX_GROUP_DEPTH)),
    nested(['(?=', ...Array.from({ length: MAX_GROUP_DEPTH - 1 }, () => '(')]),
    nested([...Array.from({ length: MAX_GROUP_DEPTH - 1 }, () => '('), '(?!']),
    nested([...Array.from({ length: MAX_GROUP_DEPTH - 1 }, () => '(?:'), '(?=']),
    `${nested(Array.from({ length: 20 }, () => '(?='))}${nested(Array.from({ length: MAX_GROUP_DEPTH }, () => '('))}`,
    `${'('.repeat(MAX_GROUP_DEPTH - 1)}(a)(b)${')'.repeat(MAX_GROUP_DEPTH - 1)}`,
    `${'(a|'.repeat(MAX_GROUP_DEPTH)}z${')'.repeat(MAX_GROUP_DEPTH)}`,
    `${'(?:'.repeat(MAX_GROUP_DEPTH)}a${')*'.repeat(MAX_GROUP_DEPTH)}`,
    `${'(?:'.repeat(MAX_GROUP_DEPTH)}a${'){2}?'.repeat(MAX_GROUP_DEPTH)}`,
    `${'('.repeat(MAX_GROUP_DEPTH - 1)}(?=a)${')'.repeat(MAX_GROUP_DEPTH - 1)}`,
    `${'('.repeat(MAX_GROUP_DEPTH - 1)}(?=a)(?!b)${')'.repeat(MAX_GROUP_DEPTH - 1)}`,
    `${'(?=a)'.repeat(100)}${nested(alternate(GROUP_OPENERS, MAX_GROUP_DEPTH))}`
];

const MIXED_DEPTH_REJECTED: PinnedPattern[] = [
    [`${'('.repeat(MAX_GROUP_DEPTH - 1)}(?=(?!a))${')'.repeat(MAX_GROUP_DEPTH - 1)}`, MAX_GROUP_DEPTH + 2],
    [`${'('.repeat(MAX_GROUP_DEPTH - 1)}(a)((b))${')'.repeat(MAX_GROUP_DEPTH - 1)}`, MAX_GROUP_DEPTH + 3],
    [`${'(a|'.repeat(FIRST_DEPTH_PAST_LIMIT)}z${')'.repeat(FIRST_DEPTH_PAST_LIMIT)}`, MAX_GROUP_DEPTH * 3],
    [`${'(?:'.repeat(FIRST_DEPTH_PAST_LIMIT)}a${')*'.repeat(FIRST_DEPTH_PAST_LIMIT)}`, MAX_GROUP_DEPTH * 3],
    [`${'('.repeat(MAX_GROUP_DEPTH)}(?<y>a)${')'.repeat(MAX_GROUP_DEPTH)}`, MAX_GROUP_DEPTH],
    [`${'('.repeat(MAX_GROUP_DEPTH)}(?i)`, MAX_GROUP_DEPTH],
    [`${'('.repeat(MAX_GROUP_DEPTH)}(?`, MAX_GROUP_DEPTH],
    [`${'(?=a)'.repeat(100)}${nested(alternate(GROUP_OPENERS, FIRST_DEPTH_PAST_LIMIT))}`, 500 + alternate(GROUP_OPENERS, MAX_GROUP_DEPTH).join('').length],
    [`${GRINNING_FACE}${'('.repeat(FIRST_DEPTH_PAST_LIMIT)}`, MAX_GROUP_DEPTH + 1],
    [`${'('.repeat(MAX_GROUP_DEPTH)}${')'.repeat(HUNDRED_THOUSAND)}`, MAX_GROUP_DEPTH * 2],
    [')'.repeat(HUNDRED_THOUSAND), 0],
    [nested(alternate(['(?=', '(?!'], HUNDRED_THOUSAND)), alternate(['(?=', '(?!'], MAX_GROUP_DEPTH).join('').length],
    [nested(alternate(GROUP_OPENERS, HUNDRED_THOUSAND)), alternate(GROUP_OPENERS, MAX_GROUP_DEPTH).join('').length]
];

const FLAT_ACCEPTED_PATTERNS: Array<readonly [description: string, build: () => string]> = [
    ['a literal run', () => 'a'.repeat(TWO_HUNDRED_THOUSAND)],
    ['starred literals', () => 'a*'.repeat(HUNDRED_THOUSAND)],
    ['shorthand escapes', () => '\\d'.repeat(HUNDRED_THOUSAND)],
    ['unicode escapes', () => '\\u0041'.repeat(TWO_HUNDRED_THOUSAND / 6)],
    ['bare alternation bars', () => '|'.repeat(TWO_HUNDRED_THOUSAND)],
    ['one very long class', () => `[${'a'.repeat(TWO_HUNDRED_THOUSAND - 2)}]`],
    ['a class of undoubled operators', () => `[${'&|'.repeat(HUNDRED_THOUSAND - 1)}]`],
    ['classes of ranges', () => '[a-z0-9]'.repeat(TWO_HUNDRED_THOUSAND / 8)],
    ['lookaheads side by side', () => '(?=a)'.repeat(TWO_HUNDRED_THOUSAND / 5)],
    ['lazy braces', () => 'a{1,2}?'.repeat(Math.floor(TWO_HUNDRED_THOUSAND / 7))],
    ['siblings of maximum depth', () => `${'(?:'.repeat(MAX_GROUP_DEPTH)}a${')'.repeat(MAX_GROUP_DEPTH)}`.repeat(1500)]
];

const FLAT_REJECTED_PATTERNS: Array<readonly [description: string, build: () => string, position: number]> = [
    ['a possessive quantifier after a long literal run', () => `${'a'.repeat(TWO_HUNDRED_THOUSAND - 1)}*+`, TWO_HUNDRED_THOUSAND],
    ['a missing bracket after a very long class', () => `[${'a'.repeat(TWO_HUNDRED_THOUSAND)}`, TWO_HUNDRED_THOUSAND + 1],
    ['a doubled operator after a long class prefix', () => `[${'a'.repeat(HUNDRED_THOUSAND)}&&]`, HUNDRED_THOUSAND + 2],
    ['a count of a hundred thousand digits', () => `a{${'1'.repeat(HUNDRED_THOUSAND)}}`, 1],
    ['an upper bound of a hundred thousand digits', () => `a{1,${'9'.repeat(HUNDRED_THOUSAND)}}`, 1],
    ['a lone surrogate after a long literal run', () => `${'a'.repeat(TWO_HUNDRED_THOUSAND)}${HIGH_SURROGATE}`, TWO_HUNDRED_THOUSAND],
    ['a missing parenthesis after many siblings', () => `${'(?:a)'.repeat(TWO_HUNDRED_THOUSAND / 5)}(`, TWO_HUNDRED_THOUSAND + 1],
    ['a lazy quantifier repeated after many atoms', () => `${'a?'.repeat(HUNDRED_THOUSAND)}??`, TWO_HUNDRED_THOUSAND + 1]
];

const REPRESENTATIVE_REJECTIONS = [
    '\\A', 'a*+', 'a{,3}', 'a{1001}', '(?<y>a)', 'x(?i)', '[]', '[a&&b]', '[z-a]', ']', '(a', '[a', 'a)', '^*', 'abc\uD800', '\\u12',
    '\\', '[a-]', '[\\d-z]', '}', '{', 'a{2,1}', '\\uD800', 'a???', `${GRINNING_FACE}\\A`, nested(Array.from({ length: FIRST_DEPTH_PAST_LIMIT }, () => '(')),
    '(?', '[\\d-]', '\\1', '\\p{L}', '\\-', '(?=a)*', '[^]', '\\x4', '[\\uD83D\\uDE00]'
];

const STATELESS_SEQUENCES: Array<ReadonlyArray<readonly [pattern: string, position: number | undefined]>> = [
    [['(a', 2], ['a', undefined], ['a)', 1], ['(a)', undefined], ['(a', 2]],
    [['a', undefined], ['*', 0], ['a*', undefined], ['+', 0], ['a+', undefined]],
    [['('.repeat(40), MAX_GROUP_DEPTH], ['(a)', undefined], [nested(Array.from({ length: FIRST_DEPTH_PAST_LIMIT }, () => '(?=')), MAX_GROUP_DEPTH * 3], [nested(Array.from({ length: MAX_GROUP_DEPTH }, () => '(?=')), undefined]],
    [['[a&', 3], ['[&]', undefined], ['[&&]', 2], ['[&]', undefined], ['[a', 2], ['[a-z]', undefined]],
    [['^', undefined], ['^*', 1], ['$', undefined], ['$+', 1], ['\\b', undefined], ['\\b?', 2]],
    [['\\uD800', 0], ['\\uD7FF', undefined], ['\\uE000', undefined], ['\\uDFFF', 0], ['\\uD7FF', undefined]],
    [['a{1001}', 1], ['a{1000}', undefined], ['a{2,1}', 1], ['a{1,2}', undefined], ['a{', 1], ['a{1}', undefined]],
    [[`a${HIGH_SURROGATE}`, 1], [`a${HIGH_SURROGATE}${LOW_SURROGATE}`, undefined], [`a${LOW_SURROGATE}`, 1], ['a', undefined]],
    [['(?=a', 4], ['(?=a)', undefined], ['(?=a)*', 5], ['(?:a)*', undefined], ['(?', 0], ['(?:a)', undefined]]
];

const PATTERN_TOKENS = [
    'a', 'a', 'a', 'b', 'b', 'é', GRINNING_FACE, '\\d', '\\w', '\\s', '\\S', '\\b', '\\B', '\\t', '\\x41', '\\u00e9', '\\u', '\\x', '\\.', '\\-', '\\A', '\\1',
    '\\p', '\\\\', '\\', '^', '$', '.', '.', '|', '|', '?', '*', '+', '{', '}', '{2}', '{2,}', '{1,3}', '{1001}', '{0}', '{2,1}', '{,3}', '{1000}',
    '(', '(', ')', ')', '(?:', '(?=', '(?!', '(?<', '(?i)', '(?P<y>', '[', ']', '[^', '-', '&', '&&', '||', '~~', '=', ':', ',', '0', '1', '9',
    HIGH_SURROGATE, LOW_SURROGATE, '\uD800', 'a-z', '[a-z]', '[^a]', '[a-z]+', '\\u0041', '\\uD800', '\\uE000', '\\ud7ff', '\\uDFFF', '\\x4', '\\u12',
    '(a)', '(?:a)', '(?=a)', '(?!a)', 'a*', 'a+?', 'a{2}', 'a{2,3}?', '\\d+', '.*', ' ', '/', '\u2028', '\u0000'
];

const CLASS_TOKENS = [
    'a', 'a', 'b', 'z', 'A', 'Z', '0', '9', '-', '-', '^', '&', '&', '|', '|', '~', '~', '\\-', '\\^', '\\&', '\\|', '\\~', '\\d', '\\w', '\\s', '\\D', '\\x41', '\\x5a',
    '\\x7a', '\\u00e9', '\\u0026', '\\x26', '\\x7c', '\\]', '\\[', '\\\\', '\\b', '\\B', '\\n', '\\t', '\\r', '\\u', '\\x', '[', ']', 'é', GRINNING_FACE, FOLDED_HANDS,
    '\\uD7FF', '\\uE000', '\\uD800', '\\uDFFF', HIGH_SURROGATE, LOW_SURROGATE, '\\uFFFF', LAST_CODE_POINT, '.', '*', '$', '(', ')', '{', '}', '/', ' '
];

function nested(openers: string[], core = 'a'): string {
    return `${openers.join('')}${core}${')'.repeat(openers.length)}`;
}

function alternate(kinds: string[], count: number): string[] {
    return Array.from({ length: count }, (_, level) => kinds[level % kinds.length]);
}

function isAccepted(pattern: string): boolean {
    try {
        grammar.check(pattern);
    } catch (error) {
        if (error instanceof PortablePatternViolation) {
            return false;
        }
        throw error;
    }

    return true;
}

function compilesWithUnicodeFlag(pattern: string): boolean {
    try {
        new RegExp(pattern, 'u');
    } catch (error) {
        if (error instanceof SyntaxError) {
            return false;
        }
        throw error;
    }

    return true;
}

function positionOfViolation(instance: PortablePatternGrammar, pattern: string): number | undefined {
    try {
        instance.check(pattern);
    } catch (error) {
        if (error instanceof PortablePatternViolation) {
            return error.position;
        }
        throw error;
    }

    return undefined;
}

function expectAcceptedAndCompiled(pattern: string): void {
    expect(grammar.check(pattern)).toBeUndefined();
    expect(compilesWithUnicodeFlag(pattern)).toBe(true);
}

function timed<T>(action: () => T): { readonly result: T; readonly elapsed: number } {
    const started = performance.now();
    const result = action();

    return { result, elapsed: performance.now() - started };
}

function isSurrogate(codePoint: number): boolean {
    return codePoint >= FIRST_SURROGATE && codePoint <= LAST_SURROGATE;
}

function codePointLabel(codePoint: number): string {
    return `U+${codePoint.toString(16).toUpperCase().padStart(4, '0')}`;
}

function hexadecimal(codePoint: number, width: number, upperCase: boolean): string {
    const digits = codePoint.toString(16).padStart(width, '0');

    return upperCase ? digits.toUpperCase() : digits;
}

function codePointCount(pattern: string): number {
    return Array.from(pattern).length;
}

function rangeOf(first: number, last: number, step = 1): number[] {
    const values: number[] = [];
    for (let value = first; value <= last; value += step) {
        values.push(value);
    }

    return values;
}

function mismatchesAmong(codePoints: number[], differs: (codePoint: number) => boolean): string[] {
    return codePoints.filter(differs).map(codePointLabel);
}

const BMP_CODE_POINTS = rangeOf(0, BMP_SIZE - 1);
const SAMPLED_CODE_POINTS = [...BMP_CODE_POINTS, ...rangeOf(FIRST_ASTRAL_VALUE, LAST_CODE_POINT_VALUE, ASTRAL_SAMPLE_STEP), LAST_CODE_POINT_VALUE];
const SURROGATE_CODE_POINTS = rangeOf(FIRST_SURROGATE, LAST_SURROGATE);
const NON_HEX_CODE_POINTS = SAMPLED_CODE_POINTS
    .filter((codePoint) => codePoint < 0x300 || codePoint % 17 === 0)
    .filter((codePoint) => !HEX_DIGITS.includes(String.fromCodePoint(codePoint)));

function spellingsOf(codePoint: number): string[] {
    const spellings = [String.fromCodePoint(codePoint)];
    if (codePoint <= MAX_BYTE) {
        spellings.push(`\\x${hexadecimal(codePoint, 2, false)}`, `\\x${hexadecimal(codePoint, 2, true)}`);
    }
    if (codePoint < BMP_SIZE) {
        spellings.push(`\\u${hexadecimal(codePoint, 4, false)}`, `\\u${hexadecimal(codePoint, 4, true)}`);
    }

    return spellings;
}

function rangePatternsFor(low: number, high: number): string[] {
    return spellingsOf(low).flatMap((lowSpelling) => spellingsOf(high).map((highSpelling) => `[${lowSpelling}-${highSpelling}]`));
}

function createRandom(seed: number): () => number {
    let state = seed;

    return () => {
        state = (state + 0x6D2B79F5) | 0;
        let mixed = Math.imul(state ^ (state >>> 15), 1 | state);
        mixed = (mixed + Math.imul(mixed ^ (mixed >>> 7), 61 | mixed)) ^ mixed;

        return ((mixed ^ (mixed >>> 14)) >>> 0) / UINT32_RANGE;
    };
}

function pick<T>(random: () => number, choices: readonly T[]): T {
    return choices[Math.floor(random() * choices.length)];
}

function joinedTokens(random: () => number, tokens: string[], maximumCount: number): string {
    const count = 1 + Math.floor(random() * maximumCount);

    return Array.from({ length: count }, () => pick(random, tokens)).join('');
}

function randomClass(random: () => number): string {
    const negation = random() < 0.3 ? '^' : '';

    return `[${negation}${joinedTokens(random, CLASS_TOKENS, 6)}]`;
}

function randomPatterns(seed: number, count: number): string[] {
    const random = createRandom(seed);

    return Array.from({ length: count }, () => {
        const shape = random();
        if (shape < 0.45) {
            return joinedTokens(random, PATTERN_TOKENS, 8);
        }
        if (shape < 0.8) {
            return `${joinedTokens(random, PATTERN_TOKENS, 2)}${randomClass(random)}${joinedTokens(random, PATTERN_TOKENS, 2)}`;
        }

        return `${randomClass(random)}${pick(random, ['', '*', '{2}', '+?', '{1,2}'])}`;
    });
}

function mutatedPatterns(seed: number, seeds: string[], count: number): string[] {
    const random = createRandom(seed);

    return Array.from({ length: count }, () => {
        const characters = Array.from(pick(random, seeds));
        const index = Math.floor(random() * (characters.length + 1));
        const operation = random();
        if (operation < 0.4) {
            characters.splice(index, 0, pick(random, PATTERN_TOKENS));
        } else if (operation < 0.7) {
            characters.splice(index, 1);
        } else {
            characters.splice(index, 1, pick(random, PATTERN_TOKENS));
        }

        return characters.join('');
    });
}

class ReferenceRecognizer {
    private readonly characters: string[];
    private index = 0;

    constructor(pattern: string) {
        this.characters = Array.from(pattern);
    }

    accepts(): boolean {
        return this.pattern(0) && this.index === this.characters.length;
    }

    private pattern(depth: number): boolean {
        let more = true;
        while (more) {
            if (!this.alternative(depth)) {
                return false;
            }
            more = this.take('|');
        }

        return true;
    }

    private alternative(depth: number): boolean {
        while (this.index < this.characters.length && this.peek() !== '|' && this.peek() !== ')') {
            if (!this.term(depth)) {
                return false;
            }
        }

        return true;
    }

    private term(depth: number): boolean {
        if (this.peek() === '^' || this.peek() === '$') {
            this.index += 1;

            return true;
        }
        if (this.startsWith('\\b') || this.startsWith('\\B')) {
            this.index += 2;

            return true;
        }
        if (this.startsWith('(?=') || this.startsWith('(?!')) {
            this.index += 3;

            return this.groupBody(depth);
        }

        return this.atom(depth) && this.quantifier();
    }

    private atom(depth: number): boolean {
        const first = this.peek();
        if (first === undefined) {
            return false;
        }
        if (first === '(') {
            return this.group(depth);
        }
        if (first === '[') {
            return this.characterClass();
        }
        if (first === '\\') {
            return this.escape(false) !== undefined;
        }
        if (first === '.') {
            this.index += 1;

            return true;
        }
        if (METACHARACTERS.includes(first) || isSurrogate(first.codePointAt(0) ?? 0)) {
            return false;
        }
        this.index += 1;

        return true;
    }

    private group(depth: number): boolean {
        this.index += 1;
        if (this.take('?') && !this.take(':')) {
            return false;
        }

        return this.groupBody(depth);
    }

    private groupBody(depth: number): boolean {
        if (depth + 1 > MAX_GROUP_DEPTH) {
            return false;
        }

        return this.pattern(depth + 1) && this.take(')');
    }

    private escape(insideClass: boolean): ClassMember | undefined {
        this.index += 1;
        const letter = this.characters[this.index];
        this.index += 1;
        if (letter === undefined) {
            return undefined;
        }
        if ('dDwWsS'.includes(letter)) {
            return { kind: 'shorthand' };
        }
        const control = ['t', 'n', 'r'].indexOf(letter);
        if (control >= 0) {
            return { kind: 'character', value: [0x09, 0x0A, 0x0D][control] };
        }
        if (letter === 'x') {
            return this.hexadecimalEscape(2);
        }
        if (letter === 'u') {
            const unicode = this.hexadecimalEscape(4);

            return unicode?.kind === 'character' && isSurrogate(unicode.value) ? undefined : unicode;
        }
        if (METACHARACTERS.includes(letter) || (insideClass && letter === '-')) {
            return { kind: 'character', value: letter.codePointAt(0) ?? 0 };
        }

        return undefined;
    }

    private hexadecimalEscape(width: number): ClassMember | undefined {
        const digits = this.characters.slice(this.index, this.index + width);
        if (digits.length < width || !digits.every((digit) => digit.length === 1 && HEX_DIGITS.includes(digit))) {
            return undefined;
        }
        this.index += width;

        return { kind: 'character', value: Number.parseInt(digits.join(''), 16) };
    }

    private characterClass(): boolean {
        this.index += 1;
        this.take('^');
        const bareOperators = new Set<number>();
        let items = 0;
        while (this.peek() !== ']') {
            if (this.peek() === undefined || !this.classItem(bareOperators)) {
                return false;
            }
            items += 1;
        }
        this.index += 1;

        return items > 0;
    }

    private classItem(bareOperators: Set<number>): boolean {
        const low = this.classMember(bareOperators);
        if (low === undefined) {
            return false;
        }
        if (this.peek() !== '-') {
            return true;
        }
        this.index += 1;
        const high = this.classMember(bareOperators);

        return low.kind === 'character' && high?.kind === 'character' && low.value <= high.value;
    }

    private classMember(bareOperators: Set<number>): ClassMember | undefined {
        const first = this.peek();
        if (first === undefined) {
            return undefined;
        }
        if (first === '\\') {
            return this.escape(true);
        }
        const value = first.codePointAt(0) ?? 0;
        if (REJECTED_SINGLE_CLASS_CHARACTERS.includes(first) || isSurrogate(value)) {
            return undefined;
        }
        const position = this.index;
        this.index += 1;
        if ('&|~'.includes(first)) {
            if (bareOperators.has(position - 1) && this.characters[position - 1] === first) {
                return undefined;
            }
            bareOperators.add(position);
        }

        return { kind: 'character', value };
    }

    private quantifier(): boolean {
        const first = this.peek();
        if (first === '{') {
            if (!this.braces()) {
                return false;
            }
        } else if (first === '*' || first === '+' || first === '?') {
            this.index += 1;
        } else {
            return true;
        }
        this.take('?');

        return true;
    }

    private braces(): boolean {
        this.index += 1;
        const lower = this.digits();
        if (lower === undefined) {
            return false;
        }
        if (this.take('}')) {
            return lower <= 1000;
        }
        if (!this.take(',')) {
            return false;
        }
        if (this.take('}')) {
            return lower <= 1000;
        }
        const upper = this.digits();

        return upper !== undefined && this.take('}') && lower <= upper && upper <= 1000;
    }

    private digits(): number | undefined {
        let taken = '';
        while (taken.length < 4 && /^[0-9]$/.test(this.peek() ?? '')) {
            taken += this.peek();
            this.index += 1;
        }

        return taken === '' ? undefined : Number(taken);
    }

    private peek(): string | undefined {
        return this.characters[this.index];
    }

    private startsWith(text: string): boolean {
        return this.characters.slice(this.index, this.index + text.length).join('') === text;
    }

    private take(expected: string): boolean {
        if (this.peek() !== expected) {
            return false;
        }
        this.index += 1;

        return true;
    }
}

function referenceAccepts(pattern: string): boolean {
    return new ReferenceRecognizer(pattern).accepts();
}

function disagreementsWithReference(patterns: string[]): string[] {
    return patterns
        .filter((pattern) => isAccepted(pattern) !== referenceAccepts(pattern))
        .slice(0, 20)
        .map((pattern) => `${JSON.stringify(pattern)} grammar=${isAccepted(pattern)}`);
}

function acceptedButUncompilable(patterns: string[]): string[] {
    return patterns.filter((pattern) => isAccepted(pattern) && !compilesWithUnicodeFlag(pattern)).slice(0, 20).map((pattern) => JSON.stringify(pattern));
}

describe('Given astral literals and astral class ranges', () => {
    it.each(ASTRAL_ACCEPTED)('When %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(ASTRAL_REJECTED)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });

    it.each(ASTRAL_REJECTED_AT_UNPINNED_POSITIONS)('When %j is checked Then it is rejected inside the pattern', (pattern) => {
        const { position } = violationOf(pattern);

        expect(position).toBeGreaterThanOrEqual(0);
        expect(position).toBeLessThanOrEqual(codePointCount(pattern));
    });
});

describe('Given surrogate pairs and lone surrogates', () => {
    it.each(SURROGATE_ACCEPTED)('When the valid pair in %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(SURROGATE_REJECTED)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });

    it('When every surrogate is a pattern or the only class member Then each is rejected at its own position', () => {
        const wrongPositions = mismatchesAmong(SURROGATE_CODE_POINTS, (codePoint) => {
            const surrogate = String.fromCodePoint(codePoint);

            return violationOf(surrogate).position !== 0 || violationOf(`[${surrogate}]`).position !== 1 || violationOf(`a${surrogate}b`).position !== 1;
        });

        expect(wrongPositions).toEqual([]);
    });

    it('When high and low surrogates sampled across both halves are paired Then every pair is accepted and its reversal is rejected', () => {
        const highs = rangeOf(FIRST_SURROGATE, FIRST_SURROGATE + HIGH_SURROGATE_COUNT - 1, 63);
        const lows = rangeOf(FIRST_SURROGATE + HIGH_SURROGATE_COUNT, LAST_SURROGATE, 61);
        const failures = highs.flatMap((high) => lows.flatMap((low) => {
            const pair = `${String.fromCodePoint(high)}${String.fromCodePoint(low)}`;
            const reversed = `${String.fromCodePoint(low)}${String.fromCodePoint(high)}`;
            const pairIsAccepted = isAccepted(pair) && isAccepted(`[${pair}]`) && compilesWithUnicodeFlag(`[${pair}]`);
            const reversalIsRejected = violationOf(reversed).position === 0 && violationOf(`[${reversed}]`).position === 1;

            return pairIsAccepted && reversalIsRejected ? [] : [`${codePointLabel(high)} ${codePointLabel(low)}`];
        }));

        expect(failures).toEqual([]);
    });
});

describe('Given \\u escapes around the surrogate block', () => {
    it.each(UNICODE_ESCAPE_ACCEPTED)('When %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(UNICODE_ESCAPE_ENDPOINTS)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });

    it.each(FULL_WIDTH_ESCAPE_DIGITS)('When %j with full width digits is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });

    it.each([false, true])('When every four digit escape is checked with upper case digits %s Then exactly the surrogates are rejected', (upperCase) => {
        const wrong = mismatchesAmong(BMP_CODE_POINTS, (codePoint) => {
            const escape = `\\u${hexadecimal(codePoint, 4, upperCase)}`;
            const outside = isSurrogate(codePoint) ? violationOf(escape).position === 0 : isAccepted(escape) && compilesWithUnicodeFlag(escape);
            const inside = isSurrogate(codePoint) ? violationOf(`[${escape}]`).position === 1 : isAccepted(`[${escape}]`) && compilesWithUnicodeFlag(`[${escape}]`);

            return !outside || !inside;
        });

        expect(wrong).toEqual([]);
    });

    it('When every byte escape is checked in either case Then it is accepted and compiles', () => {
        const wrong = mismatchesAmong(rangeOf(0, MAX_BYTE), (codePoint) => [false, true].some((upperCase) => {
            const escape = `\\x${hexadecimal(codePoint, 2, upperCase)}`;

            return !isAccepted(escape) || !isAccepted(`[${escape}]`) || !compilesWithUnicodeFlag(escape) || !compilesWithUnicodeFlag(`[${escape}]`);
        }));

        expect(wrong).toEqual([]);
    });

    it('When a hex digit slot of a byte or unicode escape holds anything but a hex digit Then the escape is rejected at its backslash', () => {
        const wrong = mismatchesAmong(NON_HEX_CODE_POINTS, (codePoint) => {
            const other = String.fromCodePoint(codePoint);
            const escapes = [`\\x${other}1`, `\\x1${other}`, `\\u${other}123`, `\\u1${other}23`, `\\u12${other}3`, `\\u123${other}`];

            return escapes.some((escape) => positionOfViolation(grammar, escape) !== 0 || positionOfViolation(grammar, `[${escape}]`) !== 1);
        });

        expect(wrong).toEqual([]);
    });
});

describe('Given ranges whose endpoints are escapes or literals', () => {
    it.each(ENDPOINT_ESCAPE_ACCEPTED)('When %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(ENDPOINT_ESCAPE_REJECTED)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });

    it('When every ordered pair of boundary code points is spelled every way as a range Then it is accepted exactly when low is not above high by code point', () => {
        const endpoints = [0x00, 0x09, 0x0D, 0x41, 0x5A, 0x7A, MAX_BYTE, 0x100, 0x7FF, 0x800, 0xD7FF, 0xE000, 0xFFFF, FIRST_ASTRAL_VALUE, 0x1F600, 0x1F64F, LAST_CODE_POINT_VALUE];
        const failures = endpoints.flatMap((low) => endpoints.flatMap((high) => rangePatternsFor(low, high).filter((pattern) => {
            if (low > high) {
                return !(isAccepted(pattern) === false && violationOf(pattern).position === 1);
            }

            return !isAccepted(pattern) || !compilesWithUnicodeFlag(pattern);
        })));

        expect(failures).toEqual([]);
    });

    it.each(ESCAPED_OPERATOR_ACCEPTED)('When %j with escaped or separated operators is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });
});

describe('Given every single code point as a pattern, a class member or an escape letter', () => {
    it('When it stands alone Then it is a literal unless it is a surrogate or opens, closes or repeats something', () => {
        const wrong = mismatchesAmong(SAMPLED_CODE_POINTS, (codePoint) => {
            const character = String.fromCodePoint(codePoint);
            const expected = !isSurrogate(codePoint) && !REJECTED_SINGLE_CHARACTERS.includes(character);

            return isAccepted(character) !== expected || (expected && !compilesWithUnicodeFlag(character));
        });

        expect(wrong).toEqual([]);
    });

    it('When it is the only member of a class Then it is a member unless it is a surrogate or one of backslash, brackets, hyphen and caret', () => {
        const wrong = mismatchesAmong(SAMPLED_CODE_POINTS, (codePoint) => {
            const character = String.fromCodePoint(codePoint);
            const pattern = `[${character}]`;
            const expected = !isSurrogate(codePoint) && !REJECTED_SINGLE_CLASS_CHARACTERS.includes(character);

            return isAccepted(pattern) !== expected || (expected && !compilesWithUnicodeFlag(pattern));
        });

        expect(wrong).toEqual([]);
    });

    it('When it follows a backslash outside a class Then only the listed escape letters are accepted and the rest are rejected at the backslash', () => {
        const wrong = mismatchesAmong(SAMPLED_CODE_POINTS, (codePoint) => {
            const character = String.fromCodePoint(codePoint);
            const pattern = `\\${character}`;
            const expected = ESCAPES_OUTSIDE_CLASS.includes(character) && !isSurrogate(codePoint);
            if (expected) {
                return !isAccepted(pattern) || !compilesWithUnicodeFlag(pattern);
            }

            return isSurrogate(codePoint) ? isAccepted(pattern) : positionOfViolation(grammar, pattern) !== 0;
        });

        expect(wrong).toEqual([]);
    });

    it('When it follows a backslash inside a class Then only the listed escape letters are accepted and the rest are rejected at the backslash', () => {
        const wrong = mismatchesAmong(SAMPLED_CODE_POINTS, (codePoint) => {
            const character = String.fromCodePoint(codePoint);
            const pattern = `[\\${character}]`;
            const expected = ESCAPES_INSIDE_CLASS.includes(character) && !isSurrogate(codePoint);
            if (expected) {
                return !isAccepted(pattern) || !compilesWithUnicodeFlag(pattern);
            }

            return isSurrogate(codePoint) ? isAccepted(pattern) : positionOfViolation(grammar, pattern) !== 1;
        });

        expect(wrong).toEqual([]);
    });
});

describe('Given braces after an atom', () => {
    it.each(BRACE_ACCEPTED)('When %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(BRACE_REJECTED)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });
});

describe('Given a quantifier directly after an opener or a bar', () => {
    it.each(QUANTIFIER_FORMS)('When %j follows a bar Then it is rejected at the quantifier', (form) => {
        expect(violationOf(`|${form}`).position).toBe(1);
        expect(violationOf(`a|${form}`).position).toBe(2);
        expect(violationOf(`(a|${form})`).position).toBe(3);
    });

    it.each(QUANTIFIER_FORMS)('When %j follows a group opener Then it is rejected at the quantifier', (form) => {
        const failures = OPENERS_BEFORE_QUANTIFIER
            .filter(([, opener]) => !(opener === '(' && form.startsWith('?')))
            .filter(([prefix, opener]) => violationOf(`${prefix}${opener}${form})`).position !== codePointCount(`${prefix}${opener}`));

        expect(failures).toEqual([]);
    });

    it.each(['?', '??'])('When %j follows a bare opening parenthesis Then it is rejected inside the pattern', (form) => {
        const { position } = violationOf(`(${form})`);

        expect(position).toBeLessThanOrEqual(1);
    });
});

describe('Given bars at the start, at the end and doubled', () => {
    it.each(ALTERNATION_ACCEPTED)('When %j is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(ALTERNATION_REJECTED)('When %j is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });
});

describe('Given group kinds mixed up to the depth limit', () => {
    it.each(MIXED_DEPTH_ACCEPTED)('When the nesting %# is checked Then it is accepted and compiles with the u flag', (pattern) => {
        expectAcceptedAndCompiled(pattern);
    });

    it.each(MIXED_DEPTH_REJECTED)('When the nesting %# is checked Then it is rejected at position %i', (pattern, position) => {
        expect(violationOf(pattern).position).toBe(position);
    });
});

describe('Given very large patterns', () => {
    it.each(FLAT_ACCEPTED_PATTERNS)('When %s are checked Then they are accepted within the time limit', (_description, build) => {
        const pattern = build();

        const { result, elapsed } = timed(() => isAccepted(pattern));

        expect(result).toBe(true);
        expect(elapsed).toBeLessThan(TIME_LIMIT_MILLISECONDS);
    });

    it.each(FLAT_REJECTED_PATTERNS)('When %s is checked Then it is rejected at the right position within the time limit', (_description, build, position) => {
        const pattern = build();

        const { result, elapsed } = timed(() => violationOf(pattern));

        expect(result.position).toBe(position);
        expect(elapsed).toBeLessThan(TIME_LIMIT_MILLISECONDS);
    });

    it('When a hundred thousand nested groups of any kind are checked Then the rejection is immediate and at the 33rd opener', () => {
        const patterns = GROUP_OPENERS.map((opener) => `${opener.repeat(HUNDRED_THOUSAND)}a${')'.repeat(HUNDRED_THOUSAND)}`);

        const { result, elapsed } = timed(() => patterns.map((pattern) => violationOf(pattern).position));

        expect(result).toEqual(GROUP_OPENERS.map((opener) => opener.length * MAX_GROUP_DEPTH));
        expect(elapsed).toBeLessThan(TIME_LIMIT_MILLISECONDS);
    });
});

describe('Given one grammar instance that is reused', () => {
    const sequences = STATELESS_SEQUENCES.map((sequence, index) => ({ index, sequence }));

    it.each(sequences)('When the sequence $index is checked in order on one instance Then every verdict is independent of the earlier ones', ({ sequence }) => {
        const sharedGrammar = new PortablePatternGrammar();

        const verdicts = sequence.map(([pattern]) => positionOfViolation(sharedGrammar, pattern));

        expect(verdicts).toEqual(sequence.map(([, position]) => position));
    });

    it('When the same patterns are checked on two instances in opposite orders Then both reach the same verdicts', () => {
        const patterns = STATELESS_SEQUENCES.flat().map(([pattern]) => pattern);
        const forward = new PortablePatternGrammar();
        const backward = new PortablePatternGrammar();

        const forwardVerdicts = patterns.map((pattern) => positionOfViolation(forward, pattern));
        const backwardVerdicts = [...patterns].reverse().map((pattern) => positionOfViolation(backward, pattern)).reverse();

        expect(backwardVerdicts).toEqual(forwardVerdicts);
    });
});

describe('Given a rejected pattern', () => {
    it.each(REPRESENTATIVE_REJECTIONS)('When %j is checked Then the error is a PortablePatternViolation and an Error whose message states its reason and position', (pattern) => {
        let thrown: unknown;

        try {
            grammar.check(pattern);
        } catch (error) {
            thrown = error;
        }

        expect(thrown).toBeInstanceOf(PortablePatternViolation);
        expect(thrown).toBeInstanceOf(Error);
        const { reason, position, message } = thrown as PortablePatternViolation;
        expect(message).toBe(`${reason} at position ${position}`);
        expect(reason).not.toBe('');
        expect(Number.isInteger(position)).toBe(true);
        expect(position).toBeGreaterThanOrEqual(0);
        expect(position).toBeLessThanOrEqual(codePointCount(pattern));
    });

    it('When the same pattern is rejected twice Then the two errors are distinct objects with equal reason and position', () => {
        const first = violationOf('a*+');
        const second = violationOf('a*+');

        expect(second).not.toBe(first);
        expect([second.reason, second.position]).toEqual([first.reason, first.position]);
    });
});

describe('Given patterns assembled from grammar and near-grammar tokens', () => {
    const randomPatternSet = randomPatterns(20261210, FUZZ_PATTERN_COUNT);
    const acceptedSeeds = [
        ...ASTRAL_ACCEPTED,
        ...BRACE_ACCEPTED,
        ...ALTERNATION_ACCEPTED,
        ...ENDPOINT_ESCAPE_ACCEPTED,
        ...UNICODE_ESCAPE_ACCEPTED,
        '^(?!tmp)[a-z]+$',
        '(?:19|20)\\d{2}',
        '[A-Za-z0-9_\\-]+',
        '(?=\\d)\\w{1,8}\\b'
    ];
    const mutatedPatternSet = mutatedPatterns(1209, acceptedSeeds, FUZZ_PATTERN_COUNT);

    it('When random token strings are checked Then the verdicts equal an independent reading of the grammar', () => {
        expect(disagreementsWithReference(randomPatternSet)).toEqual([]);
    });

    it('When mutated accepted patterns are checked Then the verdicts equal an independent reading of the grammar', () => {
        expect(disagreementsWithReference(mutatedPatternSet)).toEqual([]);
    });

    it('When random token strings are checked Then every accepted one compiles with the u flag and enough are accepted', () => {
        const acceptedCount = randomPatternSet.filter(isAccepted).length;

        expect(acceptedButUncompilable(randomPatternSet)).toEqual([]);
        expect(acceptedCount).toBeGreaterThan(1000);
    });

    it('When mutated accepted patterns are checked Then every accepted one compiles with the u flag and enough are rejected', () => {
        const rejectedCount = mutatedPatternSet.filter((pattern) => !isAccepted(pattern)).length;

        expect(acceptedButUncompilable(mutatedPatternSet)).toEqual([]);
        expect(rejectedCount).toBeGreaterThan(1000);
    });

    it('When any of these patterns is rejected Then its position lies inside the pattern', () => {
        const outside = [...randomPatternSet, ...mutatedPatternSet].filter((pattern) => {
            try {
                grammar.check(pattern);
            } catch (error) {
                return !(error instanceof PortablePatternViolation) || error.position < 0 || error.position > codePointCount(pattern);
            }

            return false;
        });

        expect(outside.slice(0, 20).map((pattern) => JSON.stringify(pattern))).toEqual([]);
    });
});
