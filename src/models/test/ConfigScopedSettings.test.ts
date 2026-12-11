import { ChangeAction, ChangeKind } from '../src';
import { allowedValuesAt, sorted } from './support/AllowedValues';
import { JsonObject, JsonValue, documentWith } from './support/ConfigDocument';
import { SCOPES } from './support/ConfigScopes';
import { ALL_EVOLUTION_PRESETS } from './support/ConfigVocabulary';
import { ALL_OBJECT_INTEGRITIES, REJECTED_INTEGRITIES } from './support/ObjectIntegrityCases';
import { expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface InvalidSetting {
    readonly description: string;
    readonly setting: string;
    readonly value: JsonValue;
    readonly errorPointer: string;
    readonly messageFragments: readonly string[];
}

interface ValidSetting {
    readonly description: string;
    readonly setting: string;
    readonly value: JsonValue;
}

interface LimitValue {
    readonly description: string;
    readonly value: JsonValue;
}

interface RejectedPreset {
    readonly description: string;
    readonly preset: JsonValue;
}

const UNEXPECTED = 'unexpectedProperty';

const REJECTED_PRESETS: RejectedPreset[] = [
    { description: 'the removed locked preset', preset: 'locked' },
    { description: 'a capitalised auto', preset: 'Auto' },
    { description: 'an upper case strict', preset: 'STRICT' },
    { description: 'auto with a leading space', preset: ' auto' },
    { description: 'an empty name', preset: '' },
    { description: 'null', preset: null },
    { description: 'a number', preset: 1 },
    { description: 'true', preset: true },
    { description: 'a list holding a valid preset', preset: ['auto']},
    { description: 'an empty object', preset: {}}
];

const NON_APPLY_ACTIONS: ChangeAction[] = ['propose', 'quarantine', 'ignore'];

const ALL_CHANGE_KINDS: ChangeKind[] = [
    'columnAdded',
    'fieldAdded',
    'typeWidened',
    'typeNarrowerInFile',
    'typeConflict',
    'positionMismatch',
    'columnMissing',
    'fieldMissing',
    'fieldCaseMismatch'
];

const KINDS_THAT_MAY_BE_APPLIED: ChangeKind[] = ['columnAdded', 'fieldAdded', 'typeWidened'];

const KINDS_THAT_MUST_NOT_BE_APPLIED: ChangeKind[] = [
    'typeNarrowerInFile',
    'typeConflict',
    'positionMismatch',
    'columnMissing',
    'fieldMissing',
    'fieldCaseMismatch'
];

function invalidSetting(description: string, setting: string, value: JsonValue, errorPointer: string, ...messageFragments: string[]): InvalidSetting {
    return { description, setting, value, errorPointer, messageFragments };
}

function validSetting(description: string, setting: string, value: JsonValue): ValidSetting {
    return { description, setting, value };
}

function evolutionOverriding(kind: string, action: string): JsonObject {
    return {
        overrides: { [kind]: action }
    };
}

const INSPECTION_LIMITS: string[] = ['parquetTailBytes', 'textHeadBytes', 'exactCountMaxBytes'];

const REJECTED_LIMIT_VALUES: LimitValue[] = [
    { description: 'a large negative number', value: -1000000 },
    { description: 'negative zero', value: -0 },
    { description: 'a fraction just above the smallest limit', value: 8.0000001 },
    { description: 'the smallest positive fraction', value: Number.MIN_VALUE },
    { description: 'a number written as a string', value: '1048576' },
    { description: 'true', value: true },
    { description: 'false', value: false },
    { description: 'a list with a number', value: [4096]},
    { description: 'an empty object', value: {}},
    { description: 'not a number', value: Number.NaN },
    { description: 'positive infinity', value: Number.POSITIVE_INFINITY },
    { description: 'negative infinity', value: Number.NEGATIVE_INFINITY }
];

const ACCEPTED_LIMIT_VALUES: LimitValue[] = [
    { description: 'the largest safe integer', value: Number.MAX_SAFE_INTEGER },
    { description: 'two to the power of 53', value: 2 ** 53 },
    { description: 'two to the power of 63', value: 2 ** 63 },
    { description: 'one sextillion', value: 1e21 },
    { description: 'the largest finite number', value: Number.MAX_VALUE }
];

const INVALID_SETTINGS: InvalidSetting[] = [
    invalidSetting('a mode other than active or shadow', '/mode', 'passive', '/mode'),
    invalidSetting('an empty timezone', '/timezone', '', '/timezone'),
    invalidSetting('a negative removal grace period', '/removalGraceSeconds', -1, '/removalGraceSeconds'),
    invalidSetting('a fractional removal grace period', '/removalGraceSeconds', 1.5, '/removalGraceSeconds'),

    invalidSetting('a partition key without a name', '/partitionKeys', [{ segment: 'arrivalYear={value}' }], '/partitionKeys/0', 'name'),
    invalidSetting('a partition key without a segment', '/partitionKeys', [{ name: 'arrivalyear' }], '/partitionKeys/0', 'segment'),
    invalidSetting('a partition key name with uppercase', '/partitionKeys', [{ name: 'ArrivalYear', segment: 'arrivalYear={value}' }], '/partitionKeys/0/name'),
    invalidSetting('a segment without the value placeholder', '/partitionKeys', [{ name: 'arrivalyear', segment: 'arrivalYear=' }], '/partitionKeys/0/segment'),
    invalidSetting('a segment with the value placeholder twice', '/partitionKeys', [{ name: 'arrivalyear', segment: 'year={value}-{value}' }], '/partitionKeys/0/segment'),
    invalidSetting('a segment spanning two path segments', '/partitionKeys', [{ name: 'arrivalyear', segment: 'year={value}/month' }], '/partitionKeys/0/segment'),
    invalidSetting('an empty partition key pattern', '/partitionKeys', [{ name: 'arrivalyear', segment: 'arrivalYear={value}', pattern: '' }], '/partitionKeys/0/pattern'),
    invalidSetting('an unexpected property in a partition key', '/partitionKeys', [{ name: 'arrivalyear', segment: 'arrivalYear={value}', [UNEXPECTED]: true }], '/partitionKeys/0', UNEXPECTED),

    invalidSetting('a partition index without a name', '/partitionIndex', {}, '/partitionIndex', 'name'),
    invalidSetting('an empty partition index name', '/partitionIndex', { name: '' }, '/partitionIndex/name'),
    invalidSetting('an unexpected property in a partition index', '/partitionIndex', { name: 'crawler_index', [UNEXPECTED]: true }, '/partitionIndex', UNEXPECTED),

    invalidSetting('an unknown evolution preset', '/evolution', { preset: 'aggressive' }, '/evolution/preset'),
    invalidSetting('a textual bootstrap flag', '/evolution', { bootstrap: 'yes' }, '/evolution/bootstrap'),
    invalidSetting('an unexpected property in evolution', '/evolution', { [UNEXPECTED]: true }, '/evolution', UNEXPECTED),
    invalidSetting('an override for an unknown change kind', '/evolution', evolutionOverriding('columnRenamed', 'propose'), '/evolution/overrides', 'columnRenamed'),
    invalidSetting('an override with an unknown action', '/evolution', evolutionOverriding('columnAdded', 'reject'), '/evolution/overrides/columnAdded'),

    invalidSetting('a parquet tail of 4 bytes', '/inspection', { parquetTailBytes: 4 }, '/inspection/parquetTailBytes'),
    invalidSetting('a parquet tail of 7 bytes', '/inspection', { parquetTailBytes: 7 }, '/inspection/parquetTailBytes'),
    invalidSetting('a text head of 0 bytes', '/inspection', { textHeadBytes: 0 }, '/inspection/textHeadBytes'),
    invalidSetting('an exact count limit of 0 bytes', '/inspection', { exactCountMaxBytes: 0 }, '/inspection/exactCountMaxBytes'),
    invalidSetting('a negative exact count limit', '/inspection', { exactCountMaxBytes: -1 }, '/inspection/exactCountMaxBytes'),
    invalidSetting('a fractional parquet tail', '/inspection', { parquetTailBytes: 100.5 }, '/inspection/parquetTailBytes'),
    invalidSetting('a fractional text head', '/inspection', { textHeadBytes: 10.5 }, '/inspection/textHeadBytes'),
    invalidSetting('a fractional exact count limit', '/inspection', { exactCountMaxBytes: 10.5 }, '/inspection/exactCountMaxBytes'),
    invalidSetting('an unexpected property in inspection', '/inspection', { [UNEXPECTED]: true }, '/inspection', UNEXPECTED),

    invalidSetting('a lookback of zero hours', '/reconcile', { lookbackHours: 0 }, '/reconcile/lookbackHours'),
    invalidSetting('a negative lookback', '/reconcile', { lookbackHours: -1 }, '/reconcile/lookbackHours'),
    invalidSetting('a fractional lookback', '/reconcile', { lookbackHours: 1.5 }, '/reconcile/lookbackHours'),
    invalidSetting('a lookback written as a string', '/reconcile', { lookbackHours: '72' }, '/reconcile/lookbackHours'),
    invalidSetting('a reconcile setting that is a number', '/reconcile', 72, '/reconcile'),
    invalidSetting('an unexpected property in reconcile', '/reconcile', { [UNEXPECTED]: true }, '/reconcile', UNEXPECTED),

    ...REJECTED_PRESETS.map(({ description, preset }) => invalidSetting(`${description} as the evolution preset`, '/evolution', { preset }, '/evolution/preset')),
    ...REJECTED_INTEGRITIES.map(({ description, integrity }) => invalidSetting(`${description} as the integrity`, '/integrity', integrity, '/integrity')),
    ...KINDS_THAT_MUST_NOT_BE_APPLIED.map((kind) => invalidSetting(`apply for ${kind}`, '/evolution', evolutionOverriding(kind, 'apply'), `/evolution/overrides/${kind}`)),
    ...INSPECTION_LIMITS.flatMap((limit) => REJECTED_LIMIT_VALUES.map(({ description, value }) => (
        invalidSetting(`${description} as ${limit}`, '/inspection', { [limit]: value }, `/inspection/${limit}`)
    )))
];

const VALID_SETTINGS: ValidSetting[] = [
    validSetting('the active mode', '/mode', 'active'),
    validSetting('a named timezone', '/timezone', 'America/Chicago'),
    validSetting('no grace period before removal', '/removalGraceSeconds', 0),
    validSetting('no partition keys', '/partitionKeys', []),
    validSetting('a partition key with a pattern', '/partitionKeys', [{ name: 'arrivalyear', segment: 'arrivalYear={value}', pattern: '\\d{4}' }]),
    validSetting('a partition key without a pattern', '/partitionKeys', [{ name: 'arrivalyear', segment: 'arrivalYear={value}' }]),
    validSetting('a segment with a prefix and suffix around the placeholder', '/partitionKeys', [{ name: 'arrivalyear', segment: 'y_{value}_utc' }]),
    validSetting('a partition index name with capitals, hyphens and underscores', '/partitionIndex', { name: 'Example-Index_1' }),
    validSetting('a partition index name with a capital, a dot and a space', '/partitionIndex', { name: 'My Index.v2' }),
    validSetting('a partition index name with spaces', '/partitionIndex', { name: 'index with spaces' }),
    validSetting('a partition index name with a non-ASCII letter', '/partitionIndex', { name: 'ä-index' }),
    validSetting('an empty evolution policy', '/evolution', {}),
    validSetting('bootstrap enabled', '/evolution', { bootstrap: true }),
    validSetting('an empty inspection', '/inspection', {}),
    validSetting('the smallest parquet tail', '/inspection', { parquetTailBytes: 8 }),
    validSetting('the smallest text head', '/inspection', { textHeadBytes: 1 }),
    validSetting('the smallest exact count limit', '/inspection', { exactCountMaxBytes: 1 }),
    validSetting('every inspection limit', '/inspection', { parquetTailBytes: 131072, textHeadBytes: 4096, exactCountMaxBytes: 1048576 }),
    validSetting('an empty reconcile setting', '/reconcile', {}),
    validSetting('a lookback of one hour', '/reconcile', { lookbackHours: 1 }),
    validSetting('a lookback of one week', '/reconcile', { lookbackHours: 168 }),

    ...ALL_EVOLUTION_PRESETS.map((preset) => validSetting(`the ${preset} preset`, '/evolution', { preset })),
    ...ALL_OBJECT_INTEGRITIES.map((integrity) => validSetting(`the ${integrity} integrity`, '/integrity', integrity)),
    ...ALL_CHANGE_KINDS.flatMap((kind) => NON_APPLY_ACTIONS.map((action) => validSetting(`${action} for ${kind}`, '/evolution', evolutionOverriding(kind, action)))),
    ...KINDS_THAT_MAY_BE_APPLIED.map((kind) => validSetting(`apply for ${kind}`, '/evolution', evolutionOverriding(kind, 'apply'))),
    ...INSPECTION_LIMITS.flatMap((limit) => ACCEPTED_LIMIT_VALUES.map(({ description, value }) => (
        validSetting(`${description} as ${limit}`, '/inspection', { [limit]: value })
    )))
];

describe.each(SCOPES)('settings in $name', ({ path }) => {
    it.each(INVALID_SETTINGS)('rejects $description', ({ setting, value, errorPointer, messageFragments }) => {
        const document = documentWith(`${path}${setting}`, value);

        expectErrorAt(document, `${path}${errorPointer}`, ...messageFragments);
    });

    it.each(VALID_SETTINGS)('accepts $description', ({ setting, value }) => {
        const document = documentWith(`${path}${setting}`, value);

        expectAccepted(document);
    });

    it('names exactly the four presets as allowed when rejecting an unknown preset', () => {
        const document = documentWith(`${path}/evolution`, { preset: 'aggressive' });

        const allowedPresets = allowedValuesAt(document, `${path}/evolution/preset`);

        expect(allowedPresets).toEqual(sorted(ALL_EVOLUTION_PRESETS));
    });
});
