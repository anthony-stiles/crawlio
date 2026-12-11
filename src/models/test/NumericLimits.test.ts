import { MAXIMUM_LOOKBACK_HOURS } from '../src';
import { ConfigDocument, JsonObject, JsonValue } from './support/ConfigDocument';
import { SCOPES } from './support/ConfigScopes';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface LimitedSetting {
    readonly name: string;
    readonly settingPath: string;
    readonly limitPath: string;
    readonly maximum: number;
    readonly shapeOf: (limit: JsonValue) => JsonValue;
}

interface Excess {
    readonly description: string;
    readonly valueOf: (maximum: number) => number;
}

const LIMITED_SETTINGS: LimitedSetting[] = [
    {
        name: 'removalGraceSeconds',
        settingPath: '/removalGraceSeconds',
        limitPath: '/removalGraceSeconds',
        maximum: 2592000,
        shapeOf: (limit) => limit
    },
    {
        name: 'reconcile.lookbackHours',
        settingPath: '/reconcile',
        limitPath: '/reconcile/lookbackHours',
        maximum: MAXIMUM_LOOKBACK_HOURS,
        shapeOf: (limit) => ({ lookbackHours: limit })
    }
];

const EXCESSES: Excess[] = [
    { description: 'one above the maximum', valueOf: (maximum) => maximum + 1 },
    { description: 'twice the maximum', valueOf: (maximum) => maximum * 2 },
    { description: 'a thousand times the maximum', valueOf: (maximum) => maximum * 1000 },
    { description: 'the largest safe integer', valueOf: () => Number.MAX_SAFE_INTEGER },
    { description: 'an integer beyond twenty digits', valueOf: () => 1e21 }
];

function documentWithLimit(setting: LimitedSetting, scopePath: string, limit: number): JsonObject {
    return ConfigDocument.valid().set(`${scopePath}${setting.settingPath}`, setting.shapeOf(limit)).build();
}

describe.each(LIMITED_SETTINGS)('limit of $name', (setting) => {
    describe.each(SCOPES)('in $name', ({ path }) => {
        it('accepts the maximum', () => {
            expectAccepted(documentWithLimit(setting, path, setting.maximum));
        });

        it('accepts one below the maximum', () => {
            expectAccepted(documentWithLimit(setting, path, setting.maximum - 1));
        });

        it.each(EXCESSES)('rejects $description', ({ valueOf }) => {
            expectErrorAt(documentWithLimit(setting, path, valueOf(setting.maximum)), `${path}${setting.limitPath}`);
        });
    });

    it('reports the defaults and a table separately', () => {
        const document = ConfigDocument.valid()
            .set(`/defaults${setting.settingPath}`, setting.shapeOf(setting.maximum + 1))
            .set(`/tables/0${setting.settingPath}`, setting.shapeOf(setting.maximum + 1))
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(`/defaults${setting.limitPath}`),
            errorAt(`/tables/0${setting.limitPath}`)
        ]));
    });

    it('reports only the table when the defaults are at the maximum', () => {
        const document = ConfigDocument.valid()
            .set(`/defaults${setting.settingPath}`, setting.shapeOf(setting.maximum))
            .set(`/tables/2${setting.settingPath}`, setting.shapeOf(setting.maximum + 1))
            .build();

        expect(errorsOf(document)).toEqual([errorAt(`/tables/2${setting.limitPath}`)]);
    });

    it('accepts a table that lowers the limit when the defaults are at the maximum', () => {
        const document = ConfigDocument.valid()
            .set(`/defaults${setting.settingPath}`, setting.shapeOf(setting.maximum))
            .set(`/tables/2${setting.settingPath}`, setting.shapeOf(1))
            .build();

        expectAccepted(document);
    });
});

interface Spelling {
    readonly description: string;
    readonly textOf: (maximum: number) => string;
}

const ACCEPTED_SPELLINGS_OF_THE_MAXIMUM: Spelling[] = [
    { description: 'a decimal point with a zero fraction', textOf: (maximum) => `${maximum}.0` },
    { description: 'an exponent', textOf: (maximum) => `${maximum / 10}e1` },
    { description: 'an upper case exponent with a sign and a zero fraction', textOf: (maximum) => `${maximum}.0E+0` },
    { description: 'a negative exponent', textOf: (maximum) => `${maximum * 10}e-1` }
];

const REJECTED_SPELLINGS: Spelling[] = [
    { description: 'a fraction just above the maximum', textOf: (maximum) => `${maximum}.5` },
    { description: 'a fraction of one billionth above the maximum', textOf: (maximum) => `${maximum}.000000001` },
    { description: 'one above the maximum with a zero fraction', textOf: (maximum) => `${maximum + 1}.0` },
    { description: 'one above the maximum as an exponent', textOf: (maximum) => `${(maximum + 1) / 10}e1` },
    { description: 'the largest double', textOf: () => '1.7976931348623157e308' },
    { description: 'an exponent too large for a double, which parses as Infinity', textOf: () => '1e400' },
    { description: 'a negative exponent too large for a double, which parses as -Infinity', textOf: () => '-1e400' }
];

const NON_NUMBER_VALUES: Array<{ readonly description: string; readonly valueOf: (maximum: number) => JsonValue }> = [
    { description: 'true', valueOf: () => true },
    { description: 'the maximum written as a string', valueOf: (maximum) => String(maximum) },
    { description: 'a list holding the maximum', valueOf: (maximum) => [maximum]},
    { description: 'an empty object', valueOf: () => ({}) }
];

function numberFromJsonText(text: string): number {
    const value: number = JSON.parse(text);

    return value;
}

describe.each(LIMITED_SETTINGS)('limit of $name written as JSON text', (setting) => {
    describe.each(SCOPES)('in $name', ({ path }) => {
        it.each(ACCEPTED_SPELLINGS_OF_THE_MAXIMUM)('accepts the maximum written with $description', ({ textOf }) => {
            const limit = numberFromJsonText(textOf(setting.maximum));

            expectAccepted(documentWithLimit(setting, path, limit));
        });

        it.each(REJECTED_SPELLINGS)('rejects $description', ({ textOf }) => {
            const limit = numberFromJsonText(textOf(setting.maximum));

            expectErrorAt(documentWithLimit(setting, path, limit), `${path}${setting.limitPath}`);
        });

        it.each(NON_NUMBER_VALUES)('rejects $description', ({ valueOf }) => {
            const document = ConfigDocument.valid().set(`${path}${setting.settingPath}`, setting.shapeOf(valueOf(setting.maximum))).build();

            expectErrorAt(document, `${path}${setting.limitPath}`);
        });

        it('rejects NaN', () => {
            expectErrorAt(documentWithLimit(setting, path, Number.NaN), `${path}${setting.limitPath}`);
        });

        it('rejects negative infinity', () => {
            expectErrorAt(documentWithLimit(setting, path, Number.NEGATIVE_INFINITY), `${path}${setting.limitPath}`);
        });
    });
});

describe('negative zero as a limit', () => {
    const [graceSeconds, lookbackHours] = LIMITED_SETTINGS;

    describe.each(SCOPES)('in $name', ({ path }) => {
        it('is accepted as zero seconds of removal grace', () => {
            expectAccepted(documentWithLimit(graceSeconds, path, numberFromJsonText('-0')));
        });

        it('is rejected as a lookback below one hour', () => {
            expectErrorAt(documentWithLimit(lookbackHours, path, numberFromJsonText('-0')), `${path}${lookbackHours.limitPath}`);
        });
    });
});

describe('limits of several settings in one document', () => {
    it('reports every setting above its maximum', () => {
        const [graceSeconds, lookbackHours] = LIMITED_SETTINGS;
        const document = ConfigDocument.valid()
            .set(`/defaults${graceSeconds.settingPath}`, graceSeconds.shapeOf(graceSeconds.maximum + 1))
            .set(`/defaults${lookbackHours.settingPath}`, lookbackHours.shapeOf(lookbackHours.maximum + 1))
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(`/defaults${graceSeconds.limitPath}`),
            errorAt(`/defaults${lookbackHours.limitPath}`)
        ]));
    });
});
